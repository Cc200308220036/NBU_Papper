"""Production sender for the single frozen C1 pair, with separate presend tools."""

from __future__ import annotations

import argparse
from contextlib import contextmanager
from contextvars import ContextVar
import fcntl
from functools import partial
import hashlib
from pathlib import Path
import sys

from . import packaging_archive_prefix as archive
from . import packaging_c1_production as c1
from . import packaging_d1_production as durable
from . import packaging_pair_driver as pair
from .contracts import JevSelectError, canonical, digest, validate_schema
from .ledger import exclusive, write
from .packaging_remote import PackagingRemoteSelector
from .stability.monitor import validate_monitor
from .transport import JevTransport

SCOPE = 'C1_FIRST_PAIR_LIVE'
BASELINE = '253c30a8cd30b56a55d788a8e60a85fb71c74567'
QA = c1.OUTPUTS / 'JEV_JM_C1_PRODUCTION_INDEPENDENT_QA_20261205_01/next_stage_admission.json'
QA_SHA = 'c00b554d863c34deff7ab266c456a6a36b274d74b1eb30ab39492f00ffaf3043'
SERVICE = Path(__file__).with_name('configs') / 'jm_c1_live_service_v1.json'
_ACTIVE = ContextVar('c1_live_active_execution', default=None)
_LAUNCH = ContextVar('c1_live_active_launch', default=None)


def require(ok, code):
    if not ok:
        raise JevSelectError('c1_live_' + code)


def version(name):
    return f'jev_jm_c1_live_{name}_v1'


def checked(name, value):
    validate_schema(version(name), value)
    pair.sealed(value)
    return value


def record(name, **fields):
    return checked(name, pair.seal({'version': version(name), 'scope': SCOPE, **fields}))


journal = partial(durable.Journal, make_record=record, check_record=checked)


def _identity(config):
    raw = SERVICE.read_bytes()
    service = archive.strict_load(raw)
    require(all(config.get(k) == v for k, v in service['runtime_config'].items()), 'service_config_changed')
    return {**c1._identity(config), 'qa_baseline': BASELINE, 'service': service,
            'service_protocol_sha256': archive.sha(raw), 'presend_qa_admission_sha256': QA_SHA}


def _assemble(root, prefix_import_s=None):
    qa = c1._pinned(QA, QA_SHA)
    require(qa['status'] == 'CONDITIONAL' and qa['execution_admission'] == 'NOT_READY'
            and qa['real_calls_authorized'] == qa['permits_issued'] == 0, 'qa_scope')
    return c1._assemble(root, prefix_import_s, make_record=record, make_identity=_identity)


def _checkpoint(cp, ex):
    pair._validate_checkpoint(cp, ex, c1._initial, durable._resolve, validate_monitor)


_checkpoints = partial(durable._checkpoints, make_initial=c1._initial, validate_checkpoint=_checkpoint, journal=journal)


def _binding(ex):
    return {**c1._anchor(ex), 'scope': SCOPE, 'version': version('ledger_binding')}


def _slot_binding(ex):
    """Identity an external permit must target. This does not create a grant."""
    return {'pair_id': ex['pair_id'], 'slot': ex['slot'], 'execution_digest': digest(ex),
            'allocation_id': ex['allocation_id'], 'job_id': ex['job_id'],
            'first_decision_id': ex['first_decision_id'], 'first_request_id': ex['first_request_id'],
            'decision_namespace': ex['job_id'] + '_D',
            'ledger_id': ex['ledger_id'], 'ledger_root': _binding(ex)['ledger_root'],
            'ledger_binding_digest': digest(_binding(ex)),
            'max_sends': c1.SLOT_CAP, 'forced_sends': 0}


def _check_authorization(value, schedule):
    checked('authorization', value)
    require(value['user_authorization_ref'].strip() and value['independent_qa_ref'].strip(),
            'authorization_provenance_required')
    require(value['schedule_digest'] == digest(schedule)
            and value['pair_id'] == schedule['pair_id']
            and value['identity_digest'] == digest(schedule['identity'])
            and value['service_protocol_sha256'] == schedule['identity']['service_protocol_sha256'],
            'authorization_batch')
    require(value['max_sends'] == schedule['global_max_sends'] == c1.BATCH_CAP
            and len(value['permits']) == len(schedule['executions']) == 4, 'authorization_budget')
    for permit, ex in zip(value['permits'], schedule['executions'], strict=True):
        checked('permit', permit)
        require(all(permit[k] == v for k, v in _slot_binding(ex).items()), 'permit_slot')
    require(sum(p['max_sends'] for p in value['permits']) == value['max_sends'], 'authorization_budget')
    return value


def _authorize(path, expected_sha256, schedule):
    require(path is not None and expected_sha256 is not None, 'authorization_required')
    path = Path(path)
    require(path.is_file(), 'authorization_missing')
    raw = path.read_bytes()
    require(hashlib.sha256(raw).hexdigest() == expected_sha256, 'authorization_bytes_changed')
    value = _check_authorization(archive.strict_load(raw), schedule)
    return record('launch', schedule_digest=digest(schedule), authorization_sha256=expected_sha256,
                  authorization=value)


def _launch(root, schedule):
    path = root/'launch.json'
    if not path.exists():
        return None
    launch = checked('launch', pair.read(path))
    require(launch['schedule_digest'] == digest(schedule), 'launch_batch')
    _check_authorization(launch['authorization'], schedule)
    return launch


class LiveLedger(durable.ProductionLedger):
    ledger_version = 'jev_jm_c1_live_requests_v1'
    max_sends = c1.SLOT_CAP
    anchor_name = 'binding.json'
    anchor = staticmethod(_binding)
    authority = _ACTIVE
    checkpoints = staticmethod(_checkpoints)
    make_journal = staticmethod(journal)
    make_record = staticmethod(record)
    _decision = c1.VerificationLedger._decision

    def _admitted_permit(self):
        ex = self.execution
        launch = _LAUNCH.get()
        require(launch is not None and _ACTIVE.get() == digest(ex), 'dispatch_authorization_required')
        root = Path(ex['storage_root']).parents[1]
        require(pair.read(root/'launch.json') == launch, 'dispatch_authorization_changed')
        permit = launch['authorization']['permits'][pair.SEQUENCE.index(ex['slot'])]
        require(all(permit[k] == v for k, v in _slot_binding(ex).items()), 'permit_slot')
        return permit

    def admit_request(self, job_id, decision_id):
        self._decision(job_id, decision_id)
        self._admitted_permit()
        super().admit_request(job_id, decision_id)

    def admit_send(self, row):
        super().admit_send(row)
        permit = self._admitted_permit()
        require(sum(r['send_started'] for r in self.data['requests']) < permit['max_sends'], 'permit_budget')


def validate_route(ex, task, config, job_id, method, selector, resume):
    checked('execution', ex)
    require((task, config, job_id, method) == (ex['task'], ex['config'], ex['job_id'], 'jev_no_memory'),
            'episode_slot')
    require(type(selector) is PackagingRemoteSelector and type(selector.ledger) is LiveLedger
            and selector.ledger.execution == ex and selector.job_id == job_id and selector.config == config,
            'selector_slot')
    selector.ledger._admitted_permit()
    selector.ledger.bind_transport(ex, selector.transport)
    require(resume == _checkpoints(ex).read()[0], 'episode_resume_changed')


def prepare(root):
    """Freeze a new formal schedule and empty journals without authorization or credentials."""
    root = Path(root).resolve()
    require(not root.exists() and root.parent.is_dir(), 'new_workspace_required')
    schedule = _assemble(root)
    c1._initialize(root, schedule, LiveLedger, _checkpoint)
    return schedule


def _schedule(root):
    saved = checked('schedule', pair.read(root/'schedule.json'))
    require(saved['storage_root'] == str(root), 'schedule_root')
    current = _assemble(root, saved['prefix_import_s'])
    require(saved['identity'] == current['identity'], 'operator_identity_changed')
    require(saved == current, 'schedule_changed')
    return saved


def _saved(ex):
    require((Path(ex['storage_root'])/'ledger/.writer.lock').is_file(), 'missing_ledger_lock')
    return durable._saved(ex, ledger_type=LiveLedger, check_record=checked)


def _batch(root, schedule):
    launch = _launch(root, schedule)
    result, snapshots = durable._batch(root, schedule, read_saved=_saved, check_record=checked)
    require(launch is not None or not any(s['started'] or s['requests'] for s in snapshots), 'progress_without_launch')
    result.update(scope=SCOPE, execution_admission='AUTHORIZED_LAUNCH' if launch else 'NOT_READY',
                  real_calls_authorized=launch['authorization']['max_sends'] if launch else 0,
                  real_calls='UNKNOWN' if any(s['real_calls'] == 'UNKNOWN' for s in result['slots'])
                  else sum(s['real_calls'] for s in result['slots']),
                  proposed_max_sends=c1.BATCH_CAP, launch_digest=digest(launch) if launch else None,
                  GP6='PAUSED')
    return result, snapshots


@contextmanager
def _read_lock(root):
    with (root/'.writer.lock').open('rb') as lock:
        fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        yield


def read_live(root):
    root = Path(root).resolve()
    with _read_lock(root):
        schedule = _schedule(root)
        batch, snapshots = _batch(root, schedule)
        return schedule, batch, snapshots


def _receipt(schedule):
    return {'scope': SCOPE, 'status': 'PRESEND_VALIDATED', 'plan_id': schedule['plan_id'],
            'schedule_digest': digest(schedule), 'pair_id': schedule['pair_id'],
            'storage_root': schedule['storage_root'], 'identity': schedule['identity'],
            'identity_digest': digest(schedule['identity']),
            'proposed_max_sends': schedule['global_max_sends'],
            'slot_bindings': [_slot_binding(ex) for ex in schedule['executions']],
            'unsigned_schedule_authorized_calls': 0, 'permits_issued': 0}


def preflight(root, *, authorization_path=None, authorization_sha256=None):
    """Validate the frozen schedule, journals and all four external permits without writes."""
    root = Path(root).resolve()
    with _read_lock(root):
        schedule = _schedule(root)
        candidate = _authorize(authorization_path, authorization_sha256, schedule)
        batch, _ = _batch(root, schedule)
        launch = _launch(root, schedule)
        require(launch in (None, candidate), 'launch_authorization_changed')
        return {**_receipt(schedule), 'status': 'PREFLIGHT_VALIDATED',
                'real_calls_authorized': candidate['authorization']['max_sends'],
                'authorization_sha256': candidate['authorization_sha256'],
                'launch_digest': batch['launch_digest'], 'batch_status': batch['status']}


def run(root, *, authorization_path=None, authorization_sha256=None, resume=False,
        api_key_file=None, on_checkpoint=None, ledger_hook=None):
    """May dispatch live Jev requests after the explicit external authorization is bound."""
    root = Path(root).resolve()
    require((root/'.writer.lock').is_file(), 'missing_batch')
    with exclusive(root):
        schedule = _schedule(root)
        candidate = _authorize(authorization_path, authorization_sha256, schedule)
        batch, snapshots = _batch(root, schedule)
        launch = _launch(root, schedule)
        if launch is None:
            require(not resume and batch['status'] == 'IN_PROGRESS'
                    and all(s['status'] == 'NOT_RUN' for s in batch['slots']), 'initial_launch_state')
            write(root/'launch.json', candidate)
        else:
            require(resume and launch == candidate, 'same_authorized_resume_required')
        token = _LAUNCH.set(candidate)
        try:
            return c1._dispatch(root, schedule, batch, snapshots, read_batch=_batch, ledger_type=LiveLedger,
                                validate_checkpoint=_checkpoint, on_checkpoint=on_checkpoint, ledger_hook=ledger_hook,
                                make_transport=lambda ex: JevTransport(
                                    ex['config'], api_key_file=api_key_file, redact_response_credentials=True))
        finally:
            _LAUNCH.reset(token)


def cancel(root, reason):
    """Persist a stop point without contacting the service."""
    root = Path(root).resolve()
    require((root/'.writer.lock').is_file(), 'missing_batch')
    with exclusive(root):
        schedule = _schedule(root)
        batch, snapshots = _batch(root, schedule)
        require(batch['status'] == 'IN_PROGRESS' and isinstance(reason, str) and reason.strip(), 'cancel_state')
        index = next(i for i, row in enumerate(batch['slots']) if row['status'] != 'TERMINATED')
        ex, saved = schedule['executions'][index], snapshots[index]
        durable._stop(root, schedule, batch, ex['slot'], 'CANCELLED', reason, make_record=record)
        if saved['started']:
            durable._finish_slot(ex, saved['start'], saved['checkpoint'], make_record=record)
        return _batch(root, schedule)[0]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    for name in ('prepare', 'validate', 'preflight', 'run', 'resume', 'cancel', 'metrics'):
        command = commands.add_parser(name, help='may send live requests' if name in ('run', 'resume') else 'no sends')
        command.add_argument('root', type=Path)
        if name in ('preflight', 'run', 'resume'):
            command.add_argument('--authorization', type=Path, required=True)
            command.add_argument('--authorization-sha256', required=True)
        if name in ('run', 'resume'):
            command.add_argument('--api-key-file', type=Path)
        if name == 'cancel':
            command.add_argument('--reason', required=True)
    args = parser.parse_args()
    try:
        if args.command == 'prepare':
            value = _receipt(prepare(args.root))
        elif args.command == 'validate':
            value = _receipt(read_live(args.root)[0])
        elif args.command == 'preflight':
            value = preflight(args.root, authorization_path=args.authorization,
                              authorization_sha256=args.authorization_sha256)
        elif args.command in ('run', 'resume'):
            value = run(args.root, authorization_path=args.authorization,
                        authorization_sha256=args.authorization_sha256,
                        api_key_file=args.api_key_file, resume=args.command == 'resume')
        elif args.command == 'cancel':
            value = cancel(args.root, args.reason)
        else:
            from jev_d1_metrics import read_c1_live_metrics_v1
            value = read_c1_live_metrics_v1(args.root)
        print(canonical(value))
        return int(value.get('status') == 'STOP_TECHNICAL')
    except (JevSelectError, OSError, ValueError) as exc:
        parser.exit(1, f"{getattr(exc, 'code', type(exc).__name__)}\n")


if __name__ == '__main__':
    from .packaging_c1_live import main as live_main
    sys.exit(live_main())

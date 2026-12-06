"""C1 first-pair production wiring with a zero-network verification entry."""

from __future__ import annotations

import argparse
from contextvars import ContextVar
import fcntl
from functools import partial
from pathlib import Path
import sys
import tempfile
import time

from . import packaging_archive_prefix as archive
from . import packaging_c1_prefix as prefix
from . import packaging_d1_production as durable
from . import packaging_jev_v13 as v13
from . import packaging_pair_driver as pair
from .contracts import JevSelectError, canonical, digest, validate_schema
from .ledger import exclusive, write
from .packaging_remote import PackagingRemoteSelector
from .stability.monitor import validate_monitor
from .transport import outcome

SCOPE = 'C1_FIRST_PAIR_ZERO_CALL_VALIDATION'
BASELINE = 'a131484b663dac33f4e6a1ba937bbb6ef9c27c6a'
PLAN_ID = 'JM_D1_C1_FIRST_PAIR_20261205_01'
OUTPUTS = Path('semantic_pallet_planner/outputs')
PLAN = OUTPUTS / 'JEV_JM_C1_FIRST_PAIR_PLAN_FREEZE_20261205_01/four_slot_plan.json'
PLAN_SHA = '3619f14a2eb05d9175c5ad14c641727debafcab71ade1680766e4a8ddc9f33d1'
QA = OUTPUTS / 'JEV_JM_C1_FIRST_PAIR_PLAN_INDEPENDENT_QA_20261205_01/next_stage_admission.json'
QA_SHA = 'fc190883ea17b46f0bbd3a2d3b8183de1f5ba9e5c5ad01073f6c029705ab492b'
FIRST_DECISION = 3
SLOT_CAP = 14
BATCH_CAP = 56
_ACTIVE = ContextVar('c1_active_execution', default=None)


def require(ok, code):
    if not ok:
        raise JevSelectError('c1_production_' + code)


def version(kind):
    return f'jev_jm_c1_production_{kind}_v1'


def record(name, **fields):
    value = pair.seal({'version': version(name), 'scope': SCOPE, **fields})
    return checked(name, value)


def checked(kind, value):
    validate_schema(version(kind), value)
    pair.sealed(value)
    return value


journal = partial(durable.Journal, make_record=record, check_record=checked)


def _pinned(path, expected):
    raw = archive.path_under(pair.REPO, path.as_posix()).read_bytes()
    require(archive.sha(raw) == expected, 'frozen_input_changed')
    return archive.strict_load(raw)


def _identity(config):
    from .packaging_runtime import physical_manifest
    project = Path(__file__).resolve().parents[2]
    monitor = config['stability_monitor']
    return {
        'qa_baseline': BASELINE,
        'runtime': v13.identity(),
        'runtime_identity': config['runtime_identity'],
        'config_digest': digest(config),
        'physical_manifest_digest': digest(physical_manifest()),
        'metrics_sha256': archive.sha((project / 'jev_d1_metrics/__init__.py').read_bytes()),
        'python_executable_sha256': archive.sha(Path(sys.executable).read_bytes()),
        'operation_environment': monitor['execution_environment'],
        'solver_dependencies': monitor['algorithm_identity']['dependencies'],
        'solver_dependency_digest': monitor['algorithm_identity']['dependency_digest'],
        'monitor_source_digest': monitor['algorithm_identity']['source_digest'],
        'service': {'model': config['model'], 'endpoint': config['endpoint'],
                    'live_identity': 'UNKNOWN', 'live_authorization': 'PENDING'},
    }


def _assemble(root, prefix_import_s=None, *, make_record=record, make_identity=_identity):
    started = time.perf_counter()
    plan = _pinned(PLAN, PLAN_SHA)
    admission = _pinned(QA, QA_SHA)
    require(admission['status'] == 'READY' and admission['execution_admission'] == 'NOT_READY'
            and admission['real_calls_authorized'] == 0, 'qa_scope')
    reg, registration_sha, _, old, cp, _, state, event, inherited = prefix.load_saved_prefix(pair.REPO)
    task = old['task']
    config = v13.load_config(data_identity=cp['runtime_identity']['data_identity'],
                             task_digest=cp['task_digest'], mode='REMOTE_INJECTED')
    v13.preflight(config)
    require(plan['plan_id'] == PLAN_ID and event['decision_id'] == plan['subject']['original_decision_id']
            and cp['cursor'] == 6 and len(task['items']) == 18 and len(inherited) == 3
            and [x['item_id'] for x in inherited] == ['item_02', 'item_04', 'item_03']
            and len(event['bundle']['selectable_candidates']) == 48
            and plan['subject']['fit_relation'] == 'B_STRICT_SUPERSET'
            and tuple(x['slot'] for x in plan['slots']) == pair.SEQUENCE, 'frozen_plan_scope')
    require(all(config[k] == v for k, v in plan['common_policy']['configuration_values'].items())
            and config['stability_monitor']['kernel_config'] == plan['common_policy']['monitor']['kernel_config'],
            'frozen_policy_changed')
    require(inherited == [{k: v for k, v in row.items() if k != 'status'}
                          for row in plan['subject']['history']['inherited_commits']], 'historical_commit_binding')
    if prefix_import_s is None:
        prefix_import_s = time.perf_counter() - started
    identity = make_identity(config)
    evidence = {'plan_sha256': PLAN_SHA, 'qa_admission_sha256': QA_SHA, 'registration_sha256': registration_sha,
                'original_record_digest': cp['record_digest'], 'inherited_commits': inherited}
    pair_id = digest([str(root), evidence, identity])
    retained = {'state': state, 'arrival_cursor': cp['cursor'],
                **{k: event[k] for k in ('observation', 'bundle', 'context')}}
    candidates = {row['candidate_id']: row for row in event['bundle']['selectable_candidates']}
    executions = []
    for slot in plan['slots']:
        role, repeat = slot['slot'].split('_')
        action = plan['subject']['actions'][role]
        label, cid = action['original_label'], action['candidate_id']
        require(event['context']['display_mapping'][label]['candidate_id'] == cid == reg['candidates'][role]
                and slot['continuation_send_upper_bound'] == SLOT_CAP and slot['first_step_send_upper_bound'] == 0
                and slot['authorized_sends'] == slot['actual_sends'] == 0, 'slot_binding')
        executions.append(make_record('execution', pair_id=pair_id, slot=slot['slot'], role=role, repeat_slot=repeat,
            allocation_id=slot['allocation_id'], storage_root=str(root/'slots'/slot['slot']), job_id=slot['job_id'],
            first_decision_id=slot['first_decision_id'], first_request_id=slot['first_request_id'],
            ledger_id=slot['ledger_id'], max_sends=SLOT_CAP, forced_sends=0,
            real_calls_authorized=0, task=task, config=config, runtime_identity_digest=digest(identity),
            evidence_digest=digest(evidence), material={'retained': retained,
                'first_step': {'candidate': candidates[cid], 'selected_display_id': label},
                'inherited_commits': inherited}))
    return make_record('schedule', pair_id=pair_id, storage_root=str(root), plan_id=PLAN_ID,
                  global_max_sends=BATCH_CAP, real_calls_authorized=0, permits_issued=0,
                  execution_admission='NOT_READY', sequence=list(pair.SEQUENCE), identity=identity,
                  evidence=evidence, prefix_import_s=prefix_import_s, executions=executions)


def _initial(ex):
    observation = ex['material']['retained']['observation']
    cp = pair.build_saved_prefix_checkpoint(ex, observation_request_id=observation['request_id'],
                                            decision=FIRST_DECISION)
    require(cp['pending_event']['decision_id'] == ex['first_decision_id'], 'first_decision')
    return cp


def _checkpoint(cp, ex):
    pair._validate_checkpoint(cp, ex, _initial, durable._resolve, validate_monitor, remote_source='test_double')


_checkpoints = partial(durable._checkpoints, make_initial=_initial, validate_checkpoint=_checkpoint, journal=journal)


def _anchor(ex):
    # This is a ledger identity receipt with zero real authorization.
    return {'scope': SCOPE, 'execution_digest': digest(ex),
            'ledger_id': ex['ledger_id'], 'ledger_root': str(Path(ex['storage_root'])/'ledger'),
            'first_decision_id': ex['first_decision_id'], 'first_request_id': ex['first_request_id'],
            'real_calls_authorized': 0}


class VerificationTransport:
    """Deterministic local Choice response for testing durable request reuse."""

    origin = 'test_double'

    def complete(self, body):
        question = body['questions']['next_action']
        labels = sorted(question['criteria'])
        chosen = labels[0]
        answer = {'type': 'choice', 'choice': chosen, 'confidence': 1.,
                  'probabilities': {label: float(label == chosen) for label in labels}}
        response = {'model': body['model'], 'answers': {'next_action': answer}}
        return outcome('OK', canonical(response).encode('utf-8'), http_status=200)


class VerificationLedger(durable.ProductionLedger):
    ledger_version = 'jev_jm_c1_production_verification_requests_v1'
    max_sends = SLOT_CAP
    origin = 'test_double'
    anchor_name = 'binding.json'
    anchor = staticmethod(_anchor)
    authority = _ACTIVE
    checkpoints = staticmethod(_checkpoints)
    make_journal = staticmethod(journal)
    make_record = staticmethod(record)

    def _decision(self, job_id, decision_id):
        require(job_id == self.execution['job_id'] and decision_id in
                {f'{job_id}_D{i:04d}' for i in range(FIRST_DECISION + 1, FIRST_DECISION + 1 + SLOT_CAP)},
                'suffix_request_only')

    @staticmethod
    def bind_transport(ex, transport):
        require(ex['real_calls_authorized'] == 0 and type(transport) is VerificationTransport,
                'zero_call_transport_required')


def validate_route(ex, task, config, job_id, method, selector, resume):
    checked('execution', ex)
    require(_ACTIVE.get() == digest(ex), 'batch_admission_required')
    require((task, config, job_id, method) == (ex['task'], ex['config'], ex['job_id'], 'jev_no_memory'),
            'episode_slot')
    require(type(selector) is PackagingRemoteSelector and type(selector.ledger) is VerificationLedger
            and selector.ledger.execution == ex and selector.job_id == job_id and selector.config == config,
            'selector_slot')
    selector.ledger.bind_transport(ex, selector.transport)
    require(resume == _checkpoints(ex).read()[0], 'episode_resume_changed')


def prepare(root):
    """Build four independent SELECTED starts under a new local verification root."""
    root = Path(root).resolve()
    require(not root.exists() and root.parent.is_dir(), 'new_workspace_required')
    schedule = _assemble(root)
    _initialize(root, schedule, VerificationLedger, _checkpoint)
    return schedule


def _initialize(root, schedule, ledger_type, validate_checkpoint):
    with tempfile.TemporaryDirectory(prefix='.c1-prepare-', dir=root.parent) as folder:
        staging = Path(folder)/'batch'
        staging.mkdir()
        (staging/'.writer.lock').touch()
        for ex in schedule['executions']:
            cp = _initial(ex)
            validate_checkpoint(cp, ex)
            slot = staging/'slots'/ex['slot']
            ledger = slot/'ledger'
            write(ledger/ledger_type.anchor_name, ledger_type.anchor(ex))
            (ledger/'.writer.lock').touch()
            ledger_type.request_journal(ledger, ex).append(pair.seal({
                'version': ledger_type.ledger_version, 'max_sends': ledger_type.max_sends, 'requests': []}))
            ledger_type.make_journal(slot/'checkpoints', digest(ex), 'checkpoint', None).append(cp)
        write(staging/'schedule.json', schedule)
        require(not root.exists(), 'new_workspace_required')
        staging.rename(root)


def _schedule(root):
    saved = checked('schedule', pair.read(root/'schedule.json'))
    require(saved['storage_root'] == str(root), 'schedule_root')
    current = _assemble(root, saved['prefix_import_s'])
    require(saved['identity'] == current['identity'], 'operator_identity_changed')
    require(saved == current, 'schedule_changed')
    return saved


def _saved(ex):
    require((Path(ex['storage_root'])/'ledger/.writer.lock').is_file(), 'missing_ledger_lock')
    return durable._saved(ex, ledger_type=VerificationLedger, check_record=checked)


def _batch(root, schedule):
    result, snapshots = durable._batch(root, schedule, read_saved=_saved, check_record=checked)
    for row, saved in zip(result['slots'], snapshots, strict=True):
        row.update(real_calls=0, confirmed_network_attempts=0,
                   confirmed_test_double_calls=len(saved['timings']))
    result.update(scope=SCOPE, real_calls=0, real_calls_authorized=0, permits_issued=0,
                  proposed_max_sends=BATCH_CAP, execution_admission='NOT_READY',
                  research_result='NOT_RUN', GP6='PAUSED')
    return result, snapshots


def read_verification(root):
    root = Path(root).resolve()
    with (root/'.writer.lock').open('rb') as lock:
        fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        schedule = _schedule(root)
        batch, snapshots = _batch(root, schedule)
        return schedule, batch, snapshots


def run_verification(root, *, on_checkpoint=None, ledger_hook=None):
    """Exercise production selection persistence, monitoring and commit via a local response fixture."""
    root = Path(root).resolve()
    require((root/'.writer.lock').is_file(), 'missing_batch')
    with exclusive(root):
        schedule = _schedule(root)
        batch, snapshots = _batch(root, schedule)
        return _dispatch(root, schedule, batch, snapshots, read_batch=_batch,
                         ledger_type=VerificationLedger, validate_checkpoint=_checkpoint,
                         make_transport=lambda ex: VerificationTransport(), on_checkpoint=on_checkpoint,
                         ledger_hook=ledger_hook)


def _dispatch(root, schedule, batch, snapshots, *, read_batch, ledger_type, validate_checkpoint,
              make_transport, on_checkpoint=None, ledger_hook=None):
    """Dispatch already admitted slots while the caller holds the batch lock."""
    make_record = ledger_type.make_record
    if batch['stop_digest']:
        if not (root/'stop_digest.json').exists():
            write(root/'stop_digest.json', {'stop_digest': batch['stop_digest']})
        return batch
    # Validate all slots and their ordering before repairing any durable head.
    for ex, saved in zip(schedule['executions'], snapshots, strict=True):
        if saved['head_repair']:
            write(ledger_type.checkpoints(ex).path/'head.json', saved['head'])
        ledger = saved['ledger']
        if ledger.needs_head_repair:
            write(ledger.journal.path/'head.json', ledger.head)
        durable._recover_sending(ex, saved)
    batch, snapshots = read_batch(root, schedule)
    for ex, saved, status in zip(schedule['executions'], snapshots, batch['slots'], strict=True):
        if status['status'] in ('TERMINATED', 'STOP_TECHNICAL'):
            if saved['started']:
                durable._finish_slot(ex, saved['start'], saved['checkpoint'], make_record=make_record)
            if status['status'] == 'STOP_TECHNICAL':
                return batch
            continue
        token = ledger_type.authority.set(digest(ex))
        try:
            durable._run_slot(ex, saved, make_transport(ex), on_checkpoint, ledger_hook,
                              ledger_type=ledger_type, validate_checkpoint=validate_checkpoint, make_record=make_record)
        except Exception as exc:
            batch, current = read_batch(root, schedule)
            state = current[pair.SEQUENCE.index(ex['slot'])]
            durable._recover_sending(ex, state)
            batch, _ = read_batch(root, schedule)
            if batch['status'] != 'STOP_TECHNICAL':
                durable._stop(root, schedule, batch, ex['slot'], 'STOP_TECHNICAL',
                              getattr(exc, 'code', 'C1_RUNTIME_ERROR'), make_record=make_record)
            if state['started']:
                durable._finish_slot(ex, state['start'], state['checkpoint'], make_record=make_record)
        finally:
            ledger_type.authority.reset(token)
        batch, _ = read_batch(root, schedule)
        if batch['status'] == 'STOP_TECHNICAL':
            break
    return batch


def cancel(root, reason):
    root = Path(root).resolve()
    require((root/'.writer.lock').is_file(), 'missing_batch')
    with exclusive(root):
        schedule = _schedule(root)
        batch, snapshots = _batch(root, schedule)
        require(batch['status'] == 'IN_PROGRESS' and isinstance(reason, str) and reason.strip(), 'cancel_state')
        index = next(i for i, slot in enumerate(batch['slots']) if slot['status'] != 'TERMINATED')
        ex, saved = schedule['executions'][index], snapshots[index]
        durable._stop(root, schedule, batch, ex['slot'], 'CANCELLED', reason, make_record=record)
        if saved['started']:
            durable._finish_slot(ex, saved['start'], saved['checkpoint'], make_record=record)
        return _batch(root, schedule)[0]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=('prepare', 'validate', 'exercise', 'cancel', 'metrics'))
    parser.add_argument('root', type=Path)
    parser.add_argument('--reason')
    args = parser.parse_args()
    try:
        if args.command in ('prepare', 'validate'):
            schedule = prepare(args.root) if args.command == 'prepare' else read_verification(args.root)[0]
            result = {k: schedule[k] for k in ('scope', 'record_digest', 'identity', 'evidence', 'sequence',
                                               'real_calls_authorized', 'permits_issued', 'execution_admission')}
            result['status'] = 'PREPARED' if args.command == 'prepare' else 'VALIDATED'
        elif args.command == 'exercise':
            result = run_verification(args.root)
        elif args.command == 'cancel':
            result = cancel(args.root, args.reason)
        else:
            from jev_d1_metrics import read_c1_verification_metrics_v1
            result = read_c1_verification_metrics_v1(args.root)
        print(canonical(result))
    except (JevSelectError, OSError, ValueError) as exc:
        parser.exit(1, f"{getattr(exc, 'code', type(exc).__name__)}\n")


if __name__ == '__main__':
    # The episode resolves the canonical module and its batch authority.
    from .packaging_c1_production import main as production_main
    production_main()

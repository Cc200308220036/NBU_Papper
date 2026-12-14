"""Fixed P01 production batch over the saved v13 prefix and public episode."""
from __future__ import annotations

import argparse
from contextvars import ContextVar
import copy
from datetime import date
import fcntl
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time

from . import packaging_archive_prefix as archive
from . import packaging_pair_driver as pair
from .contracts import DecisionContext, JevSelectError, canonical, digest, validate_schema
from .ledger import exclusive, write
from .packaging_remote import PackagingRemoteSelector, RequestLedger
from .packaging_versions import JM_D1_EXECUTION
from .transport import JevTransport, validate_transport as validate_outcome

SCOPE = 'P01_REGISTERED_PRODUCTION'
PRODUCTION_ROOT = pair.REPO / 'semantic_pallet_planner/outputs/JEV_JM_D1_P01_PRODUCTION_20261203_01'
SERVICE_DOCS = (
    'https://docs.typesafe.ai/api/system-one',
    'https://docs.typesafe.ai/primitives/choice',
    'https://docs.typesafe.ai/models',
    'https://docs.typesafe.ai/api/errors',
)
REQUEST_PROTOCOL = 'TypeSafe_System_One_native_Choice_v1'
_AUTHORITY = ContextVar('d1_active_execution', default=None)
_READ = pair.read


def require(ok, code):
    if not ok:
        raise JevSelectError('d1_' + code)


def version(kind):
    return f'jev_jm_d1_production_{kind}_v1'


def record(name, **fields):
    value = pair.seal({'version': version(name), 'scope': SCOPE, **fields})
    validate_schema(version(name), value)
    return value


def checked(kind, value):
    validate_schema(version(kind), value)
    pair.sealed(value)
    return value


def _source_identity():
    from .experiment import source_manifest
    from .packaging_runtime import physical_manifest
    project = Path(__file__).resolve().parents[2]
    return {
        'git_head': subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=pair.REPO, text=True).strip(),
        'source_files': source_manifest(),
        'metrics_sha256': archive.sha((project/'jev_d1_metrics/__init__.py').read_bytes()),
        'python_executable_sha256': archive.sha(Path(sys.executable).read_bytes()),
        'physical_files': physical_manifest(),
    }


def _assemble(proof, root, docs_date, prefix_import_s):
    from .packaging_jev_v13 import identity, load_config
    date.fromisoformat(docs_date)
    cfg = load_config(data_identity=proof['data_identity'], task_digest=digest(proof['task']),
                      mode='REMOTE_INJECTED')
    # Freeze current common strategy and solver, with explicit service provenance.
    service = {'provider': 'typesafe', 'protocol': REQUEST_PROTOCOL,
               'model': cfg['model'], 'endpoint': cfg['endpoint'],
               'display_seed': cfg['display_order_seed'], 'max_retries': cfg['max_retries'],
               'documentation': list(SERVICE_DOCS), 'documentation_checked_on': docs_date}
    frozen = {**_source_identity(), 'runtime': identity(), 'service': service}
    pair_id = digest({'root': str(root), 'evidence': proof['evidence_digest'],
                      'config': cfg, 'identity': frozen})
    executions = []
    for slot in pair.SEQUENCE:
        role, repeat = slot.split('_')
        material = proof['materials'][role]
        slot_root = root/'slots'/slot
        allocation = digest([pair_id, slot, str(slot_root), digest(material), 17])
        executions.append(record('execution', pair_id=pair_id, slot=slot, role=role,
            repeat_slot=repeat, allocation_id=allocation, storage_root=str(slot_root),
            job_id='JM_D1_' + allocation[:24], max_sends=17, forced_sends=0,
            task=proof['task'], config=cfg, runtime_identity_digest=digest(frozen),
            evidence_digest=proof['evidence_digest'], material=material))
    return record('schedule', storage_root=str(root), pair_id=pair_id, sequence=list(pair.SEQUENCE),
                  global_max_sends=68, identity=frozen, prefix_import_s=prefix_import_s,
                  executions=executions, permits=[permit(ex) for ex in executions])


def permit(ex):
    root = Path(ex['storage_root'])
    return record('permit', pair_id=ex['pair_id'], slot=ex['slot'], allocation_id=ex['allocation_id'],
                  execution_digest=digest(ex), storage_root=str(root), ledger_root=str(root/'ledger'),
                  job_id=ex['job_id'], decision_namespace=ex['job_id'] + '_D',
                  request_protocol=REQUEST_PROTOCOL, max_sends=17, forced_sends=0,
                  authorization_source='CURRENT_USER_D1_P01_FOUR_SLOTS')


def _initial(ex):
    # Keep the historical physical observation ID. It seeds the original
    # display mapping and is checked by commit_physical. Only local decision
    # identity changes. This forced decision never enters the request ledger.
    historical_id = next(row['before'] for row in ex['material']['preservation_audit']['changes']
                         if row['pointer'] == '/observation/request_id')
    return pair._prefix_checkpoint(ex, observation_request_id=historical_id)


def _resolve(context, label, observation, bundle, config):
    from .context import resolve_display_id, validate_context
    if label is None:
        validate_context(context, observation, bundle, config)
        return None
    return resolve_display_id(context, label, observation, bundle, config)


def _checkpoint(cp, ex):
    from .stability.monitor import validate_monitor
    pair._validate_checkpoint(cp, ex, _initial, _resolve, validate_monitor)


class Journal:
    """Digest chain with an atomic head and at most one unindexed durable append."""

    def __init__(self, path, owner, kind, validate, *, make_record=record, check_record=checked):
        self.path = path
        self.owner = owner
        self.kind = kind
        self.validate = validate
        self.make_record = make_record
        self.check_record = check_record

    def read(self):
        previous = self.owner
        payloads = []
        heads = []
        for path in sorted(self.path.glob('*.json')):
            if path.name == 'head.json':
                continue
            number = len(payloads)
            row = self.check_record('journal', _READ(path))
            require(path.name == f'{number:06}.json' and row['kind'] == self.kind
                    and row['owner'] == self.owner and row['sequence'] == number
                    and row['previous_digest'] == previous, 'journal_chain')
            payload = row['payload']
            self.validate(payloads[-1] if payloads else None, payload)
            payloads.append(payload)
            previous = digest(row)
            heads.append({'sequence': number, 'digest': previous})
        head = _READ(self.path/'head.json')
        require(heads and head in heads[-2:], 'journal_head')
        return payloads[-1], heads[-1], head != heads[-1]

    def append(self, payload, head=None):
        sequence = head['sequence'] + 1 if head else 0
        previous = head['digest'] if head else self.owner
        path = self.path/f'{sequence:06}.json'
        require(not path.exists(), 'journal_overwrite')
        row = self.make_record('journal', kind=self.kind, owner=self.owner, sequence=sequence,
                               previous_digest=previous, payload=payload)
        write(path, row)
        new_head = {'sequence': sequence, 'digest': digest(row)}
        write(self.path/'head.json', new_head)
        return new_head


def _checkpoints(ex, *, make_initial=_initial, validate_checkpoint=_checkpoint, journal=Journal):
    initial = make_initial(ex)
    def validate(before, after):
        validate_checkpoint(after, ex)
        if before is None:
            require(after == initial, 'prefix_changed')
            return
        pair._transition(before, after)
        require(len(after['events']) <= len(before['events']) + 1, 'checkpoint_skipped_event')
        if before['phase'] == 'COMMITTED':
            event = after['pending_event'] or after['events'][-1]
            require(event['after'] == before['state'] and
                    event['action'] == before['pending_event']['action'], 'committed_action_changed')
        if after['phase'] == 'TERMINATED':
            if after['reason'] == 'ALL_ITEMS_PLACED':
                require(after['state']['end_of_stream'] and after['state']['placed_count'] == len(ex['task']['items']),
                        'incomplete_order_marked_complete')
            else:
                require(after['events'][-1]['reason'] == after['reason'], 'termination_changed')
    return journal(Path(ex['storage_root'])/'checkpoints', digest(ex), 'checkpoint', validate)


_REQUEST_STATES = {
    'INTENT': ('SENDING',), 'SENDING': ('RESPONSE_SAVED', 'UNKNOWN_SEND', 'FAILED'),
    'RESPONSE_SAVED': ('SELECTION_SAVED', 'RESPONSE_SAVED'), 'SELECTION_SAVED': (),
    'UNKNOWN_SEND': ('UNKNOWN_SEND',), 'FAILED': ('FAILED',),
}
_REQUEST_MUTABLE = {'state', 'history', 'send_started', 'transport', 'transport_digest',
                    'selection', 'selection_digest'}


def _validate_request_stage(before, after, *, ledger_version='jev_jm_d1_production_requests_v1', max_sends=17):
    fields = {'version', 'max_sends', 'requests', 'record_digest'}
    require(set(after) == fields and after['version'] == ledger_version
            and after['max_sends'] == max_sends and len(after['requests']) <= max_sends, 'ledger_shape')
    pair.sealed(after)
    rows = after['requests']
    if before is None:
        require(rows == [], 'ledger_initial')
        return
    prior = before['requests']
    changes = [i for i, (a, b) in enumerate(zip(prior, rows)) if a != b]
    if len(rows) == len(prior) + 1:
        require(not changes and rows[-1]['state'] == 'INTENT' and len(rows[-1]['history']) == 1,
                'ledger_intent')
        return
    require(len(rows) == len(prior) and len(changes) == 1, 'ledger_progress')
    a, b = prior[changes[0]], rows[changes[0]]
    require(b['state'] in _REQUEST_STATES[a['state']] and b['history'][:-1] == a['history']
            and all(b[key] == a[key] for key in a.keys() - _REQUEST_MUTABLE)
            and all(a[k] is None or a[k] == b[k] for k in
                    ('transport', 'transport_digest', 'selection', 'selection_digest')), 'ledger_rollback')


class ProductionLedger(RequestLedger):
    context_version = 'jev_decision_context_v13'
    ledger_version = 'jev_jm_d1_production_requests_v1'
    max_sends = 17
    origin = 'jev'
    anchor_name = 'permit.json'
    anchor = staticmethod(permit)
    authority = _AUTHORITY
    checkpoints = staticmethod(_checkpoints)
    make_record = staticmethod(record)

    def __init__(self, ex, *, hook=None):
        self.execution = ex
        self.root = Path(ex['storage_root'])/'ledger'
        self.hook = hook
        self.journal = self.request_journal(self.root, ex)
        self._load()

    @classmethod
    def request_journal(cls, root, ex):
        from functools import partial
        validate = partial(_validate_request_stage, ledger_version=cls.ledger_version, max_sends=cls.max_sends)
        return cls.make_journal(root/'requests', digest(cls.anchor(ex)), 'request', validate)

    make_journal = staticmethod(Journal)

    def _load(self):
        require(_READ(self.root/self.anchor_name) == self.anchor(self.execution), 'permit_slot')
        self.data, self.head, self.needs_head_repair = self.journal.read()
        for i, row in enumerate(self.data['requests'], 1):
            self._decision(row['job_id'], row['decision_id'])
            identity = self.identity(DecisionContext.from_dict(
                _READ(self.root/'contexts'/f"{row['decision_id']}.json")), row['job_id'], row['decision_id'])
            require(set(row) == _REQUEST_MUTABLE | set(identity) | {'attempt_id','job_id','decision_id','origin','model'}
                    and row['attempt_id'] == f'A{i:06d}' and row['origin'] == self.origin
                    and row['model'] == self.execution['config']['model']
                    and all(row[k] == v for k, v in identity.items()), 'request_slot')
            history = [e['state'] for e in row['history']]
            state = row['state']
            require(history[0] == 'INTENT' and state == history[-1]
                    and row['send_started'] is (state != 'INTENT')
                    and (row['transport'] is None) == (state in ('INTENT', 'SENDING')), 'request_state')
            if row['transport'] is not None:
                validate_outcome(row['transport'])
                if self.origin == 'test_double':
                    require(row['transport']['network_attempted'] is
                            (None if state == 'UNKNOWN_SEND' else False), 'fixture_network_outcome')
                expected = {'FAILED': 'PROVIDER_FAILURE', 'UNKNOWN_SEND': 'UNKNOWN_IN_FLIGHT'}.get(state, 'OK')
                require(row['transport_digest'] == digest(row['transport'])
                        and row['transport']['status'] == expected, 'request_outcome')
            if row['selection'] is not None:
                from .selector import parse_response
                context = DecisionContext.from_dict(_READ(self.root/'contexts'/f"{row['decision_id']}.json"))
                require(row['selection_digest'] == digest(row['selection'])
                        and parse_response(context, row, self.execution['config']).data == row['selection']
                        and (state == 'SELECTION_SAVED') == (row['selection']['status'] == 'selected'),
                        'request_selection')
            else:
                require(state != 'SELECTION_SAVED' and row['selection_digest'] is None, 'request_selection_missing')
        require(len({r['decision_id'] for r in self.data['requests']}) == len(self.data['requests']),
                'duplicate_request')
        return self.data

    def _save(self, data):
        data['record_digest'] = digest({k: v for k, v in data.items() if k != 'record_digest'})
        self.head = self.journal.append(data, self.head)

    def _decision(self, job_id, decision_id):
        require(job_id == self.execution['job_id'] and
                re.fullmatch(re.escape(job_id) + r'_D00(?:0[1-9]|1[0-7])', decision_id), 'request_decision')

    def identity(self, context, job_id, decision_id):
        from .context import validate_context
        self._decision(job_id, decision_id)
        validate_context(context, config=self.execution['config'])
        return super().identity(context, job_id, decision_id)

    def admit_request(self, job_id, decision_id):
        require(self.authority.get() == digest(self.execution), 'request_admission')
        require(not any(r['state'] in ('SENDING', 'UNKNOWN_SEND', 'FAILED') or
                        (r['selection'] and r['selection']['status'] != 'selected')
                        for r in self.data['requests']), 'request_after_technical_stop')

    def admit_send(self, row):
        self.admit_request(row['job_id'], row['decision_id'])
        require(row['state'] == 'INTENT' and not row['send_started'], 'request_not_unsent')

    def request(self, context, job_id, decision_id, transport):
        self.identity(context, job_id, decision_id)
        require(self.authority.get() == digest(self.execution), 'request_admission')
        self.bind_transport(self.execution, transport)
        cp, _, _ = self.checkpoints(self.execution).read()
        require(cp['phase'] == 'DECISION_READY' and cp['pending_event']['context'] == context.data,
                'request_without_saved_decision')
        path = self.root/'contexts'/f'{decision_id}.json'
        if path.exists():
            require(_READ(path) == context.data, 'request_context_changed')
        else:
            write(path, context.data)
        return super().request(context, job_id, decision_id, _TimedTransport(transport, self, decision_id))

    @staticmethod
    def bind_transport(ex, transport):
        _transport_binding(ex, transport)


class _TimedTransport:
    def __init__(self, transport, ledger, decision_id):
        self.transport, self.ledger, self.decision_id = transport, ledger, decision_id
        self.origin = ledger.origin

    def complete(self, body):
        path = self.ledger.root/'timings'/f'{self.decision_id}.json'
        require(not path.exists(), 'request_timing_overwrite')
        started = time.perf_counter()
        value = self.transport.complete(body)
        write(path, self.ledger.make_record('timing', owner=digest(self.ledger.anchor(self.ledger.execution)),
              kind='request', subject=self.decision_id, duration_s=time.perf_counter()-started,
              observed_at=time.time(), outcome_digest=digest(value)))
        return value


def _transport_binding(ex, transport):
    require(type(transport) is JevTransport and transport.origin == 'jev'
            and transport.config == ex['config'] and transport.redact_response_credentials is True,
            'real_transport_required')


def validate_route(ex, task, config, job_id, method, selector, resume):
    checked('execution', ex)
    require(_AUTHORITY.get() == digest(ex), 'batch_admission_required')
    require((task, config, job_id, method) == (ex['task'], ex['config'], ex['job_id'], 'jev_no_memory'),
            'episode_slot')
    require(type(selector) is PackagingRemoteSelector and type(selector.ledger) is ProductionLedger
            and selector.ledger.execution == ex and selector.job_id == job_id and selector.config == config,
            'selector_slot')
    _transport_binding(ex, selector.transport)
    require(resume == _checkpoints(ex).read()[0], 'episode_resume_changed')


def prepare(*, documentation_checked_on):
    """Freeze the one registered output root. No service calls or A/B solves."""
    root = PRODUCTION_ROOT.resolve()
    require(not root.exists(), 'batch_already_prepared')
    started = time.perf_counter()
    proof = pair.verify_offline(pair.REPO)
    schedule = _assemble(proof, root, documentation_checked_on, time.perf_counter()-started)
    # Check the unchanged physical observation and mapping with the production
    # validators. This imports the saved candidate list without regenerating it.
    from semantic_pallet_planner.o4.extensions.e2.protocol import observation
    for ex in schedule['executions']:
        cp = _initial(ex)
        require(cp['pending_event']['observation'] == observation(
            cp['state'], ex['task']['instruction_text'], ex['task']['regions']), 'original_observation')
        _checkpoint(cp, ex)
    with tempfile.TemporaryDirectory(prefix='.d1-prepare-', dir=root.parent) as folder:
        staging = Path(folder)/'batch'
        staging.mkdir()
        (staging/'.writer.lock').touch()
        for ex, grant in zip(schedule['executions'], schedule['permits'], strict=True):
            path = staging/'slots'/ex['slot']
            write(path/'ledger/permit.json', grant)
            (path/'ledger/.writer.lock').touch()
            Journal(path/'ledger/requests', digest(grant), 'request', _validate_request_stage).append(
                pair.seal({'version': ProductionLedger.ledger_version, 'max_sends': 17, 'requests': []}))
            Journal(path/'checkpoints', digest(ex), 'checkpoint', None).append(_initial(ex))
        write(staging/'schedule.json', schedule)
        require(not root.exists(), 'batch_already_prepared')
        staging.rename(root)
    return schedule


def _schedule(root):
    schedule = checked('schedule', _READ(root/'schedule.json'))
    require(Path(schedule['storage_root']) == root, 'schedule_root')
    proof = pair.verify_offline(pair.REPO)
    docs_date = schedule['identity']['service']['documentation_checked_on']
    require(schedule == _assemble(proof, root, docs_date, schedule['prefix_import_s']),
            'schedule_identity_changed')
    return schedule


def _timing(path, *, owner, kind, subject, check_record=checked):
    if not path.exists():
        return None
    value = check_record('timing', _READ(path))
    require((value['owner'], value['kind'], value['subject']) == (owner, kind, subject), 'timing_identity')
    return value


def _saved(ex, *, ledger_type=ProductionLedger, check_record=checked):
    cp, head, repair = ledger_type.checkpoints(ex).read()
    ledger = ledger_type(ex)
    rows = ledger.data['requests']
    slot_root = Path(ex['storage_root'])
    started = _timing(slot_root/'start.json', owner=digest(ex), kind='slot_start', subject=ex['slot'], check_record=check_record)
    ended = _timing(slot_root/'end.json', owner=digest(ex), kind='slot_end', subject=ex['slot'], check_record=check_record)
    require(started is not None or (head['sequence'] == 0 and not rows and not ended), 'unstarted_progress')
    if started:
        require(started['duration_s'] is None and started['outcome_digest'] is None, 'slot_start_changed')
    if ended:
        require(ended['outcome_digest'] == digest(cp)
                and ended['duration_s'] == max(0, ended['observed_at']-started['observed_at']), 'slot_end_changed')

    events = cp['events'] + ([cp['pending_event']] if cp['pending_event'] is not None else [])
    decisions = {e['decision_id']: e for e in events if e.get('route') == 'CHOICE_REQUIRED'
                 and (e.get('selection') or {}).get('source') != 'FORCED_FROM_FROZEN_POOL'}
    by_id = {r['decision_id']: r for r in rows}
    contexts = {path.stem: _READ(path) for path in (ledger.root/'contexts').glob('*.json')}
    require(by_id.keys() <= contexts.keys() <= decisions.keys(), 'orphan_request')
    for did, context in contexts.items():
        require(context == decisions[did]['context'], 'saved_context_changed')
    for did, event in decisions.items():
        pending = cp['phase'] == 'DECISION_READY' and event is cp['pending_event']
        row = by_id.get(did)
        if event['selection'] is not None:
            require(row is not None and row['selection'] == event['selection'], 'request_selection_changed')
        elif not pending and row:
            # A failure between durable SENDING and classification is represented
            # by ledger evidence. It cannot be resumed as a fresh decision.
            require(event['event'] == 'DECISION_FAILURE' and not row['selection'], 'request_ahead')
        if did in contexts and not row:
            require(pending or event['event'] == 'DECISION_FAILURE', 'lost_intent')

    timings = {}
    for path in (ledger.root/'timings').glob('*.json'):
        require(path.stem in by_id, 'orphan_request_timing')
        row = by_id[path.stem]
        timing = _timing(path, owner=digest(ledger.anchor(ex)), kind='request', subject=path.stem, check_record=check_record)
        require(timing['duration_s'] is not None and timing['outcome_digest'] is not None
                and row['send_started'] and (timing['outcome_digest'] == row['transport_digest']
                or row['state'] in ('SENDING', 'UNKNOWN_SEND')), 'request_timing_outcome')
        timings[path.stem] = timing
    require(all(row['state'] in ('INTENT', 'SENDING', 'UNKNOWN_SEND') or row['decision_id'] in timings
                for row in rows), 'missing_request_timing')
    if (slot_root/'episode.json').exists():
        ep = _READ(slot_root/'episode.json')
        require(ep['checkpoint'] == cp and ep['events'] == cp['events'] and ep['final_state'] == cp['state'],
                'episode_changed')
    return {'checkpoint': cp, 'head': head, 'head_repair': repair,
            'requests': rows, 'ledger': ledger, 'started': started is not None,
            'start': started, 'end': ended, 'timings': timings}


def _stoppoint(ex, saved):
    return {'slot': ex['slot'], 'journal_digest': saved['head']['digest'],
            'request_digest': saved['ledger'].head['digest'], 'started': saved['started']}


def _batch(root, schedule, *, read_saved=_saved, check_record=checked):
    snapshots = [read_saved(ex) for ex in schedule['executions']]
    path = root/'stop.json'
    stop = check_record('stop', _READ(path)) if path.exists() else None
    points = [_stoppoint(ex, saved) for ex, saved in zip(schedule['executions'], snapshots, strict=True)]
    witness = root/'stop_digest.json'
    if witness.exists():
        require(stop is not None and _READ(witness) == {'stop_digest': digest(stop)}, 'stop_witness_conflict')
    if stop:
        require(stop['schedule_digest'] == digest(schedule) and stop['points'] == points, 'stop_conflict')
    slots = []
    blocked = False
    for ex, saved in zip(schedule['executions'], snapshots, strict=True):
        cp = saved['checkpoint']
        rows = saved['requests']
        marked = stop and stop['slot'] == ex['slot']
        unknown = sum(r['state'] in ('SENDING', 'UNKNOWN_SEND') for r in rows)
        request_stop = next((row['selection']['status'].upper() for row in rows
                             if row['selection'] and row['selection']['status'] != 'selected'), None)
        if request_stop is None and any(row['state'] == 'FAILED' for row in rows):
            request_stop = 'PROVIDER_FAILURE'
        reason = 'UNKNOWN_SEND' if unknown else cp['reason'] or request_stop
        status = 'TERMINATED' if cp['phase'] == 'TERMINATED' else 'RUNNING' if saved['started'] else 'NOT_RUN'
        if reason and reason not in pair.VALID_REASONS:
            status = 'STOP_TECHNICAL'
        if marked:
            require(not blocked and (stop['status'] != 'CANCELLED' or status in ('RUNNING', 'NOT_RUN')),
                    'stop_status_conflict')
            status = stop['status']
            reason = 'CANCELLED' if status == 'CANCELLED' else stop['reason']
        require(not blocked or not saved['started'], 'out_of_order_progress')
        blocked = blocked or status != 'TERMINATED'
        attempts = sum((row['transport'] or {}).get('network_attempted') is True for row in rows)
        unconfirmed = sum(row['send_started'] and (row['transport'] or {}).get('network_attempted') is None
                          for row in rows)
        slots.append({'slot': ex['slot'], 'allocation_id': ex['allocation_id'], 'status': status, 'reason': reason,
                      'technical_stop': status == 'STOP_TECHNICAL', 'send_quota_used': sum(row['send_started'] for row in rows),
                      'real_calls': 'UNKNOWN' if unconfirmed else attempts,
                      'confirmed_network_attempts': attempts, 'unconfirmed_send_count': unconfirmed,
                      'unknown_send_count': unknown, 'inherited_commits': ex['material']['retained']['state']['placed_count'],
                      'new_commits': sum(e['event'] == 'PLACE' for e in cp['events']) + int(cp['phase'] == 'COMMITTED')})
    require(sum(row['send_quota_used'] for row in slots) <= schedule['global_max_sends'], 'global_budget')
    statuses = {row['status'] for row in slots}
    status = next((s for s in ('STOP_TECHNICAL', 'CANCELLED') if s in statuses),
                  'COMPLETE' if statuses == {'TERMINATED'} else 'IN_PROGRESS')
    return {'status': status, 'slots': slots, 'cancellation_digest': digest(stop)
            if stop and stop['status'] == 'CANCELLED' else None, 'stop_points': points,
            'stop_digest': digest(stop) if stop else None}, snapshots


def _review(path, schedule):
    review = checked('review', _READ(path))
    require(review['schedule_digest'] == digest(schedule) and
            review['permit_digests'] == [digest(grant) for grant in schedule['permits']], 'review_batch')
    return review


def _stop(root, schedule, batch, slot, status, reason, *, make_record=record):
    require(not (root/'stop.json').exists(), 'stop_overwrite')
    value = make_record('stop', schedule_digest=digest(schedule), slot=slot, status=status,
                        reason=reason, points=batch['stop_points'])
    write(root/'stop.json', value)
    write(root/'stop_digest.json', {'stop_digest': digest(value)})


def _run_slot(ex, saved, transport, on_checkpoint, ledger_hook, *, ledger_type=ProductionLedger,
              validate_checkpoint=_checkpoint, make_record=record):
    from .episode import run_episode
    root = Path(ex['storage_root'])
    journal = ledger_type.checkpoints(ex)
    cp, head = saved['checkpoint'], saved['head']
    started = saved['start']
    if started is None:
        started = make_record('timing', owner=digest(ex), kind='slot_start', subject=ex['slot'],
                              duration_s=None, observed_at=time.time(), outcome_digest=None)
        write(root/'start.json', started)
        if on_checkpoint:
            on_checkpoint(ex['slot'], copy.deepcopy(cp))

    def persist(after):
        nonlocal cp, head
        if cp == after:
            return
        validate_checkpoint(after, ex)
        pair._transition(cp, after)
        head = journal.append(after, head)
        cp = after
        if on_checkpoint:
            on_checkpoint(ex['slot'], copy.deepcopy(cp))

    ledger = ledger_type(ex, hook=ledger_hook)
    selector = PackagingRemoteSelector(ex['config'], ledger, ex['job_id'], transport)
    episode = run_episode(ex['task'], selector, ex['config'], job_id=ex['job_id'], method='jev_no_memory',
                          resume=cp, on_checkpoint=persist, training_fork=ex)
    write(root/'episode.json', episode)
    _finish_slot(ex, started, episode['checkpoint'], make_record=make_record)


def _finish_slot(ex, started, cp, *, make_record=record):
    path = Path(ex['storage_root'])/'end.json'
    if not path.exists():
        now = time.time()
        write(path, make_record('timing', owner=digest(ex), kind='slot_end', subject=ex['slot'],
                                duration_s=max(0, now-started['observed_at']), observed_at=now,
                                outcome_digest=digest(cp)))


def _recover_sending(ex, saved):
    ledger = saved['ledger']
    for row in saved['requests']:
        if row['state'] == 'SENDING':
            # This branch in RequestLedger never calls transport.
            did = row['decision_id']
            context = DecisionContext.from_dict(_READ(ledger.root/'contexts'/f'{did}.json'))
            RequestLedger.request(ledger, context, ex['job_id'], did, None)


def run(*, review_path, api_key_file=None, resume=False, on_checkpoint=None, ledger_hook=None):
    """Run, or recover, exactly the already frozen and independently reviewed batch."""
    root = PRODUCTION_ROOT.resolve()
    require((root/'.writer.lock').is_file(), 'missing_batch')
    with exclusive(root):
        schedule = _schedule(root)
        review = _review(review_path, schedule)
        batch, snapshots = _batch(root, schedule)
        launch_path = root/'launch.json'
        launch = {'schedule_digest': digest(schedule), 'review_digest': digest(review)}
        if launch_path.exists():
            require(_READ(launch_path) == launch and resume, 'same_batch_resume_required')
        else:
            require(not resume and batch['status'] == 'IN_PROGRESS'
                    and not any(s['started'] for s in snapshots), 'initial_launch_state')
            write(launch_path, launch)
        if batch['stop_digest']:
            if not (root/'stop_digest.json').exists():
                write(root/'stop_digest.json', {'stop_digest': batch['stop_digest']})
            return batch
        for ex, saved in zip(schedule['executions'], snapshots, strict=True):
            if saved['head_repair']:
                write(_checkpoints(ex).path/'head.json', saved['head'])
            ledger = saved['ledger']
            if ledger.needs_head_repair:
                write(ledger.journal.path/'head.json', ledger.head)
            _recover_sending(ex, saved)
        batch, snapshots = _batch(root, schedule)
        for ex, saved, status in zip(schedule['executions'], snapshots, batch['slots'], strict=True):
            if status['status'] == 'TERMINATED':
                _finish_slot(ex, saved['start'], saved['checkpoint'])
                continue
            if status['status'] == 'STOP_TECHNICAL':
                _finish_slot(ex, saved['start'], saved['checkpoint'])
                return batch
            transport = JevTransport(ex['config'], api_key_file=api_key_file, redact_response_credentials=True)
            token = _AUTHORITY.set(digest(ex))
            try:
                _run_slot(ex, saved, transport, on_checkpoint, ledger_hook)
            except Exception as exc:
                # Fail closed without persisting arbitrary exception strings.
                batch, states = _batch(root, schedule)
                state = states[pair.SEQUENCE.index(ex['slot'])]
                _recover_sending(ex, state)
                batch, _ = _batch(root, schedule)
                if state['started']:
                    _finish_slot(ex, state['start'], state['checkpoint'])
                if batch['status'] != 'STOP_TECHNICAL':
                    _stop(root, schedule, batch, ex['slot'], 'STOP_TECHNICAL',
                          getattr(exc, 'code', 'D1_RUNTIME_ERROR'))
            finally:
                _AUTHORITY.reset(token)
            batch, _ = _batch(root, schedule)
            if batch['status'] == 'STOP_TECHNICAL':
                break
        return batch


def cancel(reason):
    root = PRODUCTION_ROOT.resolve()
    require((root/'.writer.lock').is_file(), 'missing_batch')
    with exclusive(root):
        schedule = _schedule(root)
        batch, snapshots = _batch(root, schedule)
        require(batch['status'] == 'IN_PROGRESS' and bool(reason.strip()), 'cancel_state')
        index = next(i for i, row in enumerate(batch['slots']) if row['status'] != 'TERMINATED')
        ex, saved = schedule['executions'][index], snapshots[index]
        _stop(root, schedule, batch, ex['slot'], 'CANCELLED', reason)
        if saved['started']:
            _finish_slot(ex, saved['start'], saved['checkpoint'])
        return _batch(root, schedule)[0]


def read_production(root=PRODUCTION_ROOT):
    root = Path(root).resolve()
    require(root == PRODUCTION_ROOT.resolve(), 'registered_root_required')
    with (root/'.writer.lock').open('rb') as lock:
        fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        schedule = _schedule(root)
        batch, saved = _batch(root, schedule)
        return schedule, batch, saved


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('prepare').add_argument('--documentation-checked-on', required=True)
    for command in ('run', 'resume'):
        run_parser = commands.add_parser(command)
        run_parser.add_argument('--review', type=Path, required=True)
        run_parser.add_argument('--api-key-file', type=Path)
    commands.add_parser('summarize')
    commands.add_parser('cancel').add_argument('--reason', required=True)
    args = parser.parse_args()
    if args.command == 'prepare':
        schedule = prepare(documentation_checked_on=args.documentation_checked_on)
        value = {'root': schedule['storage_root'], 'schedule_digest': digest(schedule),
                 'permit_digests': [digest(grant) for grant in schedule['permits']]}
    elif args.command == 'summarize':
        from jev_d1_metrics import read_production_metrics_v1
        value = read_production_metrics_v1(PRODUCTION_ROOT)
    elif args.command == 'cancel':
        value = cancel(args.reason)
    else:
        value = run(review_path=args.review, api_key_file=args.api_key_file, resume=args.command == 'resume')
    print(canonical(value))
    return int(value.get('status') == 'STOP_TECHNICAL')


if __name__ == '__main__':
    # The episode imports this module by its package name. Keep the admission
    # ContextVar and ledger classes in that same instance when launched with -m.
    from .packaging_d1_production import main as production_main
    sys.exit(production_main())

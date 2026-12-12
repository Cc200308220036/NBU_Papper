"""Read-only archive audit and local-double probes in a disposable directory."""
import copy
import hashlib
import json
import os
from contextlib import ExitStack
from importlib import metadata
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
from unittest.mock import patch

from semantic_pallet_planner.evaluation import state as evaluation
from semantic_pallet_planner.jev_select import episode, execution, packaging_jev_v13, transport
from semantic_pallet_planner.jev_select import packaging_pair_driver as driver
from semantic_pallet_planner.jev_select.candidates import CandidateProvider
from semantic_pallet_planner.jev_select.contracts import CandidateBundle, JevSelectError, digest, validate_schema
from semantic_pallet_planner.jev_select.ledger import read, write
from semantic_pallet_planner.jev_select.packaging_runtime import build_context, no_policy
from semantic_pallet_planner.jev_select.selector import bind_decision
from semantic_pallet_planner.jev_select.stability import balance_adapter, exact_adapter, monitor
from semantic_pallet_planner.o4.extensions.e2.protocol import observation

ROOT = Path(__file__).resolve().parents[3]
DEV = ROOT / 'semantic_pallet_planner/outputs/JEV_JM_DESC_PAIR_DRIVER_20261201_01'
PARENT = DEV.with_name('JEV_JM_DESC_PAIR_START_QA_20261201_02')
HEAD = '1992bdfd9094801e7daafb5f8ad29333a2d10d05'
SEQUENCE = ['A_R1', 'B_R1', 'B_R2', 'A_R2']
PAIR = {'A': ('E2_00986aa3a14df465', -300, 87.5),
        'B': ('E2_2aeba209df8e7121', 80, -12.5)}


def emit(check, **facts):
    print(json.dumps({'check': check, **facts}, ensure_ascii=False, sort_keys=True), flush=True)


def git_blob(revision, path):
    return subprocess.check_output(['git', 'show', f'{revision}:{path}'], cwd=ROOT)


def check_rows(rows, *, navigation_blob=False):
    for row in rows:
        path = row['path']
        raw = (ROOT / path).read_bytes()
        if navigation_blob and path == 'docs/03_阶段产出分析/Jev/README.md':
            raw = git_blob(HEAD, path)
        assert (len(raw), hashlib.sha256(raw).hexdigest()) == (row['bytes'], row['sha256']), path
    return len(rows)


def archive_checks():
    identity = read(DEV / 'source_identity.json')
    counts = {
        'developer_manifest': check_rows(read(DEV / 'delivery_manifest.json')['files'], navigation_blob=True),
        'parent_qa_manifest': check_rows(read(PARENT / 'delivery_manifest.json')['files']),
        'developer_runtime_source': check_rows(identity['source']['source_files']),
        'protected_files': check_rows(read(DEV / 'original_integrity.json')['files']),
    }
    assert digest(identity) == read(DEV / 'handoff.json')['runtime_identity_digest']
    for name in ('stable', 'unstable', 'monitor_error', 'unknown_send'):
        case = DEV / 'constructed_cases' / name
        schedule, result = read(case / 'schedule.json'), read(case / 'result.json')
        assert schedule['sequence'] == SEQUENCE and result['planned_slots'] == 4
        assert result['schedule_digest'] == digest(schedule)
        assert (result['real_calls_authorized'], result['real_calls']) == (0, 0)
        for ex, slot in zip(schedule['executions'], SEQUENCE):
            loc = case / 'slots' / slot
            activation = read(loc / 'activation.json')
            assert ex['slot'] == slot and activation['execution_digest'] == digest(ex)
            assert activation['authorization'] == read(loc / 'ledger/anchor.json')
            assert activation['authorization']['maximum_test_double_sends'] == 17
            first = activation['initial_checkpoint']['pending_event']
            assert len(first['bundle']['selectable_candidates']) == 48
            assert first['selection']['model_call_count'] == 0
            assert first['proposed_action']['candidate_id'] == PAIR[ex['role']][0]
            last_digest, count = digest(activation), 0
            for count, stage in enumerate(sorted((loc / 'stages').glob('*.json')), 1):
                journal = read(stage)
                driver.sealed(journal, 'journal')
                assert (journal['sequence'], journal['previous_digest'], journal['execution_digest']) == (
                    count, last_digest, digest(ex))
                last_digest = digest(journal)
            assert read(loc / 'checkpoint_head.json') == {'sequence': count, 'digest': last_digest}
        emit('archived_case', name=name, status=result['status'],
             slots=[(s['status'], s['reason'], s['new_commits'], s['test_double_sends']) for s in result['slots']])
    emit('archive_bytes', **counts)


class ForbiddenOperation(BaseException):
    pass


def forbidden(*args, **kwargs):
    raise ForbiddenOperation('forbidden operation reached')


def place_item(state, candidate, item):
    item = copy.deepcopy(item)
    item.update(pose=copy.deepcopy(candidate['pose']),
                oriented_size_mm=list(candidate['oriented_size_mm']),
                supported_load_kg=0.0, support_fractions=[])
    return copy.deepcopy(state['placed_items']) + [item]


def project(state, candidate):
    item = next(item for item in state['available_items'] if item['item_id'] == candidate['pick_item_id'])
    return place_item(state, candidate, item)


def guards(stack):
    for target, name in ((socket.socket, 'connect'), (transport, 'credential'),
                         (CandidateProvider, 'build'), (exact_adapter, 'assess_candidate'),
                         (balance_adapter, 'assess_candidate'), (monitor, 'monitor_selected_action'),
                         (execution, 'commit_physical'), (episode, 'decision_inputs'),
                         (packaging_jev_v13, 'capture_start')):
        stack.enter_context(patch.object(target, name, forbidden))
    stack.enter_context(patch.object(evaluation, 'apply_candidate', project))


class Ports(driver.ConstructedRuntime):
    def __init__(self, *, choices=0, status='STABLE'):
        super().__init__({'fixture': 'QA_ONLY', 'choices': choices, 'first_slot_status': status})
        self.monitored = []
        self.committed = []
        self.slots = {}

    def attach(self, schedule):
        self.slots = {e['job_id']: e['slot'] for e in schedule['executions']}
        self.template = schedule['executions'][0]['material']['first_step']['candidate']

    def decision_inputs(self, state, task, config, job_id, did, **kwargs):
        req = observation(state, task['instruction_text'], [])
        policy = no_policy(req)
        candidates = []
        if self.spec['choices'] > 0 and state['placed_count'] < 2 + self.spec['choices']:
            item = state['pending_items'][0]['item']
            for index in range(2):
                fp = digest(['QA_SYNTHETIC', did, index])
                candidate = copy.deepcopy(self.template)
                candidate.update(candidate_id='E2_'+fp[:16], candidate_fingerprint=fp, pick_item_id=item['item_id'],
                                 oriented_size_mm=[item['dimensions_mm'][k] for k in ('length', 'width', 'height')],
                                 pose={'x_mm': float(index * 10), 'y_mm': 0., 'z_base_mm': 0., 'yaw_deg': 0})
                candidates.append(candidate)
        pool = CandidateBundle.from_dict({
            'version': 'jev_candidate_bundle_v13', 'observation_digest': req['observation_digest'],
            'candidate_backend': 'e2_original_v1', 'generator_config_digest': digest('QA_SYNTHETIC'),
            'physical_candidates': candidates, 'selectable_candidates': candidates,
            'physical_digest': digest(candidates), 'selectable_digest': digest(candidates), 'generation_counts': [],
            'selectable_pool': 'physical_feasible', 'policy_digest': digest(policy.data),
            'experiment_protocol': config['experiment_protocol'], 'business_mode': config['business_mode'],
        })
        return req, policy, pool, bind_decision(build_context(config, req, pool, policy), job_id, did, config=config)

    def monitor_selected_action(self, state, candidate, event, config):
        did = event['decision_id']
        status = self.spec['first_slot_status'] if self.slots[event['context']['local_binding']['job_id']] == 'A_R1' else 'STABLE'
        self.monitored.append(did)
        result = {'version': 'jm_pair_monitor_double_v1', 'status': status, 'scope': driver.SCOPE}
        row = {'version': 'selected_action_monitor_v1', 'binding': monitor.binding(state, candidate, event, config),
               'status': status, 'result': result, 'attempted': True, 'committed': False,
               'result_digest': digest(result)}
        return dict(row, credential_digest=digest(row))

    def commit_physical(self, state, regions, req, pool, context, selection, config, *, monitor, monitor_event):
        chosen = self.resolve_display_id(context, selection.data['selected_display_id'], req, pool, config)
        driver.validate_constructed_monitor(monitor, state, chosen, monitor_event, config, require_stable=True)
        self.committed.append(monitor_event['decision_id'])
        after = copy.deepcopy(state)
        item = next(x['item'] for x in after['pending_items'] if x['item']['item_id'] == chosen['pick_item_id'])
        after['placed_items'] = place_item(after, chosen, item)
        after['pending_items'] = [x for x in after['pending_items'] if x['item']['item_id'] != item['item_id']]
        after['placed_count'] += 1
        after['event_index'] += 1
        return after


class FakeTransport:
    origin = 'test_double'
    scope = 'CONSTRUCTED_FAKE_TRANSPORT'

    def __init__(self):
        self.calls = 0

    def complete(self, body):
        assert body['state']['memories'] == []
        self.calls += 1
        labels = sorted(body['questions']['next_action']['criteria'])
        payload = {'model': body['model'], 'answers': {'next_action': {
            'type': 'choice', 'choice': labels[0],
            'probabilities': {label: float(i == 0) for i, label in enumerate(labels)}, 'confidence': 1.0}}}
        return transport.outcome('OK', json.dumps(payload).encode(), http_status=200, network_attempted=False)


class Interrupted(BaseException):
    pass


def prepare(location, **spec):
    ports = Ports(**spec)
    schedule = driver.freeze_schedule(location, evidence_root=ROOT, test_double_spec=ports.spec)
    ports.attach(schedule)
    return schedule, ports, FakeTransport()


def resume(location):
    schedule = read(location / 'schedule.json')
    spec = schedule['executions'][0]['test_double_spec']
    ports = Ports(choices=spec['choices'], status=spec['first_slot_status'])
    ports.attach(schedule)
    driver._CHECKED_CHECKPOINTS.clear()
    return schedule, ports, FakeTransport()


def run(schedule, ports, fake, **hooks):
    return driver.run_batch(schedule, evidence_root=ROOT, runtime=ports, transport=fake, **hooks)


def refusal(call):
    try:
        call()
    except (JevSelectError, OSError) as exc:
        return getattr(exc, 'code', type(exc).__name__)
    raise AssertionError('expected rejection')


def interrupt(call):
    try:
        call()
    except Interrupted:
        return
    raise AssertionError('interruption did not occur')


def counts(ports, fake):
    return [len(ports.monitored), len(ports.committed), fake.calls]


def nominal(parent):
    for status, reason, expected in (
        ('STABLE', 'STOP_NO_PHYSICAL_CANDIDATE', [4, 4, 0]),
        ('UNSTABLE', 'PREDICTED_STATIC_INSTABILITY', [4, 3, 0]),
        ('UNASSESSABLE', 'STABILITY_UNASSESSABLE', [1, 0, 0]),
        ('ERROR', 'STABILITY_MONITOR_ERROR', [1, 0, 0]),
    ):
        schedule, ports, fake = prepare(parent / status, status=status)
        seen = []
        result = run(schedule, ports, fake, on_checkpoint=lambda slot, cp: seen.append((slot, cp['phase'])))
        assert result['planned_slots'] == 4 and [s['slot'] for s in result['slots']] == SEQUENCE
        assert result['slots'][0]['reason'] == reason and counts(ports, fake) == expected
        first = schedule['executions'][0]
        assert seen[:2] == [('A_R1', 'SELECTED'), ('A_R1', 'MONITORED')]
        assert (('A_R1', 'COMMITTED') in seen) == (status == 'STABLE')
        saved = driver.validate_saved(first)['checkpoint']
        if status != 'STABLE':
            assert saved['state'] == first['material']['retained']['state']
            assert sum(event['context'] is not None for event in saved['events']) == 1
        if status in ('ERROR', 'UNASSESSABLE'):
            assert result['status'] == 'STOP_TECHNICAL'
            assert [s['status'] for s in result['slots'][1:]] == ['NOT_RUN'] * 3
        emit('nominal', status=status, reason=reason, double_counts=expected, saved_phases=seen)


def start_and_refusals(parent):
    proof = driver.verify_offline(ROOT)
    assert len(proof['validation_result']['checks']) == 1231
    assert len(proof['task']['items']) == 19
    states = []
    for role, material in proof['materials'].items():
        retained = material['retained']
        assert retained['arrival_cursor'] == 4
        assert [row['item']['item_id'] for row in retained['state']['pending_items']] == ['item_01', 'item_02', 'item_04']
        placed, = retained['state']['placed_items']
        assert placed['item_id'] == 'item_03' and placed['supported_load_kg'] == 0 and placed['support_fractions'] == []
        assert placed['top_load_limit_kg_synthetic'] == 54
        candidate = material['first_step']['candidate']
        expected_id, x, y = PAIR[role]
        assert candidate['candidate_id'] == expected_id
        assert candidate['pose'] == {'x_mm': x, 'y_mm': y, 'z_base_mm': 0, 'yaw_deg': 0}
        assert candidate['pick_item_id'] == 'item_02' and candidate['oriented_size_mm'] == [600, 395, 320]
        assert len(retained['bundle']['selectable_candidates']) == 48
        states.append((retained['state'], retained['bundle'], retained['context']['display_mapping']))
    assert states[0] == states[1]
    emit('fixed_start', archive_checks=1231, arrival_cursor=4, inherited_commits=1, pool=48,
         pairs=PAIR, identity=digest(driver.current_identity()))
    schedule, ports, fake = prepare(parent / 'refused')
    for key, change in {
        'root': lambda s: s['executions'][0].update(storage_root=s['executions'][1]['storage_root']),
        'action': lambda s: s['executions'][0]['material']['first_step']['candidate']['pose'].update(x_mm=7),
        'identity': lambda s: s['executions'][0]['runtime_identity'].update(policy_sha256='0' * 64),
        'budget': lambda s: (s['executions'][0].update(max_sends=16), s['executions'][1].update(max_sends=18)),
    }.items():
        changed = copy.deepcopy(schedule)
        change(changed)
        for ex in changed['executions']:
            driver.seal(ex)
        driver.seal(changed)
        emit('schedule_rejection', field=key, code=refusal(lambda: run(changed, ports, fake)))
    for key in ('jm_v13_start', 'jm_v13_execution'):
        emit('legacy_rejection', schema=key, code=refusal(lambda: validate_schema(key, schedule['executions'][0])))
    fake.origin = 'jev'
    emit('transport_rejection', code=refusal(lambda: run(schedule, ports, fake)))
    assert not Path(schedule['storage_root']).exists() and counts(ports, fake) == [0, 0, 0]
    target = parent / 'changed-evidence'
    policy = read(driver.POLICY)
    anchor = policy['files'][0]['path']
    (target / anchor).parent.mkdir(parents=True)
    (target / anchor).write_bytes((ROOT / anchor).read_bytes() + b' ')
    emit('archive_tamper_rejection', code=refusal(
        lambda: driver.freeze_schedule(parent / 'never-started', evidence_root=target, test_double_spec=ports.spec)))
    assert not (parent / 'never-started').exists()


def recovery(parent):
    for phase, pre, more in (
        ('SELECTED', [0, 0, 0], [4, 4, 0]),
        ('MONITORED', [1, 0, 0], [3, 4, 0]),
        ('COMMITTED', [1, 1, 0], [3, 3, 0]),
    ):
        location = parent / phase
        schedule, ports, fake = prepare(location)
        ex = schedule['executions'][0]

        def after_checkpoint(slot, cp):
            if slot == 'A_R1' and cp['phase'] == phase:
                raise Interrupted()

        interrupt(lambda: run(schedule, ports, fake, on_checkpoint=after_checkpoint))
        assert counts(ports, fake) == pre
        saved = driver.validate_saved(ex)['checkpoint']['pending_event']
        schedule, ports, fake = resume(location)
        result = run(schedule, ports, fake)
        assert result['status'] == 'COMPLETE' and counts(ports, fake) == more
        event = driver.validate_saved(ex)['checkpoint']['events'][0]
        assert event['selection'] == saved['selection']
        if saved['monitor'] is not None:
            assert event['monitor'] == saved['monitor']
        run(schedule, ports, fake)
        assert counts(ports, fake) == more
        emit('persistent_recovery', phase=phase, before=pre, additional=more,
             saved_selection=digest(saved['selection']), final_monitor=digest(event['monitor']))
    first, second = schedule['executions'][:2]
    anchor = Path(first['storage_root']) / 'ledger/anchor.json'
    write(anchor, read(Path(second['storage_root']) / 'ledger/anchor.json'))
    emit('wrong_saved_ledger', code=refusal(lambda: run(schedule, ports, fake)), additional=[0, 0, 0])
    assert counts(ports, fake) == more


def sending_and_ledger_loss(parent):
    for crash_state in ('SENDING', 'RESPONSE_SAVED'):
        location = parent / crash_state
        schedule, ports, fake = prepare(location, choices=1)

        def after_ledger(stage, row):
            if stage == crash_state:
                raise Interrupted()

        interrupt(lambda: run(schedule, ports, fake, ledger_hook=after_ledger))
        requests_path = Path(schedule['executions'][0]['storage_root']) / 'ledger/requests.json'
        document = read(requests_path)
        assert document['requests'][0]['state'] == crash_state
        pre = counts(ports, fake)
        if crash_state == 'RESPONSE_SAVED':
            assert pre == [1, 1, 1]
            document['requests'] = []
            write(requests_path, driver.seal(document))
        schedule, ports, fake = resume(location)
        try:
            result = run(schedule, ports, fake)
        except JevSelectError as exc:
            if crash_state == 'SENDING':
                raise
            emit('lost_saved_request', code=exc.code, additional=counts(ports, fake))
            continue
        if crash_state == 'SENDING':
            assert pre == [1, 1, 0] and counts(ports, fake) == [0, 0, 0]
            assert result['slots'][0]['reason'] == 'UNKNOWN_SEND'
            assert [s['status'] for s in result['slots'][1:]] == ['NOT_RUN'] * 3
            assert read(requests_path)['requests'][0]['state'] == 'UNKNOWN_SEND'
            assert run(schedule, ports, fake) == result and counts(ports, fake) == [0, 0, 0]
            emit('unknown_send_recovery', before=pre, additional=counts(ports, fake),
                 reported_test_double_sends=result['slots'][0]['test_double_sends'])
        else:
            emit('lost_saved_request', before=pre, additional=counts(ports, fake), status=result['status'],
                 accepted_missing_row=True, first_slot_resent=fake.calls == 4)


def split_write(parent):
    location = parent / 'split-write'
    schedule, ports, fake = prepare(location)
    real_write = driver.write

    def stop_before_head(path, value):
        if path.name == 'checkpoint_head.json' and value['sequence'] == 2:
            raise Interrupted()
        real_write(path, value)

    with patch.object(driver, 'write', stop_before_head):
        interrupt(lambda: run(schedule, ports, fake))
    root = Path(schedule['executions'][0]['storage_root'])
    journal = read(root / 'stages/000002.json')
    assert journal['checkpoint']['phase'] == 'COMMITTED' and counts(ports, fake) == [1, 1, 0]
    head = read(root / 'checkpoint_head.json')
    assert head['sequence'] == 1
    schedule, ports, fake = resume(location)
    emit('split_journal_head', durable=journal['checkpoint']['phase'], head_sequence=head['sequence'],
         code=refusal(lambda: run(schedule, ports, fake)), additional=counts(ports, fake))


def full_budget(parent):
    schedule, ports, fake = prepare(parent / 'full-budget', choices=17)
    result = run(schedule, ports, fake)
    assert result['status'] == 'COMPLETE' and result['proposed_max_sends'] == 68
    assert [row['test_double_sends'] for row in result['slots']] == [17] * 4
    assert counts(ports, fake) == [72, 72, 68]
    emit('full_budget', per_slot=[17] * 4, total=68, double_counts=counts(ports, fake))


def process_child(mode, location):
    assert location.name == 'process-crash' and location.parent.parent == Path(tempfile.gettempdir()).resolve()
    assert location.parent.name.startswith('nbu-pair-qa-') and location.parent.is_dir()
    if mode == 'persist-exit':
        schedule, ports, fake = prepare(location)

        def checkpoint(slot, cp):
            if slot == 'A_R1' and cp['phase'] == 'COMMITTED':
                emit('child_exit', phase=cp['phase'], double_counts=counts(ports, fake),
                     selection=digest(cp['pending_event']['selection']), monitor=digest(cp['pending_event']['monitor']))
                os._exit(23)

        run(schedule, ports, fake, on_checkpoint=checkpoint)
        raise AssertionError('COMMITTED hook not reached')
    schedule, ports, fake = resume(location)
    ex = schedule['executions'][0]
    saved = driver.validate_saved(ex)['checkpoint']
    assert saved['phase'] == 'COMMITTED'
    result = run(schedule, ports, fake)
    first = driver.validate_saved(ex)['checkpoint']['events'][0]
    assert result['status'] == 'COMPLETE' and counts(ports, fake) == [3, 3, 0]
    assert first['selection'] == saved['pending_event']['selection'] and first['monitor'] == saved['pending_event']['monitor']
    emit('child_resume', phase=saved['phase'], additional=counts(ports, fake),
         selection=digest(first['selection']), monitor=digest(first['monitor']), status=result['status'])


def process_recovery(parent):
    for mode, code in (('persist-exit', 23), ('persist-resume', 0)):
        result = subprocess.run([sys.executable, str(Path(__file__).resolve()), mode, str(parent / 'process-crash')],
                                cwd=ROOT, check=False)
        assert result.returncode == code, (mode, result.returncode)
        emit('child_exit_code', mode=mode, code=result.returncode)


def main():
    emit('environment', python=sys.version.split()[0],
         packages={k: metadata.version(k) for k in ('jsonschema', 'numpy', 'scipy')})
    if sys.argv[1:] == ['archive']:
        archive_checks()
        return
    if len(sys.argv) == 3 and sys.argv[1] in ('persist-exit', 'persist-resume'):
        with ExitStack() as stack:
            guards(stack)
            process_child(sys.argv[1], Path(sys.argv[2]))
        return
    with tempfile.TemporaryDirectory(prefix='nbu-pair-qa-') as tmp, ExitStack() as stack:
        guards(stack)
        parent = Path(tmp).resolve()
        if sys.argv[1:] == ['budget']:
            full_budget(parent)
        elif sys.argv[1:] == ['process']:
            process_recovery(parent)
        elif not sys.argv[1:]:
            start_and_refusals(parent)
            nominal(parent)
            recovery(parent)
            sending_and_ledger_loss(parent)
            split_write(parent)
        else:
            raise SystemExit('usage: recheck.py [archive|budget|process]')


if __name__ == '__main__':
    main()

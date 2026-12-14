"""C1 production route qualification with the real v3 monitor and physical commit."""

from collections import Counter
import copy
from dataclasses import replace
import json
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch

import pytest

from jev_d1_metrics import _pair, read_c1_verification_metrics_v1
from semantic_pallet_planner.jev_select import packaging_c1_production as c1
from semantic_pallet_planner.jev_select.contracts import digest
from semantic_pallet_planner.jev_select.dataset_j4 import offline_dataset_guard
from semantic_pallet_planner.jev_select.ledger import read, write


def worker(root, halt):
    """Record boundary invocations across process exits without substituting physics."""
    from semantic_pallet_planner.jev_select import episode, execution
    from semantic_pallet_planner.jev_select.stability import exact_adapter, monitor

    def witness(kind, decision):
        with (root.parent / 'boundary.log').open('a', encoding='utf-8') as log:
            log.write(f'{kind} {decision}\n')

    real_monitor = monitor.monitor_selected_action
    real_commit = execution.commit_physical
    real_inputs = episode.decision_inputs

    def assess(*args):
        witness('monitor', args[2]['decision_id'])
        return real_monitor(*args)

    def commit(*args, **kwargs):
        result = real_commit(*args, **kwargs)
        witness('commit', kwargs['monitor_event']['decision_id'])
        return result

    def inputs(*args, **kwargs):
        witness('generate', args[4])
        return real_inputs(*args, **kwargs)

    def checkpoint(slot, cp):
        if slot == 'A_R1' and cp['phase'] == halt:
            raise SystemExit(73)
        if halt == 'UNSTABLE' and slot == 'B_R1' and cp['phase'] == 'SELECTED':
            raise SystemExit(73)

    def request_stage(stage, row):
        if stage == 'SENDING':
            witness('fixture_sending', row['decision_id'])
        if stage == halt:
            raise SystemExit(73)

    real_kernel = exact_adapter.assess_candidate

    def fixture_monitor(*args):
        return replace(real_kernel(*args), status=halt, reason_code='QUALIFICATION_FIXTURE')

    with offline_dataset_guard() as guard, patch.object(monitor, 'monitor_selected_action', assess), \
         patch.object(execution, 'commit_physical', commit), patch.object(episode, 'decision_inputs', inputs):
        try:
            if halt in ('UNASSESSABLE', 'UNSTABLE'):
                with patch.object(exact_adapter, 'assess_candidate', fixture_monitor):
                    result = c1.run_verification(root, on_checkpoint=checkpoint)
            else:
                result = c1.run_verification(root, on_checkpoint=checkpoint, ledger_hook=request_stage)
        finally:
            assert guard == {'credential_reads': 0, 'network_attempts': 0}
    print(json.dumps(result))


def child(root, halt='NONE', *, exit_code=0):
    completed = subprocess.run([sys.executable, str(Path(__file__).resolve()), str(root), halt],
                               text=True, capture_output=True, timeout=180)
    assert completed.returncode == exit_code, completed.stderr + completed.stdout
    return json.loads(completed.stdout) if completed.stdout else None


def cli(command, root, *, executable=sys.executable):
    return subprocess.run([executable, '-m', c1.__name__, command, str(root)],
                          text=True, capture_output=True, timeout=45)


def witnesses(root):
    return Counter(tuple(line.split()) for line in (root.parent/'boundary.log').read_text().splitlines())


def test_prepare_readback_identity_drift_and_slot_isolation(tmp_path, capsys):
    root = tmp_path/'verification'
    prepared = cli('prepare', root)
    readback = cli('validate', root)
    assert prepared.returncode == readback.returncode == 0, prepared.stderr + readback.stderr
    first, second = map(json.loads, (prepared.stdout, readback.stdout))
    assert first['status'] == 'PREPARED' and second['status'] == 'VALIDATED'
    assert {k: v for k, v in first.items() if k != 'status'} == {k: v for k, v in second.items() if k != 'status'}
    schedule, batch, snapshots = c1.read_verification(root)
    assert [row['slot'] for row in batch['slots']] == ['A_R1', 'B_R1', 'B_R2', 'A_R2']
    assert [row['status'] for row in batch['slots']] == ['NOT_RUN'] * 4
    ids = c1._pinned(c1.PLAN, c1.PLAN_SHA)['slots']
    for ex, expected, saved, label in zip(schedule['executions'], ids, snapshots,
                                         ('C11', 'C25', 'C25', 'C11'), strict=True):
        cp = saved['checkpoint']
        assert cp['phase'] == 'SELECTED' and cp['cursor'] == 6 and cp['events'] == []
        assert cp['state']['placed_count'] == 3 and saved['requests'] == []
        assert cp['pending_event']['selection']['selected_display_id'] == label
        assert cp['pending_event']['selection']['model_call_count'] == 0
        assert len(cp['pending_event']['bundle']['selectable_candidates']) == 48
        assert cp['pending_event']['monitor'] is None
        assert ex['first_request_id'] == expected['first_request_id']
        assert ex['first_decision_id'] == cp['pending_event']['decision_id'] == expected['first_decision_id']
        assert ex['ledger_id'] == expected['ledger_id']
    assert len({x['job_id'] for x in schedule['executions']}) == 4
    assert len({x['storage_root'] for x in schedule['executions']}) == 4
    assert len({digest(s['checkpoint']['pending_event']['bundle']) for s in snapshots}) == 1
    assert len({digest(s['checkpoint']['pending_event']['context']['display_mapping']) for s in snapshots}) == 1
    assert not list(root.rglob('permit.json'))

    # Same Python binary under a different interpreter path is a real frozen environment change.
    alternate_python = tmp_path/'alternate-python'
    alternate_python.symlink_to(sys.executable)
    drift = cli('validate', root, executable=str(alternate_python))
    assert drift.returncode == 1 and drift.stderr == 'c1_production_operator_identity_changed\n'
    assert cli('validate', root).returncode == 0
    receipt = root/'slots/B_R1/ledger/binding.json'
    before = receipt.read_bytes()
    try:
        receipt.write_bytes((root/'slots/A_R1/ledger/binding.json').read_bytes())
        rejected = cli('validate', root)
        assert rejected.returncode == 1 and rejected.stderr == 'd1_permit_slot\n'
    finally:
        receipt.write_bytes(before)
    assert cli('validate', root).returncode == 0
    with capsys.disabled():
        print(json.dumps({'readback': second, 'alternate_interpreter': drift.stderr.strip(),
                          'cross_slot_ledger': rejected.stderr.strip()}, ensure_ascii=False))


def test_cross_process_resume_real_monitor_and_commit(tmp_path, capsys):
    root = tmp_path/'verification'
    c1.prepare(root)
    child(root, 'MONITORED', exit_code=73)
    schedule, _, saved = c1.read_verification(root)
    ex = schedule['executions'][0]
    did = ex['first_decision_id']
    first = saved[0]['checkpoint']
    assert first['phase'] == 'MONITORED' and first['pending_event']['monitor']['status'] == 'STABLE'
    assert saved[0]['requests'] == [] and first['state']['placed_count'] == 3
    assert witnesses(root) == {('monitor', did): 1}

    # Crash after the durable checkpoint append but before the head update.
    head_path = root/'slots/A_R1/checkpoints/head.json'
    start_path = head_path.with_name('000000.json')
    write(head_path, {'sequence': 0, 'digest': digest(read(start_path))})
    child(root, 'COMMITTED', exit_code=73)
    _, _, saved = c1.read_verification(root)
    committed = saved[0]['checkpoint']
    assert committed['phase'] == 'COMMITTED' and committed['state']['placed_count'] == 4
    assert committed['pending_event']['monitor'] == first['pending_event']['monitor']
    assert witnesses(root) == {('monitor', did): 1, ('commit', did): 1}

    child(root, 'SELECTION_SAVED', exit_code=73)
    _, _, saved = c1.read_verification(root)
    request = saved[0]['requests'][0]
    assert request['decision_id'].endswith('_D0004') and request['state'] == 'SELECTION_SAVED'
    assert saved[0]['checkpoint']['phase'] == 'DECISION_READY'
    assert witnesses(root)[('fixture_sending', request['decision_id'])] == 1
    batch = child(root)
    assert batch['status'] == 'COMPLETE' and batch['real_calls'] == batch['permits_issued'] == 0
    assert all(row['status'] == 'TERMINATED' for row in batch['slots'])
    _, _, saved = c1.read_verification(root)
    trace = witnesses(root)
    for execution, slot in zip(schedule['executions'], saved, strict=True):
        first_id = execution['first_decision_id']
        assert trace[('monitor', first_id)] == trace[('commit', first_id)] == 1
        assert trace[('generate', first_id)] == trace[('fixture_sending', first_id)] == 0
        first_event = next(event for event in slot['checkpoint']['events'] if event['decision_id'] == first_id)
        assert first_event['event'] == 'PLACE' and first_event['monitor']['status'] == 'STABLE'
        assert first_event['action'] == first_event['proposed_action']
        assert first_event['after']['placed_items'][-1]['item_id'] == 'item_01'
        assert first_event['after']['placed_items'][-1]['pose'] == execution['material']['first_step']['candidate']['pose']
    assert trace[('fixture_sending', request['decision_id'])] == 1
    assert saved[0]['requests'][0] == request
    metrics = read_c1_verification_metrics_v1(root)
    assert metrics['whole_order'] == {'items': 18, 'volume_mm3': 849505750, 'mass_kg': 106.187}
    assert metrics['valid_pairs'] == 2 and metrics['research_result'] == 'NOT_RUN'
    for row in metrics['slots']:
        diag = row['diagnostics']
        assert diag['inherited']['items'] == 3 and diag['inherited_stable_evidenced']
        assert diag['first_step_monitor_results'] == 1
        assert diag['loading']['placed_item_ratio'] == (row['new_commits'] + 3) / 18
    for comparison in metrics['pairs']:
        assert comparison['delta_b_minus_a'] == comparison['delta_superset_b_minus_a']
    with capsys.disabled():
        print(json.dumps({'cross_process_batch': batch, 'whole_order': metrics['whole_order'],
                          'slot_metrics': [{k: row['diagnostics'][k] for k in
                                           ('inherited', 'new_commits', 'first_step_monitor_results', 'monitor_statuses')}
                                           for row in metrics['slots']],
                          'first_steps': [{'slot': ex['slot'], 'decision_id': ex['first_decision_id'],
                                           'monitor_calls': trace[('monitor', ex['first_decision_id'])],
                                           'commit_calls': trace[('commit', ex['first_decision_id'])],
                                           'generate_calls': trace[('generate', ex['first_decision_id'])],
                                           'send_intents': trace[('fixture_sending', ex['first_decision_id'])]}
                                          for ex in schedule['executions']],
                          'fixture_choice_reused': request['decision_id']}, ensure_ascii=False))


def test_interrupted_sending_stops_batch_without_resend(tmp_path, capsys):
    root = tmp_path/'verification'
    c1.prepare(root)
    child(root, 'SENDING', exit_code=73)
    _, _, snapshots = c1.read_verification(root)
    row = snapshots[0]['requests'][0]
    assert row['state'] == 'SENDING' and witnesses(root)[('fixture_sending', row['decision_id'])] == 1
    batch = child(root)
    assert batch['status'] == 'STOP_TECHNICAL' and batch['real_calls'] == 0
    assert [slot['status'] for slot in batch['slots']] == ['STOP_TECHNICAL', 'NOT_RUN', 'NOT_RUN', 'NOT_RUN']
    assert batch['slots'][0]['reason'] == 'UNKNOWN_SEND'
    assert batch['slots'][0]['unknown_send_count'] == 1
    _, _, snapshots = c1.read_verification(root)
    assert snapshots[0]['requests'][0]['state'] == 'UNKNOWN_SEND'
    assert all(not s['started'] and not s['requests'] for s in snapshots[1:])
    assert child(root) == batch and witnesses(root)[('fixture_sending', row['decision_id'])] == 1
    with capsys.disabled():
        print(json.dumps({'interrupted_fixture': batch}, ensure_ascii=False))


def test_cancellation_retains_durable_prefix(tmp_path, capsys):
    root = tmp_path/'verification'
    c1.prepare(root)
    child(root, 'MONITORED', exit_code=73)
    original = witnesses(root)
    cancelled = c1.cancel(root, 'QUALIFICATION_CANCEL')
    assert cancelled['status'] == 'CANCELLED'
    assert [slot['status'] for slot in cancelled['slots']] == ['CANCELLED', 'NOT_RUN', 'NOT_RUN', 'NOT_RUN']
    assert cancelled['slots'][0]['new_commits'] == 0
    assert child(root) == cancelled and witnesses(root) == original
    _, _, saved = c1.read_verification(root)
    assert saved[0]['checkpoint']['phase'] == 'MONITORED'
    assert not saved[0]['requests']
    with capsys.disabled():
        print(json.dumps({'cancelled': cancelled}, ensure_ascii=False))


def test_unassessable_first_action_does_not_commit_or_dispatch_next_slot(tmp_path, capsys):
    root = tmp_path/'verification'
    schedule = c1.prepare(root)
    batch = child(root, 'UNASSESSABLE')
    assert batch['status'] == 'STOP_TECHNICAL'
    assert [slot['status'] for slot in batch['slots']] == ['STOP_TECHNICAL', 'NOT_RUN', 'NOT_RUN', 'NOT_RUN']
    assert batch['slots'][0]['reason'] == 'STABILITY_UNASSESSABLE'
    assert batch['slots'][0]['new_commits'] == 0
    assert witnesses(root) == {('monitor', schedule['executions'][0]['first_decision_id']): 1}
    with capsys.disabled():
        print(json.dumps({'unassessable_fixture': batch}, ensure_ascii=False))


def test_predicted_instability_stops_only_the_selected_slot(tmp_path, capsys):
    root = tmp_path/'verification'
    schedule = c1.prepare(root)
    child(root, 'UNSTABLE', exit_code=73)
    _, batch, saved = c1.read_verification(root)
    assert [slot['status'] for slot in batch['slots']] == ['TERMINATED', 'RUNNING', 'NOT_RUN', 'NOT_RUN']
    stopped = batch['slots'][0]
    assert stopped['reason'] == 'PREDICTED_STATIC_INSTABILITY' and stopped['new_commits'] == 0
    assert saved[0]['checkpoint']['state'] == schedule['executions'][0]['material']['retained']['state']
    assert witnesses(root) == {('monitor', schedule['executions'][0]['first_decision_id']): 1}
    with capsys.disabled():
        print(json.dumps({'predicted_instability_fixture': batch}, ensure_ascii=False))


def test_primary_endpoint_uses_b_minus_a_and_strict_tolerance():
    def slot(label, tier, ratio):
        return {'slot': label, 'category': 'COMPLETE' if tier else 'EMPTY_POOL', 'stable_complete': tier,
                'valid_strategy_result': True, 'diagnostics': {
                    'loading': {'placed_volume_ratio': ratio, 'placed_item_ratio': ratio, 'placed_mass_ratio': ratio},
                    'actual_height_mm': 1, 'envelope_utilization': 1, 'fixed_container_utilization': ratio,
                }}
    a = slot('A_R1', False, 0)
    b = slot('B_R1', False, 1e-9)
    assert _pair('R1', a, b, superset='B')['primary_outcome'] == 'EQUIVALENT'
    bigger = slot('B_R1', False, 1.0001e-9)
    outcome = _pair('R1', a, bigger, superset='B')
    assert outcome['primary_outcome'] == 'B'
    assert outcome['delta_superset_b_minus_a']['placed_volume_ratio'] == 1.0001e-9
    assert _pair('R1', slot('A_R1', False, 1.0001e-9),
                 slot('B_R1', False, 0), superset='B')['primary_outcome'] == 'A'
    assert _pair('R1', slot('A_R1', True, 1), bigger, superset='B')['primary_outcome'] == 'A'
    assert _pair('R1', slot('A_R1', False, 1), slot('B_R1', True, .5), superset='B')['primary_outcome'] == 'B'
    invalid = copy.deepcopy(b)
    invalid.update(category='TECHNICAL_INVALID', valid_strategy_result=False)
    assert _pair('R1', a, invalid, superset='B')['delta_b_minus_a'] == 'UNKNOWN'


if __name__ == '__main__':
    worker(Path(sys.argv[1]), sys.argv[2])

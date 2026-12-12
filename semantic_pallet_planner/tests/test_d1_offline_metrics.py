"""D1 metrics over synthetic evidence and the guarded local-driver reader."""
from contextlib import ExitStack
from copy import deepcopy
from pathlib import Path
import runpy

import pytest

from jev_d1_metrics import UNKNOWN, _adapt, read_metrics_v1
from semantic_pallet_planner.jev_select import packaging_pair_driver as driver
from semantic_pallet_planner.jev_select.contracts import digest, JevSelectError


ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def evidence():
    items = [{'item_id': str(i), 'dimensions_mm': {'length': i, 'width': 1, 'height': 1},
              'mass_kg': i * 2} for i in range(1, 20)]
    placed = [{**item, 'oriented_size_mm': [i, 1, 1], 'pose': {'z_base_mm': 0}}
              for i, item in enumerate(items, 1)]
    container = {'length_mm': 30, 'width_mm': 20, 'max_height_mm': 10}
    prefix = {'placed_items': placed[:1], 'container': container}
    proof = {key: 'verified-fixture-ref' for key in ('monitor_record','commit_record','ready_record','events',
                                                     'monitor_result_digest')}
    proof.update(status='SAVED_STABLE_COMMIT_EVIDENCE', state_digest=digest(prefix))
    executions, rows, saved = [], [], []
    for slot, n in zip(driver.SEQUENCE, [19, 18, 5, 4], strict=True):
        role, repeat = slot.split('_')
        executions.append({'role': role, 'repeat_slot': repeat, 'slot': slot, 'job_id': slot,
                           'task': {'task_id': 'fixture', 'items': items},
                           'material': {'inherited_prefix': deepcopy(proof), 'retained': {'state': prefix}}})
        rows.append({'slot': slot, 'status': 'TERMINATED', 'new_commits': n - 1,
                     'reason': 'ALL_ITEMS_PLACED' if n == 19 else 'STOP_NO_PHYSICAL_CANDIDATE',
                     **dict.fromkeys(('real_calls','send_quota_used','unknown_send_count','unconfirmed_send_count',
                                      'confirmed_test_double_calls','test_double_calls'), 0)})
        events = [{'event': 'PLACE', 'decision_id': f'{slot}_D{i:04d}', 'monitor': {'status': 'STABLE'},
                   'timings': {'physical_commit_s': .2, 'decision_wall_s': .5},
                   'selection': {'status': 'selected' if i == 0 else 'singleton'}} for i in range(n - 1)]
        saved.append({'started': True, 'requests': [], 'checkpoint': {'phase': 'TERMINATED',
                      'events': events, 'pending_event': None, 'cursor': 19, 'decision': len(events),
                      'state': {'placed_items': placed[:n], 'container': container}}})
    return {'executions': executions}, {'slots': rows, 'status': 'COMPLETE', 'cancellation_digest': None}, saved


def test_whole_order_denominators_and_both_pair_directions(evidence):
    result = _adapt(*evidence)
    assert result['whole_order'] == {'items': 19, 'mass_kg': 380, 'volume_mm3': 190}
    assert result['planned_slots'] == 4 and result['valid_pairs'] == 2
    a, b = result['slots'][:2]
    assert a['stable_complete'] is True and a['diagnostics']['new_commits']['items'] == 18
    assert a['diagnostics']['inherited']['items'] == 1
    assert b['diagnostics']['loading']['placed_item_ratio'] == 18/19
    assert b['diagnostics']['loading']['placed_mass_ratio'] == 342/380
    assert b['diagnostics']['loading']['placed_volume_ratio'] == 171/190
    r1, r2 = result['pairs']
    assert (r1['primary_outcome'], r2['primary_outcome']) == ('A', 'B')
    assert r1['delta_b_minus_a']['stable_complete'] == -1
    assert r2['slots'] == ['A_R2', 'B_R2']
    assert r2['delta_b_minus_a']['placed_volume_ratio'] == pytest.approx(5/190)
    assert r2['delta_superset_a_minus_b']['placed_volume_ratio'] == pytest.approx(-5/190)


@pytest.mark.parametrize('missing', ['inherited', 'new'])
def test_missing_stable_evidence_blocks_primary(evidence, missing):
    schedule, _, saved = evidence
    if missing == 'inherited':
        schedule['executions'][0]['material']['inherited_prefix'].pop('monitor_record')
    else:
        saved[0]['checkpoint']['events'][0]['monitor'] = None
    result = _adapt(*evidence)
    assert result['slots'][0]['completed'] is True
    assert result['slots'][0]['stable_complete'] == UNKNOWN
    assert result['pairs'][0]['delta_b_minus_a'] == UNKNOWN
    assert result['valid_pairs'] == 1


@pytest.mark.parametrize('status,category', [
    ('NOT_RUN','NOT_RUN'), ('CANCELLED','CANCELLED'), ('STOP_TECHNICAL','TECHNICAL_INVALID'),
    ('RUNNING','IN_PROGRESS'),
])
def test_invalid_and_unrun_slots_keep_denominator(evidence, status, category):
    _, batch, _ = evidence
    batch['slots'][1].update(status=status, reason='UNKNOWN_SEND', unknown_send_count=1)
    result = _adapt(*evidence)
    assert [row['slot'] for row in result['slots']] == list(driver.SEQUENCE)
    slot = result['slots'][1]
    assert slot['category'] == category
    assert result['pairs'][0]['primary_outcome'] == UNKNOWN
    if status != 'NOT_RUN':
        assert slot['diagnostics']['loading']['placed_items'] == 18
        assert slot['cost']['unknown_send_count'] == 1


def test_cost_uses_samples_and_keeps_missing_facts_unknown(evidence):
    _, _, saved = evidence
    saved[0]['requests'] = [{'state': 'SELECTION_SAVED', 'decision_id': 'fixture', 'send_started': True,
                             'selection': {'usage': {'input_tokens': 10, 'output_tokens': 2}}}]
    a, b = _adapt(*evidence)['slots'][:2]
    assert a['cost']['usage'] == {'input_tokens': 10, 'output_tokens': 2}
    assert a['cost']['actual_cost_usd'] == a['cost']['order_wall_s'] == UNKNOWN
    assert a['cost']['raw_event_timings_s'][0]['samples']['decision_wall_s'] == .5
    assert a['cost']['monitor_duration_samples_s'][0]['duration_s'] == UNKNOWN
    assert b['cost']['usage'] == UNKNOWN
    assert a['cost']['request_samples'][0]['latency_basis'] == 'MISSING'
    assert a['cost']['request_samples'][0]['saved_transport_latency_s'] == UNKNOWN


def test_tolerance_and_secondary_tradeoff(evidence):
    _, _, saved = evidence
    cp = saved[2]['checkpoint']
    cp['state'] = deepcopy(cp['state'])
    cp['state']['placed_items'][-1]['pose']['z_base_mm'] = 2
    r2 = _adapt(*evidence)['pairs'][1]
    assert r2['primary_outcome'] == 'B'
    assert r2['secondary_pareto'] == 'TRADE_OFF'
    # Supply equal volume up to the D1 ratio tolerance and keep opposite secondary directions.
    cp['state']['placed_items'][-1]['oriented_size_mm'][0] = 1e-10
    r2 = _adapt(*evidence)['pairs'][1]
    assert r2['primary_outcome'] == 'EQUIVALENT'
    assert r2['equivalent_within_tolerance']['placed_volume_ratio'] is True
    assert r2['equivalent_within_tolerance']['placed_mass_kg'] is False
    assert r2['secondary_pareto'] == 'TRADE_OFF'


@pytest.mark.parametrize("point", ["before_start", "b_monitored"])
def test_public_reader_validates_cancelled_root_without_writes(tmp_path, point):
    path = ROOT / 'semantic_pallet_planner/outputs/JEV_JM_DESC_PAIR_DRIVER_QA_20261202_01/recheck.py'
    fixture = runpy.run_path(str(path))
    batch_root = tmp_path / 'batch'
    with ExitStack() as stack:
        fixture['guards'](stack)
        schedule, ports, fake = fixture['prepare'](batch_root, choices=1)
        if point == 'b_monitored':
            def stop(slot, cp):
                if slot == 'B_R1' and cp['phase'] == 'MONITORED':
                    raise fixture['Interrupted']()
            fixture['interrupt'](lambda: fixture['run'](schedule, ports, fake, on_checkpoint=stop))
        fixture['run'](schedule, ports, fake, cancellation_reason='D1_OFFLINE_READER_FIXTURE')
        counts = fixture['counts'](ports, fake)
        before = {p: p.read_bytes() for p in batch_root.rglob('*') if p.is_file()}
        result = read_metrics_v1(batch_root, evidence_root=ROOT)
        expected = (['EMPTY_POOL', 'CANCELLED', 'NOT_RUN', 'NOT_RUN'] if point == 'b_monitored'
                    else ['CANCELLED', 'NOT_RUN', 'NOT_RUN', 'NOT_RUN'])
        assert [s['category'] for s in result['slots']] == expected
        if point == 'b_monitored':
            assert result['slots'][0]['diagnostics']['new_stable_commits'] == 2
            assert result['slots'][1]['diagnostics']['new_stable_commits'] == 0
            assert result['slots'][1]['diagnostics']['first_step_monitor_results'] == 1
        assert result['valid_pairs'] == 0 and result['cancellation_digest']
        assert result['slots'][0]['diagnostics']['inherited']['items'] == 1
        assert result['real_calls'] == result['real_calls_authorized'] == 0
        assert before == {p: p.read_bytes() for p in batch_root.rglob('*') if p.is_file()}
        assert fixture['counts'](ports, fake) == counts
        (batch_root/'cancellation.json').unlink()
        with pytest.raises(JevSelectError, match='pair_missing_cancellation'):
            read_metrics_v1(batch_root, evidence_root=ROOT)


@pytest.mark.parametrize('mode,failures,unknowns,latency,basis,failure', [
    ('invalid_reply', 1, 0, .25, 'SAVED_NONZERO_LATENCY', 'INVALID_RESPONSE'),
    ('provider_failure', 1, 0, .25, 'SAVED_NONZERO_LATENCY', 'PROVIDER_FAILURE'),
    ('measured_zero', 1, 0, 0, 'SAVED_ZERO_WITH_ZERO_STAGES', 'PROVIDER_FAILURE'),
    ('unmeasured_zero', 1, 0, UNKNOWN, 'ZERO_WITHOUT_MEASUREMENT_EVIDENCE', 'PROVIDER_FAILURE'),
    ('unknown_send', 0, 1, UNKNOWN, 'UNKNOWN_SEND_PLACEHOLDER', None),
    ('timed_unknown_send', 0, 1, .6, 'SAVED_NONZERO_LATENCY', None),
    ('stage_only', 1, 0, UNKNOWN, 'TOTAL_SHORTER_THAN_STAGE', 'PROVIDER_FAILURE'),
    ('stage_only_unknown', 0, 1, UNKNOWN, 'TOTAL_SHORTER_THAN_STAGE', None),
    ('positive_total_shorter_than_stage', 1, 0, UNKNOWN, 'TOTAL_SHORTER_THAN_STAGE', 'PROVIDER_FAILURE'),
    ('unstable', 0, 0, None, None, None),
])
def test_public_request_cost_evidence(tmp_path, mode, failures, unknowns, latency, basis, failure):
    path = ROOT / 'semantic_pallet_planner/outputs/JEV_JM_DESC_PAIR_DRIVER_QA_20261202_01/recheck.py'
    fixture = runpy.run_path(str(path))

    class ResponseDouble(fixture['FakeTransport']):
        def complete(self, body):
            self.calls += 1
            outcome = fixture['transport'].outcome
            if mode == 'invalid_reply':
                return outcome('OK', b'{}', http_status=200, latency_s=.25)
            if mode == 'timed_unknown_send':
                return outcome('UNKNOWN_IN_FLIGHT', latency_s=.6,
                               stage_timings={'response_read_s': .5, 'response_decode_s': .4})
            if mode == 'stage_only':
                return outcome('PROVIDER_FAILURE', stage_timings={'response_read_s': .5})
            if mode == 'stage_only_unknown':
                return outcome('UNKNOWN_IN_FLIGHT', stage_timings={'response_read_s': .5})
            if mode == 'positive_total_shorter_than_stage':
                return outcome('PROVIDER_FAILURE', latency_s=.25, stage_timings={'response_read_s': .5})
            if mode == 'provider_failure':
                return outcome('PROVIDER_FAILURE', latency_s=.25)
            if mode == 'measured_zero':
                return outcome('PROVIDER_FAILURE', latency_s=0, stage_timings={'response_read_s': 0})
            return outcome('PROVIDER_FAILURE')

    root = tmp_path / 'batch'
    with ExitStack() as stack:
        fixture['guards'](stack)
        spec = {'status': 'UNSTABLE'} if mode == 'unstable' else {}
        schedule, ports, fake = fixture['prepare'](root, choices=1, **spec)
        if mode == 'unknown_send':
            def cut(stage, row):
                if stage == 'SENDING':
                    raise fixture['Interrupted']()
            fixture['interrupt'](lambda: fixture['run'](schedule, ports, fake, ledger_hook=cut))
        elif mode != 'unstable':
            fake = ResponseDouble()
        fixture['run'](schedule, ports, fake)
        if mode == 'unknown_send':
            assert fake.calls == 0

        counts = fixture['counts'](ports, fake)
        before = {p: p.read_bytes() for p in root.rglob('*') if p.is_file()}
        result = read_metrics_v1(root, evidence_root=ROOT)
        assert result == read_metrics_v1(root, evidence_root=ROOT)
        assert before == {p: p.read_bytes() for p in root.rglob('*') if p.is_file()}
        assert fixture['counts'](ports, fake) == counts
        assert result['planned_slots'] == 4 and result['planned_pairs'] == 2
        assert result['whole_order']['items'] == 19
        assert result['real_calls'] == result['real_calls_authorized'] == 0
        cost = result['slots'][0]['cost']
        assert cost['actual_cost_usd'] == UNKNOWN
        assert cost['failed_requests'] == failures and cost['unknown_send_count'] == unknowns

        if mode == 'unstable':
            assert result['valid_pairs'] == 2
            assert all(pair['valid'] for pair in result['pairs'])
            assert cost['request_samples'] == []
        else:
            assert result['valid_pairs'] == 0 and cost['send_quota_used'] == 1
            assert [slot['category'] for slot in result['slots']] == ['TECHNICAL_INVALID'] + ['NOT_RUN'] * 3
            raw, = fixture['read'](root/'slots/A_R1/ledger/requests.json')['requests']
            sample, = cost['request_samples']
            assert sample['send_started'] is True
            assert (sample['attempt_id'], sample['transport_digest']) == (raw['attempt_id'], raw['transport_digest'])
            assert sample['raw_transport_latency_s'] == raw['transport']['latency_s']
            assert sample['stage_timings_s'] == raw['transport'].get('stage_timings', UNKNOWN)
            assert sample['saved_transport_latency_s'] == latency and sample['latency_basis'] == basis
            assert sample['failure_category'] == failure
            if mode == 'invalid_reply':
                assert sample['state'] == 'RESPONSE_SAVED' and sample['selection_status'] == 'invalid_response'

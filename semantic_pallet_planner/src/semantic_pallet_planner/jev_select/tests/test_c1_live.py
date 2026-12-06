"""Formal C1 admission and ledger tests. All HTTP and approval evidence here is synthetic."""

from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch
from urllib.error import HTTPError

import pytest

from jev_d1_metrics import read_c1_live_metrics_v1
from semantic_pallet_planner.jev_select import packaging_c1_live as live
from semantic_pallet_planner.jev_select import packaging_c1_production as verification
from semantic_pallet_planner.jev_select import packaging_pair_driver as pair
from semantic_pallet_planner.jev_select.contracts import JevSelectError, digest
from semantic_pallet_planner.jev_select.dataset_j4 import offline_dataset_guard
from semantic_pallet_planner.jev_select.ledger import write


def fixture_authorization(schedule):
    return live.record('authorization', decision='READY', pair_id=schedule['pair_id'],
                       schedule_digest=digest(schedule), identity_digest=digest(schedule['identity']),
                       service_protocol_sha256=schedule['identity']['service_protocol_sha256'],
                       independent_qa_ref='TEST_FIXTURE_ONLY', user_authorization_ref='TEST_FIXTURE_ONLY',
                       max_sends=56, permits=[live.record('permit', **live._slot_binding(ex))
                                             for ex in schedule['executions']])


def save_fixture(path, value):
    write(path, value)
    return sha256(path.read_bytes()).hexdigest()


def cli(command, root, *args, executable=sys.executable):
    return subprocess.run([executable, '-m', live.__name__, command, str(root), *map(str, args)],
                          text=True, capture_output=True, timeout=45)


def test_presend_identity_readback_and_negative_admission(tmp_path, capsys):
    root = tmp_path/'presend'
    prepared = cli('prepare', root)
    validated = cli('validate', root)
    assert prepared.returncode == validated.returncode == 0, prepared.stderr + validated.stderr
    assert json.loads(prepared.stdout) == json.loads(validated.stdout)
    schedule, batch, snapshots = live.read_live(root)
    assert [s['status'] for s in batch['slots']] == ['NOT_RUN'] * 4
    assert all(s['checkpoint']['phase'] == 'SELECTED' and s['requests'] == [] for s in snapshots)
    assert read_c1_live_metrics_v1(root)['formal_metrics'] == 'NOT_RUN'
    assert not list(root.rglob('permit.json'))

    different_python = tmp_path/'alternate-python'
    different_python.symlink_to(sys.executable)
    drift = cli('validate', root, executable=str(different_python))
    assert drift.returncode == 1 and 'c1_live_operator_identity_changed' in drift.stderr
    assert cli('validate', root).returncode == 0
    fixture = fixture_authorization(schedule)
    path = tmp_path/'fixture.json'
    path_sha = save_fixture(path, fixture)
    before = {p: p.read_bytes() for p in root.rglob('*') if p.is_file()}
    preflight = cli('preflight', root, '--authorization', path, '--authorization-sha256', path_sha)
    assert preflight.returncode == 0, preflight.stderr
    assert json.loads(preflight.stdout)['real_calls_authorized'] == 56
    with offline_dataset_guard() as audit, patch.object(verification, '_dispatch', side_effect=AssertionError('dispatch')):
        with pytest.raises(JevSelectError, match='c1_live_authorization_required'):
            live.run(root)
        with pytest.raises(JevSelectError, match='c1_live_authorization_missing'):
            live.run(root, authorization_path=tmp_path/'missing.json', authorization_sha256=path_sha)
        with pytest.raises(JevSelectError, match='c1_live_authorization_bytes_changed'):
            live.run(root, authorization_path=path, authorization_sha256='0' * 64)
        for name, changed, expected in [
            ('missing slot', dict(fixture, permits=fixture['permits'][:3]), 'invalid_jm_c1_live_authorization_v1'),
            ('swapped slot', dict(fixture, permits=list(reversed(fixture['permits']))), 'c1_live_permit_slot'),
            ('batch cap', dict(fixture, max_sends=57), 'invalid_jm_c1_live_authorization_v1'),
            ('slot cap', dict(fixture, permits=[pair.seal(dict(fixture['permits'][0], max_sends=15))]
                                               + fixture['permits'][1:]), 'invalid_jm_c1_live_permit_v1'),
            ('old batch', dict(fixture, schedule_digest='0' * 64), 'c1_live_authorization_batch'),
        ]:
            changed_sha = save_fixture(path, pair.seal(changed))
            with pytest.raises(JevSelectError, match=expected) as error:
                live.run(root, authorization_path=path, authorization_sha256=changed_sha)
            assert error.value, name
    assert audit == {'credential_reads': 0, 'network_attempts': 0}
    assert {p: p.read_bytes() for p in root.rglob('*') if p.is_file()} == before
    assert not (root/'launch.json').exists()
    for ex, saved in zip(schedule['executions'], snapshots, strict=True):
        assert ex['first_decision_id'] == saved['checkpoint']['pending_event']['decision_id']
        with pytest.raises(JevSelectError, match='c1_production_suffix_request_only'):
            saved['ledger']._decision(ex['job_id'], ex['first_decision_id'])
    with capsys.disabled():
        print(json.dumps({'presend': 'PASS', 'identity_drift': drift.stderr.strip(),
                          'missing_cross_slot_and_over_quota': 'REJECTED_BEFORE_DISPATCH',
                          'filesystem_unchanged': True, 'audit': audit}))


def worker(root, digest_expected, mode):
    """Intercept urllib at the socket boundary while running the actual JevTransport."""
    from semantic_pallet_planner.jev_select import transport

    trace = root.parent/'http_fixture.log'

    class Reply:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def read(self, limit):
            return self.raw

        def open(self, request, *, timeout):
            assert timeout == 30 and request.method == 'POST'
            assert request.full_url == 'https://api.typesafe.ai/v1/systemone'
            body = json.loads(request.data)
            assert set(body) == {'model', 'questions', 'state'}
            assert body['state']['memories'] == []
            with trace.open('a', encoding='utf-8') as handle:
                handle.write(sha256(request.data).hexdigest() + '\n')
            if mode == 'failure':
                raise HTTPError(request.full_url, 429, 'fixture', {}, None)
            q = body['questions']['next_action']
            labels = sorted(q['criteria'])
            answer = {'type': 'choice', 'choice': labels[0], 'confidence': 1.0,
                      'probabilities': {label: float(i == 0) for i, label in enumerate(labels)}}
            self.raw = json.dumps({'model': 'jev-1.14.0', 'answers': {'next_action': answer},
                                   'usage': {'input_tokens': 100, 'output_tokens': 5}}).encode()
            return self

    def ledger_hook(stage, row):
        if (mode, stage) in (('interrupt_send', 'SENDING'), ('interrupt_selection', 'SELECTION_SAVED')):
            raise SystemExit(73)

    # A synthetically issued object only exists in the test scratch directory.
    # The credential function and HTTP opener below cannot read real credentials or reach the network.
    with offline_dataset_guard() as audit, patch.object(transport, 'credential', return_value='fixture-token'), \
         patch.object(transport.urllib.request, 'build_opener', return_value=Reply()):
        try:
            result = live.run(root, authorization_path=root.parent/'fixture.json',
                              authorization_sha256=digest_expected, ledger_hook=ledger_hook,
                              resume=mode in ("resume", "resume_unknown"))
        finally:
            assert audit == {'credential_reads': 0, 'network_attempts': 0}
    print(json.dumps(result))


def child(root, digest_expected, mode, returncode=0):
    result = subprocess.run([sys.executable, str(Path(__file__).resolve()), str(root), digest_expected, mode],
                            text=True, capture_output=True, timeout=240)
    assert result.returncode == returncode, result.stdout + result.stderr
    return json.loads(result.stdout) if result.stdout else None


def setup(tmp_path):
    root = tmp_path/'batch'
    schedule = live.prepare(root)
    return root, save_fixture(tmp_path/'fixture.json', fixture_authorization(schedule))


def test_sealed_selection_resume_and_formal_metrics(tmp_path, capsys):
    root, expected = setup(tmp_path)
    child(root, expected, 'interrupt_selection', 73)
    schedule, before, snapshots = live.read_live(root)
    assert before['slots'][0]['status'] == 'RUNNING'
    attempt = snapshots[0]['requests'][0]
    assert attempt['state'] == 'SELECTION_SAVED' and attempt['decision_id'].endswith('_D0004')
    assert (root/'launch.json').is_file()
    with pytest.raises(JevSelectError, match='same_authorized_resume_required'):
        live.run(root, authorization_path=tmp_path/'fixture.json', authorization_sha256=expected)
    changed = fixture_authorization(schedule)
    changed_sha = save_fixture(tmp_path/'changed.json', pair.seal(dict(changed, user_authorization_ref='OTHER_FIXTURE')))
    with pytest.raises(JevSelectError, match='same_authorized_resume_required'):
        live.run(root, authorization_path=tmp_path/'changed.json', authorization_sha256=changed_sha, resume=True)
    initial_trace = (tmp_path/'http_fixture.log').read_text().splitlines()
    assert initial_trace == [attempt['body_digest']]

    batch = child(root, expected, 'resume')
    assert batch['status'] == 'COMPLETE' and batch['real_calls_authorized'] == 56
    _, _, snapshots = live.read_live(root)
    assert snapshots[0]['requests'][0] == attempt
    expected_attempts = [row['body_digest'] for snap in snapshots for row in snap['requests']]
    trace = (tmp_path/'http_fixture.log').read_text().splitlines()
    assert trace == expected_attempts and len(trace) == batch['real_calls'] <= 56
    for ex, snap in zip(schedule['executions'], snapshots, strict=True):
        assert len(snap['requests']) <= 14
        assert all(r['decision_id'] != ex['first_decision_id'] and r['origin'] == 'jev' for r in snap['requests'])
        assert snap['checkpoint']['events'][0]['decision_id'] == ex['first_decision_id']

    metrics = read_c1_live_metrics_v1(root)
    assert metrics['whole_order'] == {'items': 18, 'mass_kg': 106.187, 'volume_mm3': 849505750}
    assert metrics['confirmed_network_attempts'] == len(trace) == metrics['send_quota_used']
    assert metrics['actual_cost_usd'] == 'UNKNOWN'
    assert metrics['list_price_estimate_usd'] == pytest.approx(len(trace) * 0.0000042)
    assert metrics['valid_pairs'] == 2
    for slot in metrics['slots']:
        assert slot['diagnostics']['inherited']['items'] == 3
        assert slot['diagnostics']['inherited_stable_evidenced']
        assert slot['diagnostics']['first_step_monitor_results'] == 1
        for sample in slot['cost']['request_samples']:
            assert sample['network_attempted'] is True and sample['total_request_s'] > 0
            assert sample['total_request_source'] == 'perf_counter around JevTransport.complete'
            assert sample['usage'] == {'input_tokens': 100, 'output_tokens': 5}
    for comparison in metrics['pairs']:
        assert comparison['delta_superset_b_minus_a'] == comparison['delta_b_minus_a']
    with capsys.disabled():
        print(json.dumps({'http_fixture_only': True, 'formal_ledger_reuse': 'PASS',
                          'whole_order': metrics['whole_order'], 'inherited_per_slot': 3,
                          'attempts_in_fixture_ledger': len(trace),
                          'valid_pairs_in_fixture': metrics['valid_pairs'], 'delta_direction': 'B_MINUS_A',
                          'list_rate_estimate_usd_of_fixture': metrics['list_price_estimate_usd'],
                          'resume_did_not_repeat_saved_selection': True}))


def test_interrupted_sending_remains_unknown_and_stops_batch(tmp_path, capsys):
    root, expected = setup(tmp_path)
    child(root, expected, 'interrupt_send', 73)
    assert not (tmp_path/'http_fixture.log').exists()
    batch = child(root, expected, 'resume_unknown')
    assert [s['status'] for s in batch['slots']] == ['STOP_TECHNICAL', 'NOT_RUN', 'NOT_RUN', 'NOT_RUN']
    assert batch['slots'][0]['reason'] == 'UNKNOWN_SEND'
    _, _, snapshots = live.read_live(root)
    assert snapshots[0]['requests'][0]['state'] == 'UNKNOWN_SEND'
    assert child(root, expected, 'resume_unknown') == batch
    assert not (tmp_path/'http_fixture.log').exists()
    metrics = read_c1_live_metrics_v1(root)
    assert metrics['real_calls'] == metrics['list_price_estimate_usd'] == 'UNKNOWN'
    assert metrics['unknown_send_count'] == metrics['unconfirmed_send_count'] == 1
    assert metrics['send_quota_used'] == 1 and metrics['confirmed_network_attempts'] == 0
    sample = metrics['slots'][0]['cost']['request_samples'][0]
    assert sample['total_request_s'] == sample['saved_transport_latency_s'] == 'UNKNOWN'
    assert sample['latency_basis'] == 'UNKNOWN_SEND_PLACEHOLDER'
    with capsys.disabled():
        print(json.dumps({'interrupted_sending': 'UNKNOWN_SEND', 'batch': batch['status'],
                          'remaining_slots': 'NOT_RUN', 'fixture_http_invocations': 0,
                          'latency': sample['latency_basis'], 'confirmed_network_attempts': 0}))


def test_http_failure_stops_batch_and_has_no_retry(tmp_path, capsys):
    root, expected = setup(tmp_path)
    batch = child(root, expected, 'failure')
    assert batch['status'] == 'STOP_TECHNICAL' and batch['slots'][0]['reason'] == 'PROVIDER_FAILURE'
    assert [s['status'] for s in batch['slots'][1:]] == ['NOT_RUN'] * 3
    assert len((tmp_path/'http_fixture.log').read_text().splitlines()) == 1
    metrics = read_c1_live_metrics_v1(root)
    assert metrics['failed_requests'] == metrics['confirmed_network_attempts'] == 1
    assert metrics['unknown_send_count'] == 0 and metrics['list_price_estimate_usd'] == 'UNKNOWN'
    sample = metrics['slots'][0]['cost']['request_samples'][0]
    assert sample['failure_category'] == 'PROVIDER_FAILURE' and sample['total_request_s'] > 0
    assert child(root, expected, 'resume') == batch
    assert len((tmp_path/'http_fixture.log').read_text().splitlines()) == 1
    with capsys.disabled():
        print(json.dumps({'http_fixture_only': True, 'http_429': 'STOP_TECHNICAL',
                          'fixture_http_invocations': 1, 'retry': 0, 'list_price': 'UNKNOWN'}))


def test_legacy_verification_root_cannot_launch_as_live(tmp_path):
    root = tmp_path/'verification'
    verification.prepare(root)
    assert verification.read_verification(root)[1]['real_calls'] == 0
    assert cli('validate', root).returncode != 0
    assert not (root/'launch.json').exists()


def test_slot_cap_at_send_gate(tmp_path):
    root, expected = setup(tmp_path)
    schedule, _, _ = live.read_live(root)
    launch = live._authorize(tmp_path/'fixture.json', expected, schedule)
    write(root/'launch.json', launch)
    ex = schedule['executions'][0]
    ledger = live.LiveLedger(ex)
    # Exercise the gate at an exhausted count without manufacturing request journal entries.
    ledger.data['requests'] = [
        {'send_started': True, 'state': 'SELECTION_SAVED', 'selection': {'status': 'selected'}}
        for _ in range(14)
    ]
    candidate = {'job_id': ex['job_id'], 'decision_id': ex['job_id'] + '_D0017',
                 'state': 'INTENT', 'send_started': False}
    slot_token = live._ACTIVE.set(digest(ex))
    launch_token = live._LAUNCH.set(launch)
    try:
        with pytest.raises(JevSelectError, match='c1_live_permit_budget'):
            ledger.admit_send(candidate)
    finally:
        live._LAUNCH.reset(launch_token)
        live._ACTIVE.reset(slot_token)


if __name__ == '__main__':
    worker(Path(sys.argv[1]), sys.argv[2], sys.argv[3])

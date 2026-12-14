"""Local production-entry qualification. Child processes cannot use the network."""
from dataclasses import asdict
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import urllib.error

import pytest

from jev_d1_metrics import read_production_metrics_v1
from semantic_pallet_planner.jev_select import packaging_d1_production as d1
from semantic_pallet_planner.jev_select.contracts import digest, JevSelectError
from semantic_pallet_planner.jev_select.ledger import read, write


def _boundary_doubles(root, mode):
    from semantic_pallet_planner.jev_select import execution, transport
    from semantic_pallet_planner.jev_select.stability import exact_adapter
    from semantic_pallet_planner.jev_select.stability.exact_contracts import ExactResult

    def log(channel, meaning):
        with (root.parent/f'{channel}.log').open('a') as handle:
            handle.write(meaning + '\n')

    def forbidden(*args, **kwargs):
        raise AssertionError('real network forbidden in qualification')

    socket.socket.connect = forbidden
    socket.socket.connect_ex = forbidden
    transport.credential = lambda *args: 'fixture-only-credential'
    commit = execution.commit_physical

    def witnessed_commit(*args, **kwargs):
        out = commit(*args, **kwargs)
        log('commit', kwargs['monitor_event']['decision_id'])
        return out

    execution.commit_physical = witnessed_commit

    def monitor(state, box, config):
        # Exercise real monitor packaging/validation, never solve P01 A/B.
        status = 'STABLE' if len(state.placed) == 1 else 'UNSTABLE'
        log('monitor', f'{len(state.placed)}:{box.item_id}')
        return ExactResult(status=status, reason_code='QUALIFICATION_ONLY',
            state_digest=digest(asdict(state)), candidate_digest=digest(asdict(box)),
            candidate_id=box.item_id, config_digest=digest(asdict(config)),
            algorithm_identity=exact_adapter.algorithm_identity(), baseline_status='STABLE',
            first_bad_prefix=None, failed_item_id=None, height_delta_mm=None, evaluated_pose=None,
            kernel_calls=0)

    exact_adapter.assess_candidate = monitor

    class Reply:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def read(self, limit):
            return self.raw

        def open(self, request, *, timeout):
            assert request.full_url == 'https://api.typesafe.ai/v1/systemone'
            body = json.loads(request.data)
            assert body['state']['memories'] == [] and len(body['state']['placed_objects']) == 2
            log('request', body['model'])
            if mode == 'provider_failure':
                raise urllib.error.HTTPError(request.full_url, 429, 'test', {}, None)
            labels = list(body['questions']['next_action']['criteria'])
            self.raw = json.dumps({'model':body['model'], 'answers':{'next_action':{
                'type':'choice', 'choice':labels[0] if mode != 'invalid_reply' else 'invalid',
                'probabilities':{label:float(i == 0) for i, label in enumerate(labels)}, 'confidence':1.0}},
                'usage':{'input_tokens':9,'output_tokens':1}}).encode()
            return self

    transport.urllib.request.build_opener = lambda *args: Reply()


def _worker(root, command, halt, mode):
    d1.PRODUCTION_ROOT = root
    _boundary_doubles(root, mode)
    review = root.parent/'qa.json'
    if command == 'prepare':
        s = d1.prepare(documentation_checked_on='2026-12-03')
        write(review, d1.record('review', schedule_digest=digest(s),
                                permit_digests=[digest(p) for p in s['permits']],
                                status='READY', reviewer='QUALIFICATION_FIXTURE_ONLY'))
        return
    if command == 'cancel':
        print(d1.canonical(d1.cancel('isolated fixture cancellation')))
        return
    if command == 'summarize':
        print(d1.canonical(read_production_metrics_v1(root)))
        return

    def checkpoint(slot, cp):
        if slot == 'A_R1' and cp['phase'] == halt:
            os._exit(73)

    def ledger(stage, row):
        if stage == halt:
            os._exit(73)

    print(d1.canonical(d1.run(review_path=review, resume=command == 'resume',
                              on_checkpoint=checkpoint, ledger_hook=ledger)))


def _child(root, command, halt='NONE', mode='normal', expected=0):
    p = subprocess.run([sys.executable, __file__, str(root), command, halt, mode],
                       capture_output=True, text=True)
    assert p.returncode == expected, p.stdout + p.stderr
    return json.loads(p.stdout) if p.stdout else p.stderr


def _count(root, channel):
    path = root.parent/f'{channel}.log'
    return len(path.read_text().splitlines()) if path.exists() else 0


def test_target_v3_solver_on_independent_state():
    from semantic_pallet_planner.jev_select.stability.contracts import BoxInput, PlacedState
    from semantic_pallet_planner.jev_select.stability.exact_adapter import assess_candidate
    from semantic_pallet_planner.jev_select.stability.monitor import exact_freeze, kernel_interface
    cfg = exact_freeze()
    solve, load, _, _ = kernel_interface(cfg['algorithm'])
    assert solve is assess_candidate
    state = PlacedState((400, 400, 600), (BoxInput('floor', (200, 200, 100), 4, (0, 0, 0)),))
    result = solve(state, BoxInput('top', (100, 100, 100), 2, (0, 0, 100)), load())
    assert result.status == 'STABLE' and result.kernel_calls > 0
    assert result.algorithm_identity == cfg['algorithm_identity']


@pytest.mark.legacy_archive
@pytest.mark.parametrize('phase', ('NONE', 'SELECTED', 'MONITORED', 'COMMITTED', 'SENDING'))
def test_production_batch_cross_process_recovery(tmp_path, phase):
    root = tmp_path/'batch'
    _child(root, 'prepare')
    initial = read(root/'slots/A_R1/checkpoints/000000.json')
    scope = read(root/'schedule.json')
    assert len({p['ledger_root'] for p in scope['permits']}) == 4
    if phase != 'NONE':
        _child(root, 'run', phase, expected=73)
    result = _child(root, 'run' if phase == 'NONE' else 'resume')
    assert [s['slot'] for s in result['slots']] == list(d1.pair.SEQUENCE)
    assert read(root/'slots/A_R1/checkpoints/000000.json') == initial
    metrics = _child(root, 'summarize')
    if phase == 'SENDING':
        assert result['status'] == 'STOP_TECHNICAL'
        assert [s['reason'] for s in result['slots']] == ['UNKNOWN_SEND', None, None, None]
        assert result['slots'][0]['real_calls'] == 'UNKNOWN'
        assert result['slots'][0]['send_quota_used'] == result['slots'][0]['unknown_send_count'] == 1
        assert 'UNKNOWN_SEND' in (root/'slots/A_R1/ledger/requests/000003.json').read_text()
        assert _count(root, 'request') == 0
        assert metrics['pairs'][0]['delta_b_minus_a'] == 'UNKNOWN'
        assert metrics['slots'][0]['cost']['request_samples'][0]['total_request_s'] == 'UNKNOWN'
    else:
        assert result['status'] == 'COMPLETE'
        assert [s['reason'] for s in result['slots']] == ['PREDICTED_STATIC_INSTABILITY'] * 4
        assert [s['new_commits'] for s in result['slots']] == [1] * 4
        assert _count(root, 'request') == _count(root, 'commit') == 4
        assert _count(root, 'monitor') == 8
        assert metrics['whole_order']['items'] == 19 and metrics['valid_pairs'] == 2
        assert metrics['slots'][0]['cost']['usage'] == {'input_tokens': 9, 'output_tokens': 1}
    assert _child(root, 'resume') == result


@pytest.mark.legacy_archive
@pytest.mark.parametrize('mode', ('invalid_reply', 'provider_failure'))
def test_failure_cost_and_stop(tmp_path, mode):
    root = tmp_path/'batch'
    _child(root, 'prepare')
    assert _child(root, 'run', mode=mode)['status'] == 'STOP_TECHNICAL'
    cost = _child(root, 'summarize')['slots'][0]['cost']
    sample = cost['request_samples'][0]
    assert cost['send_quota_used'] == cost['confirmed_network_attempts'] == cost['failed_requests'] == 1
    assert cost['invalid_responses' if mode == 'invalid_reply' else 'provider_failures'] == 1
    assert sample['total_request_s'] >= 0 and sample['actual_cost_usd'] == 'UNKNOWN'
    assert _count(root, 'request') == 1


@pytest.mark.legacy_archive
def test_pre_dispatch_admission_and_cancellation(tmp_path, monkeypatch):
    root = tmp_path/'batch'
    _child(root, 'prepare')
    monkeypatch.setattr(d1, 'PRODUCTION_ROOT', root)
    review = root.parent/'qa.json'
    review_copy = read(review)
    write(review, d1.pair.seal({**review_copy, 'schedule_digest': '1'*64}))
    with pytest.raises(JevSelectError, match='review_batch'):
        d1.run(review_path=review)
    write(review, review_copy)
    a = root/'slots/A_R1/ledger/permit.json'
    a_copy = read(a)
    write(a, read(root/'slots/B_R1/ledger/permit.json'))
    with pytest.raises(JevSelectError, match='permit_slot'):
        d1.run(review_path=review)
    write(a, a_copy)
    ex = read(root/'schedule.json')['executions'][0]
    with pytest.raises(JevSelectError, match='real_transport_required'):
        d1._transport_binding(ex, object())
    from semantic_pallet_planner.jev_select.episode import run_episode
    with pytest.raises(JevSelectError, match='unsupported_combination'):
        run_episode(ex['task'], None, ex['config'], job_id=ex['job_id'],
                    method='jev_no_memory', training_fork=ex, constructed_runtime=object())
    assert not (root/'launch.json').exists()
    assert _count(root, 'request') == 0

    _child(root, 'run', 'MONITORED', expected=73)
    assert _child(root, 'cancel')['status'] == 'CANCELLED'
    assert _child(root, 'resume')['status'] == 'CANCELLED'
    stop = root/'stop.json'
    stop.unlink()
    with pytest.raises(JevSelectError, match='stop_witness_conflict'):
        d1.run(review_path=review, resume=True)
    assert not stop.exists()
    assert _count(root, 'request') == 0


def test_explicit_zero_sample():
    from jev_d1_metrics import _production_samples
    rows = [{'decision_id': 'measured', 'transport': None}, {'decision_id': 'missing', 'transport': None}]
    samples = [{}, {}]
    _production_samples(samples, rows, {'measured': {'duration_s': 0.0}})
    assert [s['total_request_s'] for s in samples] == [0.0, 'UNKNOWN']


@pytest.mark.legacy_archive
def test_module_cli_launch_and_resume(tmp_path):
    root = tmp_path/'batch'
    _child(root, 'prepare')
    support = tmp_path/'support'
    support.mkdir()
    (support/'sitecustomize.py').write_text(
        "import os, runpy\n"
        "from pathlib import Path\n"
        "from semantic_pallet_planner.jev_select import packaging_d1_production as d1\n"
        f"d1.PRODUCTION_ROOT = Path({str(root)!r})\n"
        f"runpy.run_path({__file__!r})['_boundary_doubles'](d1.PRODUCTION_ROOT, 'normal')\n"
        "if os.getenv('D1_QUALIFICATION_HALT'):\n"
        "    run_slot = d1._run_slot\n"
        "    def captured(ex, saved, transport, on_checkpoint, ledger_hook):\n"
        "        def checkpoint(slot, cp):\n"
        "            if cp['phase'] == 'MONITORED':\n"
        "                os._exit(73)\n"
        "        return run_slot(ex, saved, transport, checkpoint, ledger_hook)\n"
        "    d1._run_slot = captured\n"
    )
    site_path = os.pathsep.join((str(support), os.environ['PYTHONPATH']))
    environment = {**os.environ, 'PYTHONPATH': site_path}
    cmd = [sys.executable, '-m', d1.__name__]
    review = ['--review', str(tmp_path/'qa.json')]

    halted = subprocess.run(cmd + ['run', *review],
        env={**environment, 'D1_QUALIFICATION_HALT': '1'}, capture_output=True, text=True)
    assert halted.returncode == 73, halted.stdout + halted.stderr
    assert _count(root, 'monitor') == 1 and _count(root, 'request') == 0
    resumed = subprocess.run(cmd + ['resume', *review], env=environment, capture_output=True, text=True)
    assert resumed.returncode == 0, resumed.stdout + resumed.stderr
    assert json.loads(resumed.stdout)['status'] == 'COMPLETE'
    assert _count(root, 'monitor') == 8 and _count(root, 'commit') == _count(root, 'request') == 4


if __name__ == '__main__':
    _worker(Path(sys.argv[1]), *sys.argv[2:])

"""Independent cancellation QA. Writes only to disposable fixture roots."""
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
OUT = ROOT / 'semantic_pallet_planner/outputs'
DEV = OUT / 'JEV_JM_DESC_PAIR_CANCEL_FIX_20261202_01'
PRIOR = OUT / 'JEV_JM_DESC_PAIR_DRIVER_FIX_QA_20261202_01'
HEAD = '0c0581346abaf37432a74c0cbb1eaaaf9969d518'
PRIOR_HEAD = 'e7f2902b62fc8ae068f09673d6b7198cbbb4929a'
SLOTS = ['A_R1', 'B_R1', 'B_R2', 'A_R2']
ZERO = dict.fromkeys(('selection', 'inputs', 'monitor', 'commit', 'double'), 0)


def read(path):
    return json.loads(path.read_bytes())


def emit(check, **data):
    print(json.dumps(dict(check=check, **data), sort_keys=True), flush=True)


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def scene(root):
    return {str(path.relative_to(root)): sha(path.read_bytes())
            for path in root.rglob('*') if path.is_file()}


def archive(f):
    digest = f['digest']
    nav = 'docs/03_阶段产出分析/Jev/README.md'
    for package, revision in ((DEV, HEAD), (PRIOR, PRIOR_HEAD)):
        rows = read(package / 'delivery_manifest.json')['files']
        for row in rows:
            path = row['path']
            raw = subprocess.check_output(['git', 'show', f'{revision}:{path}'], cwd=ROOT) if path == nav else (ROOT / path).read_bytes()
            assert (len(raw), sha(raw)) == (row['bytes'], row['sha256']), path
        emit('archive_manifest', package=package.name, files=len(rows))
    identity = read(DEV / 'source_identity.json')
    rows = identity['source']['source_files']
    for row in rows:
        raw = (ROOT / row['path']).read_bytes()
        assert (len(raw), sha(raw)) == (row['bytes'], row['sha256']), row['path']
    assert digest(identity) == read(DEV / 'handoff.json')['source_identity_digest']
    src = ROOT / 'semantic_pallet_planner/src/semantic_pallet_planner/jev_select'
    assert sha((src/'tests/test_pair_driver.py').read_bytes()) == identity['driver_tests_sha256']
    assert sha((src/'configs/jm_pair_constructed_evidence_v1.json').read_bytes()) == identity['policy_sha256']
    emit('archive_source_identity', files=len(rows), digest=digest(identity))
    process_log = [json.loads(line) for line in (DEV / 'process.log').read_text().splitlines()]
    for point in ('before_start', 'b_monitored'):
        root = DEV / 'cases' / ('process_final_' + point)
        schedule, fact, summary = [read(root / n) for n in ('schedule.json', 'cancellation.json', 'batch_state.json')]
        cut, resumed = [read(root / n) for n in ('interruption.json', 'recovery.json')]
        recorded_cut = next(row for row in process_log if row['point'] == point and 'summary_present' in row)
        assert all(cut[key] == recorded_cut[key] for key in ('counts', 'pid', 'point', 'summary_present'))
        assert recorded_cut['statuses'] == [row['status'] for row in summary['slots']]
        assert cut['cancellation_sha256'] == sha((root/'cancellation.json').read_bytes())
        assert cut['pid'] == resumed['seed_pid'] != resumed['resume_pid']
        assert {'check': 'independent_cancel_recovery', **resumed} in process_log
        assert [r['exit'] for r in process_log if r['point'] == point and r['check'] == 'child_exit'] == [23, 0]
        assert summary == cut['expected_result'] and summary['cancellation_digest'] == digest(fact) == resumed['cancellation_digest']
        assert summary['schedule_digest'] == fact['schedule_digest'] == digest(schedule)
        prior = root / 'summary_before_recovery.json'
        assert prior.exists() == cut['summary_present'] == (point == 'b_monitored')
        if prior.exists():
            assert read(prior)['status'] == 'IN_PROGRESS'
        assert [row['slot'] for row in summary['slots']] == SLOTS and summary['planned_slots'] == 4
        for ex, saved in zip(schedule['executions'], fact['points']):
            slot = root / 'slots' / ex['slot']
            activation = read(slot / 'activation.json')
            assert activation['execution_digest'] == saved['execution_digest'] == digest(ex)
            cp, previous = activation['initial_checkpoint'], digest(activation)
            stages = sorted((slot/'stages').glob('*.json'))
            for index, path in enumerate(stages, 1):
                row = read(path)
                assert (row['sequence'], row['previous_digest'], row['execution_digest']) == (index, previous, digest(ex))
                cp, previous = row['checkpoint'], digest(row)
            assert read(slot/'checkpoint_head.json') == {'sequence': len(stages), 'digest': previous}
            assert (cp['phase'], digest(cp), previous, len(stages)) == (
                saved['phase'], saved['checkpoint_digest'], saved['journal_digest'], saved['sequence'])
        emit('archived_process', point=point, seed_pid=cut['pid'], resume_pid=resumed['resume_pid'],
             exits=[23, 0], phases=[p['phase'] for p in fact['points']], old_summary=cut['summary_present'])
        missing = DEV / 'cases' / ('missing_fact_' + point)
        observation = read(missing/'refusal_observation.json')
        assert not (missing/'cancellation.json').exists()
        assert observation['original_cancellation_sha256'] == sha((missing/'original_cancellation.json').read_bytes())
        assert observation['preserved_batch_sha256'] == sha((missing/'batch_state.json').read_bytes())
        assert read(missing/'batch_state.json')['cancellation_digest'] == digest(read(missing/'original_cancellation.json'))
        assert observation['scene_unchanged'] and observation['code'] == 'pair_missing_cancellation'
        emit('archived_missing_fact', point=point, code=observation['code'])


def stop_at_b(f, run):
    def stop(slot, cp):
        if slot == 'B_R1' and cp['phase'] == 'MONITORED':
            raise f['Interrupted']()
    f['interrupt'](lambda: run(on_checkpoint=stop))


def watch(f, stack, ports, fake):
    driver = f['driver']
    selection = stack.enter_context(patch.object(driver.PackagingRemoteSelector, 'select', autospec=True,
                                                   side_effect=driver.PackagingRemoteSelector.select))
    inputs = stack.enter_context(patch.object(ports, 'decision_inputs', wraps=ports.decision_inputs))
    return lambda: dict(zip(ZERO, [selection.call_count, inputs.call_count, *f['counts'](ports, fake)]))


def run_checked(f, stack, root, expected=None):
    schedule, ports, fake = f['resume'](root)
    counts = watch(f, stack, ports, fake)
    before = scene(root)
    for _ in range(2):
        if isinstance(expected, str):
            assert f['refusal'](lambda: f['run'](schedule, ports, fake)) == expected
        else:
            assert f['run'](schedule, ports, fake) == expected
        assert counts() == ZERO
    after = scene(root)
    if isinstance(expected, str):
        assert after == before
    else:
        assert {k for k in before.keys() | after.keys() if before.get(k) != after.get(k)} <= {'batch_state.json'}
    return counts()


def mutations(f, parent):
    driver = f['driver']
    for point in ('before_start', 'b_monitored'):
        root = parent / point
        schedule, ports, fake = f['prepare'](root, choices=1)
        def run(**options):
            return f['run'](schedule, ports, fake, **options)
        previous = None
        if point == 'b_monitored':
            stop_at_b(f, run)
            previous = (root/'batch_state.json').read_bytes()
        result = run(cancellation_reason='QA_INDEPENDENT')
        fact_path, summary_path = root/'cancellation.json', root/'batch_state.json'
        fact, summary = fact_path.read_bytes(), summary_path.read_bytes()
        cases = {
            'missing_fact': 'pair_missing_cancellation',
            'digest': 'pair_cancellation_summary_digest',
            'summary_schedule': 'pair_batch_summary_identity',
            'marker_schedule': 'pair_cancellation_identity',
            'marker_slot': 'pair_cancellation_point',
            'marker_checkpoint': 'pair_cancellation_identity',
            'summary_count': 'pair_cancellation_summary_changed',
            'missing_summary': result,
        }
        if previous is not None:
            cases['old_summary'] = result
            cases['future_progress_summary'] = 'pair_cancellation_summary_conflict'
            cases['missing_fact_with_stale_head'] = 'pair_missing_cancellation'
        if point == 'before_start':
            # A sealed IN_PROGRESS summary with four TERMINATED rows could
            # never be emitted by batch_result. Check that it remains a conflict.
            cases['impossible_old_summary'] = 'pair_cancellation_summary_conflict'
        for case, expected in cases.items():
            fact_path.write_bytes(fact)
            summary_path.write_bytes(summary)
            if case.startswith('missing_fact'):
                fact_path.unlink()
                if case == 'missing_fact_with_stale_head':
                    slot_root = root/'slots/B_R1'
                    activation = read(slot_root/'activation.json')
                    f['write'](slot_root/'checkpoint_head.json', {'sequence': 0, 'digest': f['digest'](activation)})
                    assert driver.validate_saved(schedule['executions'][1])['head_repair'] is not None
            elif case == 'missing_summary':
                summary_path.unlink()
            elif case == 'old_summary':
                summary_path.write_bytes(previous)
            else:
                path = fact_path if case.startswith('marker_') else summary_path
                value = read(path)
                if case == 'digest':
                    value['cancellation_digest'] = '0'*64
                elif case.endswith('_schedule'):
                    value['schedule_digest'] = '0'*64
                elif case == 'marker_slot':
                    value['slot'] = 'B_R2'
                elif case == 'marker_checkpoint':
                    value['points'][1]['checkpoint_digest'] = '0'*64
                elif case == 'summary_count':
                    value['slots'][0]['new_commits'] += 1
                elif case in ('impossible_old_summary', 'future_progress_summary'):
                    value.update(status='IN_PROGRESS', cancellation_digest=None)
                    if case == 'impossible_old_summary':
                        for row in value['slots']:
                            row.update(status='TERMINATED', reason='ALL_ITEMS_PLACED')
                    else:
                        value['slots'][1].update(status='TERMINATED', reason='STOP_NO_PHYSICAL_CANDIDATE',
                                                 new_commits=1)
                f['write'](path, driver.seal(value))
            if case in ('impossible_old_summary', 'future_progress_summary'):
                before = scene(root)
                schedule, ports, fake = f['resume'](root)
                input_summary = read(summary_path)
                driver.sealed(input_summary, 'batch')
                with ExitStack() as stack:
                    counts = watch(f, stack, ports, fake)
                    try:
                        actual = f['run'](schedule, ports, fake)
                    except f['JevSelectError'] as exc:
                        actual = exc.code
                    emit('inconsistent_in_progress', point=point, mode=case,
                         actual=actual if isinstance(actual, str) else actual['status'], expected=expected,
                         input_slots=[row['status'] for row in input_summary['slots']],
                         output_slots=None if isinstance(actual, str) else [row['status'] for row in actual['slots']],
                         b_checkpoint_phase=driver.validate_saved(schedule['executions'][1])['checkpoint']['phase'],
                         changed=sorted(k for k, value in scene(root).items() if before.get(k) != value),
                         extra=counts())
                continue
            with ExitStack() as stack:
                counters = run_checked(f, stack, root, expected)
            emit('mutation', point=point, mode=case, repeats=2, extra=counters,
                 status=expected if isinstance(expected, str) else expected['status'],
                 slots=[r['status'] for r in result['slots']], planned_slots=4)


def process_child(f, mode, root, point):
    assert root.parent.name.startswith('nbu-cancel-qa-')
    assert root.parent.parent == Path(tempfile.gettempdir()).resolve()
    driver = f['driver']
    if mode == 'seed':
        schedule, ports, fake = f['prepare'](root, choices=1)
        def run(**options):
            return f['run'](schedule, ports, fake, **options)
        if point == 'b_monitored':
            stop_at_b(f, run)
        saved_before = (root/'batch_state.json').read_bytes() if point == 'b_monitored' else None
        original = driver.write
        with ExitStack() as stack:
            counts = watch(f, stack, ports, fake)
            prior = counts()
            def cut(path, value):
                if path == root/'batch_state.json' and value['status'] == 'CANCELLED':
                    original(root.parent/(point+'-expected.json'), value)
                    assert (root/'cancellation.json').exists()
                    assert ((root/'batch_state.json').read_bytes() if (root/'batch_state.json').exists() else None) == saved_before
                    assert counts() == prior
                    emit('local_cut', point=point, pid=os.getpid(), old_summary=bool(saved_before),
                         extra=ZERO, digest=value['cancellation_digest'])
                    os._exit(23)
                original(path, value)
            stack.enter_context(patch.object(driver, 'write', cut))
            run(cancellation_reason='QA_PROCESS_CUT')
        raise AssertionError('did not reach split write')
    expected = read(root.parent/(point+'-expected.json'))
    marker = read(root/'cancellation.json')
    intended = ['CANCELLED','NOT_RUN','NOT_RUN','NOT_RUN'] if point == 'before_start' else ['TERMINATED','CANCELLED','NOT_RUN','NOT_RUN']
    assert [row['status'] for row in expected['slots']] == intended and expected['planned_slots'] == 4
    assert expected['cancellation_digest'] == f['digest'](marker)
    if point == 'b_monitored':
        assert marker['points'][1]['phase'] == 'MONITORED'
        assert read(root/'batch_state.json')['slots'][0] == expected['slots'][0]
    with ExitStack() as stack:
        counts = run_checked(f, stack, root, expected)
    emit('local_resume', point=point, pid=os.getpid(), extra=counts, digest=expected['cancellation_digest'],
         slots=intended, planned_slots=4, repeats=2)


def main():
    f = runpy.run_path(str(OUT/'JEV_JM_DESC_PAIR_DRIVER_QA_20261202_01/recheck.py'))
    if sys.argv[1:] == ['archive']:
        archive(f)
        return
    with ExitStack() as stack:
        f['guards'](stack)
        if sys.argv[1] == 'child':
            process_child(f, sys.argv[2], Path(sys.argv[3]), sys.argv[4])
            return
        with tempfile.TemporaryDirectory(prefix='nbu-cancel-qa-') as tmp:
            root = Path(tmp).resolve()
            if sys.argv[1:] == ['mutations']:
                mutations(f, root)
                return
            assert sys.argv[1:] == ['process']
            for point in ('before_start', 'b_monitored'):
                for mode, expected in (('seed', 23), ('resume', 0)):
                    result = subprocess.run([sys.executable, str(Path(__file__).resolve()), 'child',
                                             mode, str(root/point), point], cwd=ROOT)
                    assert result.returncode == expected
                    emit('local_child_exit', point=point, mode=mode, exit=result.returncode)


if __name__ == '__main__':
    main()

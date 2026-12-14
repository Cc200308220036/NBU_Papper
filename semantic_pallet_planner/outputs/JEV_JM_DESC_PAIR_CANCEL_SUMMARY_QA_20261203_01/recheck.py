"""Independent checks of cancellation admission and archived metric inputs."""
from contextlib import ExitStack
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[3]
OUT = ROOT / 'semantic_pallet_planner/outputs'
DEV = OUT / 'JEV_JM_DESC_PAIR_CANCEL_SUMMARY_FIX_20261203_01'
PREVIOUS = OUT / 'JEV_JM_DESC_PAIR_CANCEL_FIX_QA_20261203_02'
FIXTURES = OUT / 'JEV_JM_DESC_PAIR_DRIVER_QA_20261202_01'
SUPPORT = OUT / 'JEV_JM_DESC_PAIR_CANCEL_FIX_QA_20261203_01'
OLD = OUT / 'JEV_JM_DESC_PAIR_CANCEL_FIX_20261202_01'


def read(path):
    return json.loads(path.read_bytes())


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def emit(**row):
    print(json.dumps(row, sort_keys=True), flush=True)


def evidence():
    from semantic_pallet_planner.jev_select.contracts import digest

    old_head = '0c0581346abaf37432a74c0cbb1eaaaf9969d518'
    nav = 'docs/03_阶段产出分析/Jev/README.md'
    changed_since_old = set(subprocess.check_output(
        ['git', 'diff', '--name-only', old_head, '5cb101dd5', '--', 'semantic_pallet_planner/src'],
        cwd=ROOT, text=True).splitlines())

    def blob(revision, path):
        return subprocess.check_output(['git', 'show', f'{revision}:{path}'], cwd=ROOT)

    def check(row, raw):
        assert (row['bytes'], row['sha256']) == (len(raw), sha(raw)), row['path']

    for directory, revision in ((DEV, '5cb101dd5'), (PREVIOUS, '51190c0df'), (OLD, old_head)):
        rows = read(directory/'delivery_manifest.json')['files']
        for row in rows:
            path = row['path']
            raw = blob(revision, path) if path == nav or revision == old_head and path in changed_since_old else (ROOT/path).read_bytes()
            check(row, raw)
        emit(check='manifest', package=directory.name, entries=len(rows))
    identity = read(OLD/'source_identity.json')
    for row in identity['source']['source_files']:
        path = row['path']
        check(row, blob(old_head, path) if path in changed_since_old else (ROOT/path).read_bytes())
    assert digest(identity) == read(OLD/'handoff.json')['source_identity_digest']
    emit(check='historical_source', entries=len(identity['source']['source_files']))
    log = [json.loads(line) for line in (DEV/'repeated_process.log').read_text().splitlines() if line.startswith('{')]
    for point, rows, statuses in (
        ('before_start', log[:3], ['CANCELLED','NOT_RUN','NOT_RUN','NOT_RUN']),
        ('b_monitored', log[3:], ['TERMINATED','CANCELLED','NOT_RUN','NOT_RUN']),
    ):
        assert len(rows) == 3 and {r['point'] for r in rows} == {point}
        assert len({r['pid'] for r in rows}) == 3 and len({r['digest'] for r in rows}) == 1
        assert all(not any(r['extra'].values()) for r in rows)
        assert all(r['slots'] == statuses and r['planned_slots'] == 4 for r in rows[1:])
        emit(check='archived_repeated_process', point=point, pids=[r['pid'] for r in rows], slots=statuses)

    def resolve(ref):
        raw = (ROOT/ref['path']).read_bytes()
        check(ref, raw)
        value = json.loads(raw)
        for key in ref['pointer'].split('/')[1:]:
            value = value[int(key)] if isinstance(value,list) else value[key]
        assert digest(value) == ref['value_digest']
        return value

    receipts = OUT / 'JEV_JM_DESC_PAIR_RECEIPT_FIX_20261201_01/api'
    materials = [read(receipts/f'pair_{role}.json') for role in 'AB']
    assert materials[0]['inherited_prefix'] == materials[1]['inherited_prefix']
    assert materials[0]['task_bindings'] == materials[1]['task_bindings']
    prefix = materials[0]['inherited_prefix']
    monitored = resolve(prefix['monitor_record'])
    committed = resolve(prefix['commit_record'])
    ready = resolve(prefix['ready_record'])
    history = resolve(prefix['events'])
    task = resolve(materials[0]['task_bindings']['runtime_task'])
    assert prefix['status'] == 'SAVED_STABLE_COMMIT_EVIDENCE'
    assert monitored['monitor']['status'] == committed['monitor']['status'] == 'STABLE'
    assert monitored['monitor']['result_digest'] == committed['monitor']['result_digest'] == prefix['monitor_result_digest']
    assert monitored['decision_id'] == committed['decision_id']
    assert any(e.get('decision_id') == committed['decision_id'] and e['event'] == 'PLACE' for e in history)
    assert ready['placed_count'] == 1 and len(task['items']) == 19
    emit(check='metric_inputs', roles=['A','B'], inherited_status='STABLE',
         inherited_commits=ready['placed_count'], whole_order_items=len(task['items']))


def conflicts():
    f = runpy.run_path(str(FIXTURES/'recheck.py'))
    qa = runpy.run_path(str(SUPPORT/'recheck.py'))
    driver = f['driver']
    with tempfile.TemporaryDirectory(prefix='nbu-cancel-final-') as tmp, ExitStack() as guards:
        f['guards'](guards)
        for point in ('before_start','b_monitored'):
            root = Path(tmp).resolve()/point
            schedule, ports, fake = f['prepare'](root, choices=1)

            def run(**options):
                return f['run'](schedule, ports, fake, **options)

            summary = root/'batch_state.json'
            if point == 'b_monitored':
                qa['stop_at_b'](f, run)
                older = read(summary)
                current = driver.batch_result(schedule)
                assert current['slots'][1]['status'] == 'RUNNING'
                assert current['slots'][1]['new_commits'] == current['slots'][1]['send_quota_used'] == 0
                assert current['slots'][0]['confirmed_test_double_calls'] == 1
            else:
                current = None
                older = None
            cancelled = run(cancellation_reason='QA_VERIFY_PREFIX')
            marker = root/'cancellation.json'
            fact = marker.read_bytes()
            if current is None:
                current = deepcopy(cancelled)
                current.update(status='IN_PROGRESS', cancellation_digest=None)
                current['slots'][0].update(status='NOT_RUN', reason=None)
            expected = (['CANCELLED','NOT_RUN','NOT_RUN','NOT_RUN'] if older is None
                        else ['TERMINATED','CANCELLED','NOT_RUN','NOT_RUN'])
            assert [row['status'] for row in cancelled['slots']] == expected
            assert cancelled['planned_slots'] == 4
            if older is not None:
                assert cancelled['slots'][0] == older['slots'][0] == current['slots'][0]

            variants = {'same_point': current}
            if older is not None:
                variants['actual_older_summary'] = older
                changes = {
                    'future_termination': (1, dict(status='TERMINATED', reason='STOP_NO_PHYSICAL_CANDIDATE', new_commits=1)),
                    'future_commit': (1, dict(new_commits=1)),
                    'future_requests': (1, dict(send_quota_used=1, confirmed_test_double_calls=1, test_double_calls=1)),
                    'wrong_finished_reason': (0, dict(reason='ALL_ITEMS_PLACED')),
                    'rolled_back_finished_counts': (0, dict(send_quota_used=0, confirmed_test_double_calls=0, test_double_calls=0)),
                }
                for name,(index,updates) in changes.items():
                    value = deepcopy(current)
                    value['slots'][index].update(updates)
                    assert value != current
                    variants[name] = value
            else:
                value = deepcopy(current)
                for slot in value['slots']:
                    slot.update(status='TERMINATED', reason='ALL_ITEMS_PLACED')
                variants['all_terminated'] = value

            for name,value in variants.items():
                f['write'](summary, driver.seal(deepcopy(value)))
                legal = name in ('same_point','actual_older_summary')
                schedule, ports, fake = f['resume'](root)
                stale = not legal and point == 'b_monitored'
                if stale:
                    b_root = root/'slots/B_R1'
                    f['write'](b_root/'checkpoint_head.json', {'sequence':0, 'digest':f['digest'](read(b_root/'activation.json'))})
                    assert driver.validate_saved(schedule['executions'][1])['head_repair'] is not None
                before = qa['scene'](root)
                with ExitStack() as watch:
                    counts = qa['watch'](f,watch,ports,fake)
                    for _ in range(2):
                        if legal:
                            assert driver.batch_result(schedule) == run() == cancelled
                        else:
                            assert f['refusal'](lambda: driver.batch_result(schedule)) == 'pair_cancellation_summary_conflict'
                            assert f['refusal'](run) == 'pair_cancellation_summary_conflict'
                        assert counts() == qa['ZERO']
                    assert marker.read_bytes() == fact
                    after = qa['scene'](root)
                    changed = sorted(k for k in before.keys() | after.keys() if before.get(k) != after.get(k))
                    assert changed == (['batch_state.json'] if legal else [])
                    emit(check=name, point=point, status='CANCELLED' if legal else 'pair_cancellation_summary_conflict',
                         stale_head=stale, changed=changed, extra=counts(), repeats=2, slots=expected)


if __name__ == '__main__':
    if sys.argv[1:] == ['evidence']:
        evidence()
    else:
        assert sys.argv[1:] == ['conflicts']
        conflicts()

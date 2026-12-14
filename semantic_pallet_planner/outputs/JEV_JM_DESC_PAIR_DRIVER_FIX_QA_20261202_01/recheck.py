"""Independent archive and local-double checks for the v2 driver correction."""
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[3]
OUT = ROOT / 'semantic_pallet_planner/outputs'
PREVIOUS = OUT / 'JEV_JM_DESC_PAIR_DRIVER_QA_20261202_01'
DEV = OUT / 'JEV_JM_DESC_PAIR_DRIVER_FIX_20261202_01'
BASE = OUT / 'JEV_JM_DESC_PAIR_DRIVER_20261201_01'
HEAD = 'ede137ea70986fe8417c1eb76240ffab9afc0780'
PRIOR = '6186862c08f201e64469da86c5195301e846f6ef'
OLD = '1992bdfd9094801e7daafb5f8ad29333a2d10d05'
NAV = 'docs/03_阶段产出分析/Jev/README.md'
SRC = 'semantic_pallet_planner/src/semantic_pallet_planner/jev_select/'
SEQUENCE = ['A_R1', 'B_R1', 'B_R2', 'A_R2']


def emit(check, **data):
    print(json.dumps({'check': check, **data}, sort_keys=True), flush=True)


def read(path):
    return json.loads(path.read_bytes())


def blob(head, path):
    return subprocess.check_output(['git', 'show', f'{head}:{path}'], cwd=ROOT)


def rows_check(rows, revision, *, historical_source=False):
    for row in rows:
        path = row['path']
        use_blob = path == NAV or (historical_source and path.startswith(SRC))
        raw = blob(revision, path) if use_blob else (ROOT / path).read_bytes()
        assert (len(raw), hashlib.sha256(raw).hexdigest()) == (row['bytes'], row['sha256']), path
    return len(rows)


def archive():
    from semantic_pallet_planner.jev_select.contracts import digest
    identity = read(DEV / 'source_identity.json')
    counts = {
        'fix_manifest': rows_check(read(DEV / 'delivery_manifest.json')['files'], HEAD),
        'fix_source': rows_check(identity['source']['source_files'], HEAD),
        'prior_qa_manifest': rows_check(read(PREVIOUS / 'delivery_manifest.json')['files'], PRIOR),
        'prior_dev_manifest': rows_check(read(BASE / 'delivery_manifest.json')['files'], OLD, historical_source=True),
        'protected_files': rows_check(read(BASE / 'original_integrity.json')['files'], OLD, historical_source=True),
    }
    assert digest(identity) == read(DEV / 'delivery_check.json')['source_identity_digest']
    for name in ('packaging_jev_v13.py', 'packaging_remote.py', 'execution.py', 'stability/monitor.py',
                 'stability/exact_adapter.py', 'stability/balance_adapter.py',
                 'packaging_archive_prefix.py', 'packaging_offline_pair.py'):
        assert (ROOT / (SRC + name)).read_bytes() == blob(PRIOR, SRC + name)
    for dirname in ('process_monitored', 'process_committed', 'process_choice_monitored', 'process_choice_committed'):
        case = DEV / 'cases' / dirname
        schedule = read(case / 'schedule.json')
        assert schedule['sequence'] == SEQUENCE
        slot = case / 'slots/A_R1'
        activation = read(slot / 'activation.json')
        ex = schedule['executions'][0]
        assert activation['execution_digest'] == digest(ex)
        previous = digest(activation)
        for i, path in enumerate(sorted((slot / 'stages').glob('*.json')), 1):
            row = read(path)
            assert row['sequence'] == i and row['previous_digest'] == previous and row['execution_digest'] == digest(ex)
            previous = digest(row)
        assert read(slot / 'checkpoint_head.json') == {'sequence': i, 'digest': previous}
        result = read(case / 'batch_state.json')
        assert result['status'] == 'COMPLETE' and result['planned_slots'] == 4
        assert result['real_calls'] == result['real_calls_authorized'] == 0
        assert result['schedule_digest'] == digest(schedule)
        assert result['slots'][0]['confirmed_test_double_calls'] == int('choice' in dirname)
        emit('archived_recovery', case=dirname, stages=i, first_slot_confirmed_calls=result['slots'][0]['confirmed_test_double_calls'])
    budget = read(DEV / 'budget_summary.json')['batch_result']
    assert [slot['slot'] for slot in budget['slots']] == SEQUENCE
    assert all(slot['send_quota_used'] == slot['confirmed_test_double_calls'] == slot['test_double_calls'] == 17
               and slot['unknown_send_count'] == 0 for slot in budget['slots'])
    assert budget['real_calls'] == budget['real_calls_authorized'] == 0
    emit('archived_budget_summary', per_slot=[17] * 4, total=68, full_journals_archived=False)
    emit('archive', **counts, archived_identity=digest(identity))


def fixtures():
    # Prior independent QA functions only. run_path does not run that script's main.
    return runpy.run_path(str(PREVIOUS / 'recheck.py'))


def ledger_checks(f, root):
    driver = f['driver']
    for mode in ('delete_request', 'reset_intent', 'intact_intent', 'unknown_sending'):
        location = root / mode
        schedule, ports, fake = f['prepare'](location, choices=1)
        phase = {'intact_intent': 'INTENT', 'unknown_sending': 'SENDING'}.get(mode, 'RESPONSE_SAVED')

        def stop(stage, row):
            if stage == phase:
                raise f['Interrupted']()

        f['interrupt'](lambda: f['run'](schedule, ports, fake, ledger_hook=stop))
        request_path = Path(schedule['executions'][0]['storage_root']) / 'ledger/requests.json'
        doc = read(request_path)
        assert doc['requests'][0]['state'] == phase
        prior = f['counts'](ports, fake)
        if mode.startswith(('delete', 'reset')):
            assert prior == [1, 1, 1]
            if mode == 'delete_request':
                doc['requests'] = []
            else:
                row = doc['requests'][0]
                row.update(state='INTENT', send_started=False, history=row['history'][:1],
                           transport=None, transport_digest=None, selection=None, selection_digest=None)
            f['write'](request_path, driver.seal(doc))
            schedule, ports, fake = f['resume'](location)
            code = f['refusal'](lambda: f['run'](schedule, ports, fake))
            assert code == 'pair_request_send_evidence_mismatch'
            assert f['counts'](ports, fake) == [0, 0, 0]
            emit('request_rollback_rejected', mode=mode, code=code, before=prior, extra=[0, 0, 0])
            continue
        schedule, ports, fake = f['resume'](location)
        result = f['run'](schedule, ports, fake)
        first = result['slots'][0]
        if mode == 'unknown_sending':
            assert prior == [1, 1, 0] and f['counts'](ports, fake) == [0, 0, 0]
            assert first['reason'] == 'UNKNOWN_SEND' and first['send_quota_used'] == first['unknown_send_count'] == 1
            assert first['test_double_calls'] == 'UNKNOWN' and first['confirmed_test_double_calls'] == 0
            assert [s['status'] for s in result['slots'][1:]] == ['NOT_RUN'] * 3
            assert read(request_path)['requests'][0]['state'] == 'UNKNOWN_SEND'
            assert f['run'](schedule, ports, fake) == result and f['counts'](ports, fake) == [0, 0, 0]
        else:
            assert result['status'] == 'COMPLETE' and fake.calls == 4
            assert all(s['test_double_calls'] == 1 for s in result['slots'])
        emit('ledger_recovery', mode=mode, before=prior, extra=f['counts'](ports, fake), first_slot=first)


def cancellation(f, root):
    for mode in ('before_start', 'safe_point'):
        location = root / mode
        schedule, ports, fake = f['prepare'](location, choices=1)
        if mode == 'safe_point':
            def stop(slot, cp):
                if slot == 'B_R1' and cp['phase'] == 'MONITORED':
                    raise f['Interrupted']()

            f['interrupt'](lambda: f['run'](schedule, ports, fake, on_checkpoint=stop))
        prior = f['counts'](ports, fake)
        result = f['run'](schedule, ports, fake, cancellation_reason='INDEPENDENT_QA')
        assert f['counts'](ports, fake) == prior
        statuses = ['CANCELLED','NOT_RUN','NOT_RUN','NOT_RUN'] if mode == 'before_start' else [
            'TERMINATED','CANCELLED','NOT_RUN','NOT_RUN']
        assert result['status'] == 'CANCELLED' and result['planned_slots'] == 4
        assert [s['status'] for s in result['slots']] == statuses
        schedule, ports, fake = f['resume'](location)
        assert f['run'](schedule, ports, fake) == result and f['counts'](ports, fake) == [0, 0, 0]
        emit('intact_cancellation', mode=mode, statuses=statuses, extra=[0, 0, 0])
        # Change only the cancellation file in the disposable root. Leave the
        # persisted batch state including cancellation_digest byte-for-byte intact.
        batch_path = location / 'batch_state.json'
        saved_batch = batch_path.read_bytes()
        assert result['cancellation_digest'] == f['digest'](read(location / 'cancellation.json'))
        (location / 'cancellation.json').unlink()
        assert batch_path.read_bytes() == saved_batch
        try:
            resumed = f['run'](schedule, ports, fake)
        except f['JevSelectError'] as exc:
            emit('missing_cancellation', mode=mode, refusal=exc.code, extra=f['counts'](ports, fake))
            continue
        emit('missing_cancellation', mode=mode, saved_status=result['status'], resumed_status=resumed['status'],
             extra=f['counts'](ports, fake), after_statuses=[s['status'] for s in resumed['slots']],
             real_calls=resumed['real_calls'], real_calls_authorized=resumed['real_calls_authorized'])


def child(f, mode, location, phase):
    assert location.parent.name.startswith('nbu-pair-fix-qa-')
    assert location.parent.parent == Path(tempfile.gettempdir()).resolve()
    driver = f['driver']
    if mode == 'seed':
        schedule, ports, fake = f['prepare'](location, choices=1)
        slot = Path(schedule['executions'][0]['storage_root'])
        real_write = driver.write

        def split_write(path, value):
            if path == slot / 'checkpoint_head.json' and value['sequence'] > 0:
                cp = read(slot / 'stages' / f'{value["sequence"]:06d}.json')['checkpoint']
                if cp['decision'] == 1 and cp['phase'] == phase:
                    saved = cp['pending_event']
                    emit('process_crash', phase=phase, counts=f['counts'](ports, fake),
                         head=read(path)['sequence'], tail=value['sequence'],
                         selection=f['digest'](saved['selection']), monitor=f['digest'](saved['monitor']))
                    os._exit(23)
            real_write(path, value)

        with f['patch'].object(driver, 'write', split_write):
            f['run'](schedule, ports, fake)
        raise AssertionError('target split was not reached')
    schedule, ports, fake = f['resume'](location)
    ex = schedule['executions'][0]
    saved = driver.validate_saved(ex)
    assert saved['head_repair'] is not None and saved['checkpoint']['phase'] == phase
    result = f['run'](schedule, ports, fake)
    final = driver.validate_saved(ex)
    assert result['status'] == 'COMPLETE' and final['head_repair'] is None
    event = next(e for e in final['checkpoint']['events'] if e.get('decision_id') == ex['job_id'] + '_D0001')
    assert event['selection'] == saved['checkpoint']['pending_event']['selection']
    assert event['monitor'] == saved['checkpoint']['pending_event']['monitor']
    wanted = [6, 7 if phase == 'MONITORED' else 6, 3]
    assert f['counts'](ports, fake) == wanted and result['slots'][0]['confirmed_test_double_calls'] == 1
    emit('process_recovery', phase=phase, extra=wanted, selection=f['digest'](event['selection']),
         monitor=f['digest'](event['monitor']), result=result['status'])


def main():
    if sys.argv[1:] == ['archive']:
        archive()
        return
    f = fixtures()
    with ExitStack() as stack:
        f['guards'](stack)
        if len(sys.argv) == 5 and sys.argv[1] == 'child':
            child(f, sys.argv[2], Path(sys.argv[3]), sys.argv[4])
            return
        with tempfile.TemporaryDirectory(prefix='nbu-pair-fix-qa-') as tmp:
            root = Path(tmp).resolve()
            if sys.argv[1:] == ['process']:
                for phase in ('MONITORED', 'COMMITTED'):
                    for mode, code in (('seed', 23), ('resume', 0)):
                        args = [sys.executable, str(Path(__file__).resolve()), 'child', mode, str(root / phase), phase]
                        completed = subprocess.run(args, cwd=ROOT, check=False)
                        assert completed.returncode == code
                        emit('process_exit', phase=phase, mode=mode, code=code)
            elif sys.argv[1:] == ['cancellation']:
                cancellation(f, root)
            elif sys.argv[1:] == ['ledger']:
                ledger_checks(f, root)
            else:
                raise SystemExit('usage: recheck.py archive|process|ledger|cancellation')


if __name__ == '__main__':
    main()

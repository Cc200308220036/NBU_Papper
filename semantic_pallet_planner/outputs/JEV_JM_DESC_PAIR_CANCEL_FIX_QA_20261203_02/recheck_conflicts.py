"""Recheck summary-only contradictions through the public local-double route."""
from copy import deepcopy

from contextlib import ExitStack
from pathlib import Path
import runpy
import tempfile

OUT = Path(__file__).resolve().parent.parent
PRIOR = OUT / 'JEV_JM_DESC_PAIR_CANCEL_FIX_QA_20261203_01'
FIXTURES = OUT / 'JEV_JM_DESC_PAIR_DRIVER_QA_20261202_01'


def main():
    qa = runpy.run_path(str(PRIOR / 'recheck.py'))
    fixture = runpy.run_path(str(FIXTURES / 'recheck.py'))
    driver = fixture['driver']
    with tempfile.TemporaryDirectory(prefix='nbu-cancel-summary-') as tmp, ExitStack() as guards:
        fixture['guards'](guards)
        root = Path(tmp).resolve() / 'batch'
        schedule, ports, fake = fixture['prepare'](root, choices=1)

        def run(**options):
            return fixture['run'](schedule, ports, fake, **options)

        qa['stop_at_b'](fixture, run)
        # Read the current uncancelled view at MONITORED. The old on-disk
        # summary from the previous slot is a separate positive control.
        current = driver.batch_result(schedule)
        summary_path = root / 'batch_state.json'
        old_summary = summary_path.read_bytes()
        cancelled = run(cancellation_reason='QA_SUMMARY_ONLY_CONFLICT')
        marker_path = root / 'cancellation.json'
        marker_bytes = marker_path.read_bytes()
        assert qa['read'](marker_path)['points'][1]['phase'] == 'MONITORED'
        assert current['slots'][1]['status'] == 'RUNNING'
        assert current['slots'][1]['new_commits'] == 0
        assert current['slots'][1]['send_quota_used'] == 0

        for case in ('legal_old', 'same_point_uncancelled', 'wrong_slot', 'new_commit_ahead', 'call_counts_ahead'):
            value = deepcopy(current)
            if case == 'legal_old':
                summary_path.write_bytes(old_summary)
                value = fixture['read'](summary_path)
            elif case == 'wrong_slot':
                value['slots'][1]['slot'] = 'B_R2'
            elif case == 'new_commit_ahead':
                value['slots'][1]['new_commits'] = 1
            elif case == 'call_counts_ahead':
                value['slots'][1].update(send_quota_used=1, confirmed_test_double_calls=1, test_double_calls=1)
            fixture['write'](summary_path, driver.seal(value))
            before = qa['scene'](root)
            schedule, ports, fake = fixture['resume'](root)
            with ExitStack() as watch:
                counts = qa['watch'](fixture, watch, ports, fake)
                try:
                    result = run()
                except fixture['JevSelectError'] as error:
                    actual = error.code
                else:
                    assert result == cancelled
                    actual = result['status']
                assert counts() == qa['ZERO']
            assert marker_path.read_bytes() == marker_bytes
            after = qa['scene'](root)
            changed = sorted(path for path in before.keys() | after.keys() if before.get(path) != after.get(path))
            if case == 'wrong_slot':
                assert actual == 'pair_batch_summary_identity' and changed == []
            else:
                assert actual == 'CANCELLED' and changed == ['batch_state.json']
            qa['emit']('summary_only', case=case, actual=actual, changed=changed,
                       saved_b_phase='MONITORED', claimed_b=value['slots'][1],
                       changed_from_current=sorted(key for key, v in value['slots'][1].items()
                                                   if current['slots'][1][key] != v),
                       batch_sha256_before=before['batch_state.json'],
                       batch_sha256_after=after['batch_state.json'], extra=counts())


if __name__ == '__main__':
    main()

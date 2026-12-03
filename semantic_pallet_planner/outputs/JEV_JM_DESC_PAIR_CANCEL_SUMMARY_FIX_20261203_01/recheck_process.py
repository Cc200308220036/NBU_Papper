"""Repeat recovery in distinct processes using the archived guarded doubles."""
import subprocess
import sys
import tempfile
from pathlib import Path


QA = Path(__file__).resolve().parents[1] / 'JEV_JM_DESC_PAIR_CANCEL_FIX_QA_20261203_01' / 'recheck.py'


def snapshot(root):
    return {path.relative_to(root): path.read_bytes() for path in root.rglob('*') if path.is_file()}


def child(mode, root, point, expected_exit):
    proc = subprocess.run([sys.executable, str(QA), 'child', mode, str(root), point],
                          check=False)
    assert proc.returncode == expected_exit, (point, mode, proc.returncode)


def main():
    with tempfile.TemporaryDirectory(prefix='nbu-cancel-qa-') as tmp:
        for point in ('before_start', 'b_monitored'):
            root = Path(tmp).resolve() / point
            child('seed', root, point, 23)
            before = snapshot(root)
            child('resume', root, point, 0)
            recovered = snapshot(root)
            changed = {path for path in before.keys() | recovered.keys()
                       if before.get(path) != recovered.get(path)}
            assert changed == {Path('batch_state.json')}
            child('resume', root, point, 0)
            assert snapshot(root) == recovered
            print(f'{point}: exits 23/0/0, only summary written on first recovery, '
                  'repeat preserves all bytes', flush=True)


if __name__ == '__main__':
    main()

"""Hash archived evidence and check the timing decision boundary in memory."""
import hashlib
import json
from pathlib import Path
import subprocess

from jev_d1_metrics import _latency_basis

out = Path('semantic_pallet_planner/outputs')
packages = (
    ('JEV_JM_D1_OFFLINE_METRICS_LATENCY_FIX_20261203_01', 'cdc916d7a'),
    ('JEV_JM_D1_OFFLINE_METRICS_COST_FIX_QA_20261203_01', '709509dfe'),
    ('JEV_JM_D1_OFFLINE_METRICS_COST_FIX_20261203_01', 'e23738b91'),
)
nav = 'docs/03_阶段产出分析/Jev/README.md'
source = {'semantic_pallet_planner/src/jev_d1_metrics/__init__.py',
          'semantic_pallet_planner/tests/test_d1_offline_metrics.py'}
for package, rev in packages:
    rows = json.loads((out/package/'delivery_manifest.json').read_text())['files']
    for row in rows:
        p = row['path']
        raw = (subprocess.check_output(['git','show',f'{rev}:{p}'])
               if p == nav or (rev == 'e23738b91' and p in source)
               else Path(p).read_bytes())
        assert (len(raw), hashlib.sha256(raw).hexdigest()) == (row['bytes'],row['sha256']), p
    print(json.dumps(dict(check='manifest', package=package, entries=len(rows))))

for name, row, expected in (
    ('positive_total_shorter_than_stage', dict(latency_s=.25,stage_timings={'response_read_s':.5}), 'TOTAL_SHORTER_THAN_STAGE'),
    ('overlapping_stages', dict(latency_s=.6,stage_timings={'response_read_s':.5,'response_decode_s':.4}), 'SAVED_NONZERO_LATENCY'),
    ('missing_total', dict(stage_timings={'response_read_s':.5}), 'MISSING'),
    ('recovered_placeholder', dict(latency_s=0,network_attempted=None,status='UNKNOWN_IN_FLIGHT',error='UNKNOWN_SEND'), 'UNKNOWN_SEND_PLACEHOLDER'),
):
    assert _latency_basis(row) == expected
    print(json.dumps(dict(check=name, basis=expected)))

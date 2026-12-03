"""Read-only evidence verification and guarded counterexamples for D1 cost."""
from contextlib import ExitStack
from hashlib import sha256
import json
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile

from jev_d1_metrics import UNKNOWN, read_metrics_v1

ROOT = Path(__file__).resolve().parents[3]
OUT = ROOT/'semantic_pallet_planner/outputs'
NEW = OUT/'JEV_JM_D1_OFFLINE_METRICS_COST_FIX_20261203_01'
PREVIOUS = OUT/'JEV_JM_D1_OFFLINE_METRICS_QA_20261203_01'
FIXTURES = OUT/'JEV_JM_DESC_PAIR_DRIVER_QA_20261202_01'


def read(path):
    return json.loads(path.read_bytes())


def emit(check, **data):
    print(json.dumps(dict(check=check, **data), sort_keys=True), flush=True)


def archive():
    nav = 'docs/03_阶段产出分析/Jev/README.md'
    src = 'semantic_pallet_planner/src/jev_d1_metrics/__init__.py'
    tests = 'semantic_pallet_planner/tests/test_d1_offline_metrics.py'
    for folder, head in ((NEW, 'e23738b91'), (PREVIOUS, '8346bbf69'),
                         (OUT/'JEV_JM_D1_OFFLINE_METRICS_20261203_01', '2381b98f8')):
        rows = read(folder/'delivery_manifest.json')['files']
        for row in rows:
            path = row['path']
            raw = (subprocess.check_output(['git','show',f'{head}:{path}'],cwd=ROOT)
                   if path == nav or (head == '2381b98f8' and path in (src,tests))
                   else (ROOT/path).read_bytes())
            assert (len(raw), sha256(raw).hexdigest()) == (row['bytes'], row['sha256']), path
        emit('manifest', folder=folder.name, entries=len(rows))
    for mode, count, latency in (('invalid_reply',1,.25),('provider_failure',1,.25),('unknown_send',0,UNKNOWN)):
        row = read(NEW/(mode+'.log'))
        assert row['reported_failed_requests'] == row['expected_failed_requests'] == count
        assert row['latency'] == latency and not row['scene_changed']
        emit('archived_cost', mode=mode, count=count, latency=latency)


def scene(root):
    return {str(p.relative_to(root)):sha256(p.read_bytes()).hexdigest()
            for p in root.rglob('*') if p.is_file()}


CASES = {
    'measured_zero': ('PROVIDER_FAILURE', {'latency_s':0.0,'stage_timings':{'response_read_s':0.0}}, 0.0),
    'unmeasured_zero': ('PROVIDER_FAILURE', {}, UNKNOWN),
    'stage_only': ('PROVIDER_FAILURE', {'stage_timings':{'response_read_s':0.5}}, UNKNOWN),
    'consistent_timed_unknown': ('UNKNOWN_IN_FLIGHT', {'latency_s':.6,'stage_timings':{'response_read_s':.5}}, .6),
    'stage_only_unknown': ('UNKNOWN_IN_FLIGHT', {'stage_timings':{'response_read_s':0.5}}, UNKNOWN),
}


def timing(mode):
    fixture = runpy.run_path(str(FIXTURES/'recheck.py'))
    status, kwargs, expected = CASES[mode]

    class ResponseDouble(fixture['FakeTransport']):
        def complete(self, body):
            self.calls += 1
            # Stage-only examples deliberately omit the total latency argument.
            # The standard outcome helper sets its default to zero.
            return fixture['transport'].outcome(status, **kwargs)

    with tempfile.TemporaryDirectory(prefix='nbu-d1-cost-qa-') as tmp, ExitStack() as stack:
        fixture['guards'](stack)
        root = Path(tmp)/'batch'
        schedule, ports, _ = fixture['prepare'](root,choices=1)
        fake = ResponseDouble()
        fixture['run'](schedule,ports,fake)
        before = scene(root)
        counts = fixture['counts'](ports,fake)
        res = read_metrics_v1(root,evidence_root=ROOT)
        assert res == read_metrics_v1(root,evidence_root=ROOT)
        assert scene(root) == before and fixture['counts'](ports,fake) == counts
        row, = read(root/'slots/A_R1/ledger/requests.json')['requests']
        cost = res['slots'][0]['cost']
        sample, = cost['request_samples']
        assert sample['transport_digest'] == row['transport_digest']
        assert sample['attempt_id'] == row['attempt_id']
        assert sample['raw_transport_latency_s'] == row['transport']['latency_s']
        assert res['planned_slots'] == 4 and res['planned_pairs'] == 2 and res['valid_pairs'] == 0
        assert res['real_calls_authorized'] == res['real_calls'] == 0
        unknown_send = status == 'UNKNOWN_IN_FLIGHT'
        assert cost['failed_requests'] == int(not unknown_send)
        assert cost['unknown_send_count'] == int(unknown_send)
        assert cost['actual_cost_usd'] == UNKNOWN
        actual = sample['saved_transport_latency_s']
        if mode not in ('stage_only','stage_only_unknown'):
            assert actual == expected
        else:
            assert 'latency_s' not in kwargs and row['transport']['latency_s'] == 0.0
            assert row['transport']['stage_timings']['response_read_s'] == .5
        emit(mode, explicit_total='latency_s' in kwargs, reported_total=actual, expected_total=expected,
             raw_total=sample['raw_transport_latency_s'], stage=sample['stage_timings_s'],
             basis=sample['latency_basis'], ledger_state=row['state'], failure=sample['failure_category'],
             failed_requests=cost['failed_requests'], unknown_count=cost['unknown_send_count'],
             scene_changed=False)


if __name__=='__main__':
    mode = sys.argv[1]
    if mode=='archive':
        archive()
    else:
        timing(mode)

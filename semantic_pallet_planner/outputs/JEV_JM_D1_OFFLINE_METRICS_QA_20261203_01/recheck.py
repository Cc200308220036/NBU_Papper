"""D1 independent offline checks. Driver fixtures write only under temporary roots."""
from contextlib import ExitStack
from copy import deepcopy
from hashlib import sha256
import json
from math import isclose
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile

from jev_d1_metrics import UNKNOWN, _adapt, read_metrics_v1
from semantic_pallet_planner.jev_select import packaging_pair_driver as driver
from semantic_pallet_planner.jev_select.contracts import JevSelectError, digest

ROOT = Path(__file__).resolve().parents[3]
OUT = ROOT/'semantic_pallet_planner/outputs'


def emit(check, **data):
    print(json.dumps(dict(check=check, **data), sort_keys=True), flush=True)


def read(path):
    return json.loads(path.read_bytes())


def archive():
    nav = 'docs/03_阶段产出分析/Jev/README.md'
    for folder, head in (
        ('JEV_JM_D1_OFFLINE_METRICS_20261203_01', '2381b98f8'),
        ('JEV_JM_DESC_PAIR_CANCEL_SUMMARY_QA_20261203_01', '368fec3c4'),
        ('JEV_JM_DESC_PAIR_CANCEL_SUMMARY_FIX_20261203_01', '5cb101dd5'),
    ):
        rows = read(OUT/folder/'delivery_manifest.json')['files']
        for row in rows:
            path = row['path']
            raw = (subprocess.check_output(['git','show',f'{head}:{path}'],cwd=ROOT)
                   if path == nav else (ROOT/path).read_bytes())
            assert (len(raw), sha256(raw).hexdigest()) == (row['bytes'], row['sha256']), path
        emit('manifest', folder=folder, entries=len(rows))


def projection():
    items = [{'item_id':str(i), 'mass_kg':i, 'dimensions_mm':dict(x=2*i,y=3,z=4)}
             for i in range(1,20)]
    final = [{**row,'oriented_size_mm':[2*i,3,4],'pose':{'z_base_mm':0}}
             for i,row in enumerate(items,1)]
    box = dict(length_mm=300,width_mm=300,max_height_mm=300)
    prefix = dict(placed_items=final[:1],container=box)
    # This is a projection fixture. The guarded public tests check actual references.
    proof = dict(state_digest=digest(prefix), status='SAVED_STABLE_COMMIT_EVIDENCE',
                 **dict.fromkeys(('monitor_record','commit_record','ready_record','events','monitor_result_digest'), True))
    executions, summaries, snapshots = [], [], []
    for slot, count in zip(driver.SEQUENCE, (19,18,5,4),strict=True):
        role, repeat = slot.split('_')
        executions.append(dict(job_id=slot,slot=slot,role=role,repeat_slot=repeat,
                               task=dict(task_id='QA_SYNTHETIC',items=items),
                               material=dict(retained=dict(state=prefix),inherited_prefix=deepcopy(proof))))
        summaries.append(dict(slot=slot,status='TERMINATED',new_commits=count-1,
                              reason='ALL_ITEMS_PLACED' if count==19 else 'STOP_NO_PHYSICAL_CANDIDATE',
                              **dict.fromkeys(('real_calls','send_quota_used','test_double_calls',
                                               'confirmed_test_double_calls','unknown_send_count','unconfirmed_send_count'),0)))
        events = [dict(event='PLACE',decision_id=f'{slot}_D{i:04d}',monitor=dict(status='STABLE'),
                       selection=dict(status='singleton'),timings=dict(monitor_s=.2,decision_wall_s=.5))
                  for i in range(count-1)]
        cp = dict(state=dict(placed_items=final[:count],container=box),events=events,pending_event=None,
                  phase='TERMINATED',cursor=19,decision=count-1)
        snapshots.append(dict(checkpoint=cp, started=True, requests=[]))
    schedule = dict(executions=executions)
    batch = dict(slots=summaries, status='COMPLETE', cancellation_digest=None)

    def run():
        return _adapt(schedule,batch,snapshots)

    result = run()
    assert result['whole_order'] == dict(items=19, volume_mm3=4560, mass_kg=190)
    assert result['planned_slots'] == 4 and result['planned_pairs'] == result['valid_pairs'] == 2
    a,b = result['slots'][:2]
    assert a['stable_complete'] is True and b['stable_complete'] is False
    assert a['diagnostics']['inherited']['items'] == 1 and a['diagnostics']['new_commits']['items'] == 18
    assert b['diagnostics']['loading']['placed_item_ratio'] == 18/19
    assert b['diagnostics']['loading']['placed_mass_ratio'] == 171/190
    assert b['diagnostics']['loading']['placed_volume_ratio'] == 4104/4560
    assert a['cost']['actual_cost_usd'] == a['cost']['order_wall_s'] == UNKNOWN
    assert [pair['primary_outcome'] for pair in result['pairs']] == ['A','B']
    assert isclose(result['pairs'][1]['delta_b_minus_a']['placed_volume_ratio'],5/190)
    assert isclose(result['pairs'][1]['delta_superset_a_minus_b']['placed_volume_ratio'],-5/190)
    emit('two_pairs', order=result['whole_order'], results=[p['primary_outcome'] for p in result['pairs']],
         b_minus_a=result['range_delta_b_minus_a'])
    for path in ('inherited','new'):
        if path == 'inherited':
            change = executions[0]['material']['inherited_prefix']
            key = 'monitor_record'
        else:
            change = snapshots[0]['checkpoint']['events'][0]
            key = 'monitor'
        value = change.pop(key)
        result = run()
        assert result['slots'][0]['stable_complete'] == result['pairs'][0]['primary_outcome'] == UNKNOWN
        assert result['valid_pairs'] == 1
        change[key] = value
        emit('missing_stable', part=path, primary=UNKNOWN)
    cp = snapshots[1]['checkpoint']
    cp['pending_event'] = cp['events'].pop()
    cp['phase'] = 'COMMITTED'
    summaries[1].update(status='CANCELLED',reason='CANCELLED')
    result = run()
    assert result['slots'][1]['diagnostics']['new_stable_commits'] == 17
    assert result['slots'][1]['diagnostics']['new_commits']['items'] == 17
    assert result['pairs'][0]['primary_outcome'] == UNKNOWN and result['planned_slots'] == 4
    emit('committed_pending_once', new_commits=17, primary=UNKNOWN)


def scene(root):
    return {str(p.relative_to(root)):sha256(p.read_bytes()).hexdigest()
            for p in root.rglob('*') if p.is_file()}


def public(mode):
    f = runpy.run_path(str(OUT/'JEV_JM_DESC_PAIR_DRIVER_QA_20261202_01/recheck.py'))

    class ResponseDouble(f['FakeTransport']):
        def complete(self, body):
            self.calls += 1
            if mode == 'invalid_reply':
                return f['transport'].outcome('OK', b'{}', http_status=200, latency_s=.25)
            return f['transport'].outcome('PROVIDER_FAILURE', error='QA_LOCAL_FAILURE', latency_s=.25)

    with tempfile.TemporaryDirectory(prefix='nbu-d1-metrics-probe-') as name, ExitStack() as stack:
        f['guards'](stack)
        root = Path(name)/'batch'
        schedule, ports, fake = f['prepare'](root, choices=1, **({'status':'UNSTABLE'} if mode=='unstable' else {}))
        if mode in ('before_start','b_monitored','b_committed'):
            if mode!='before_start':
                phase = 'COMMITTED' if mode == 'b_committed' else 'MONITORED'
                def cut(slot, checkpoint):
                    if (slot, checkpoint['phase']) == ('B_R1',phase):
                        raise f['Interrupted']()
                f['interrupt'](lambda: f['run'](schedule,ports,fake,on_checkpoint=cut))
            f['run'](schedule,ports,fake,cancellation_reason='QA_D1_CANCELLED')
        elif mode=='unknown_send':
            def stop(stage, row):
                if stage == 'SENDING':
                    raise f['Interrupted']()
            f['interrupt'](lambda: f['run'](schedule,ports,fake,ledger_hook=stop))
            assert fake.calls == 0
            f['run'](schedule,ports,fake)
            assert fake.calls == 0
        else:
            if mode in ('invalid_reply','provider_failure'):
                fake = ResponseDouble()
            f['run'](schedule,ports,fake)
        counts = f['counts'](ports,fake)
        before = scene(root)
        result = read_metrics_v1(root,evidence_root=ROOT)
        assert result == read_metrics_v1(root,evidence_root=ROOT)
        assert scene(root) == before and f['counts'](ports,fake) == counts
        assert result['planned_slots'] == 4 and result['real_calls'] == result['real_calls_authorized'] == 0
        a = result['slots'][0]
        assert result['whole_order']['items'] == 19 and a['cost']['actual_cost_usd'] == UNKNOWN
        if mode in ('before_start','b_monitored','b_committed'):
            categories = (['CANCELLED','NOT_RUN','NOT_RUN','NOT_RUN'] if mode=='before_start'
                          else ['EMPTY_POOL','CANCELLED','NOT_RUN','NOT_RUN'])
            assert [s['category'] for s in result['slots']] == categories and result['valid_pairs'] == 0
            assert a['diagnostics']['inherited']['items'] == 1
            if mode!='before_start':
                assert a['diagnostics']['new_stable_commits'] == 2
                b = result['slots'][1]['diagnostics']
                expected = int(mode=='b_committed')
                assert b['new_stable_commits'] == b['new_commits']['items'] == expected
                assert b['loading']['placed_items'] == 1 + expected
            marker = root/'cancellation.json'
            marker.unlink()
            missing_scene = scene(root)
            assert f['refusal'](lambda: read_metrics_v1(root,evidence_root=ROOT)) == 'pair_missing_cancellation'
            assert scene(root) == missing_scene and f['counts'](ports,fake)==counts
            emit(mode,categories=categories,missing_marker='REFUSED',valid_pairs=0,scene_changed=False,
                 b_new_commits=result['slots'][1]['new_commits'])
        elif mode=='unstable':
            assert a['category']=='PREDICTED_STATIC_INSTABILITY' and a['stable_complete'] is False
            assert a['diagnostics']['first_predicted_instability_progress']['committed_item_ratio'] == 1/19
            assert result['valid_pairs']==2
            assert all(pair['valid'] for pair in result['pairs'])
            emit(mode,progress=a['diagnostics']['first_predicted_instability_progress'],valid_pairs=2,scene_changed=False)
        else:
            raw = read(root/'slots/A_R1/ledger/requests.json')['requests']
            assert len(raw)==1 and a['category']=='TECHNICAL_INVALID' and result['valid_pairs']==0
            row=raw[0]
            sample=a['cost']['request_samples'][0]
            if mode=='invalid_reply':
                assert row['state']=='RESPONSE_SAVED' and row['selection']['status']=='invalid_response'
            elif mode=='provider_failure':
                assert row['state']=='FAILED' and a['cost']['failed_requests']==1
            else:
                assert row['state']=='UNKNOWN_SEND' and a['cost']['unknown_send_count']==1
                assert a['cost']['test_double_calls']==UNKNOWN and a['cost']['confirmed_test_double_calls']==0
            expected_failures = int(mode!='unknown_send')
            emit(mode, ledger_state=row['state'], selection_status=(row['selection'] or {}).get('status'),
                 stop_reason=a['reason'], reported_failed_requests=a['cost']['failed_requests'],
                 expected_failed_requests=expected_failures, send_quota_used=a['cost']['send_quota_used'],
                 latency=sample['saved_transport_latency_s'], network_attempted=sample['network_attempted'],
                 actual_cost_usd=a['cost']['actual_cost_usd'], valid_pairs=0, scene_changed=False)


if __name__=='__main__':
    mode = sys.argv[1]
    if mode=='archive':
        archive()
    elif mode=='projection':
        projection()
    else:
        assert mode in ('before_start','b_monitored','b_committed','unstable','invalid_reply','provider_failure','unknown_send')
        public(mode)

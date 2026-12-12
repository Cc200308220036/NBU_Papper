import hashlib
import json
import math
from pathlib import Path
import re
import subprocess

out = Path('semantic_pallet_planner/outputs')
batch = out/'JEV_JM_D1_P01_PRODUCTION_20261203_01'
prior = out/'JEV_JM_D1_P01_PRODUCTION_RESULT_QA_20261203_01'
analysis = out/'JEV_JM_D1_P01_OFFLINE_ANALYSIS_20261203_01'
index = Path('docs/03_阶段产出分析/Jev/README.md')

def read(path):
    return json.loads(path.read_bytes())

def verify(rows, commit=None):
    assert len({r['path'] for r in rows}) == len(rows)
    for row in rows:
        path = Path(row['path'])
        if path == index:
            assert commit
            raw = subprocess.check_output(['git','show',f'{commit}:{path}'])
        else:
            raw = path.read_bytes()
        assert (len(raw), hashlib.sha256(raw).hexdigest()) == (row['bytes'], row['sha256']), path
    return len(rows)

def close(actual, expected):
    assert math.isclose(actual, expected, rel_tol=1e-12, abs_tol=1e-12), (actual, expected)

def volume(item):
    return math.prod(item['dimensions_mm'].values())

for folder, commit, count in ((analysis,'6b3c5696a0e85c67feaf911c5aafc60a64350497',4),
                              (prior,'4025e031257ed4e016fe961b69f8fc58f6d40ae1',9),
                              (batch,'75feff08f584b78eca5ee8c0973199e1decb6342',258)):
    assert verify(read(folder/'delivery_manifest.json')['files'], commit) == count
    print(folder.name, 'manifest', count)
handoff = read(analysis/'handoff.json')
assert verify(handoff['input_receipts']) == 8
report = Path(handoff['report'])
links = re.findall(r'\]\(([^)]+)\)', report.read_text())
assert all((report.parent/link.split('#',1)[0]).is_file() for link in links)
print('input receipts',8,'report links',len(links))
assert handoff['this_analysis'] == dict(real_calls_authorized=0, real_calls=0,
    runs_or_resumes=0, solver_calls=0, credential_reads=0)
assert handoff['stop'] is True and handoff['return_to'] == 'INDEPENDENT_QA'
schedule, metrics, hist = read(batch/'schedule.json'), read(batch/'metrics.json'), handoff['historical_run']
assert hist['schedule_digest'] == metrics['schedule_digest']
assert schedule['sequence'] == hist['slot_order'] == ['A_R1','B_R1','B_R2','A_R2']
assert metrics['valid_pairs'] == hist['valid_pairs'] == 2 and metrics['planned_slots'] == hist['planned_slots'] == 4
task = schedule['executions'][0]['task']['items']
N, V, M = len(task), sum(volume(i) for i in task), sum(i['mass_kg'] for i in task)
assert (N,V) == (19,948801000)
close(M,114.538)
values, orders = {}, {}
all_samples = []
for slot, row, inherited, new, calls in zip(schedule['sequence'],metrics['slots'],hist['inherited_counts'],
                                            hist['new_commits'],hist['confirmed_network_attempts'],strict=True):
    path = batch/'slots'/slot
    ep = read(path/'episode.json')
    state, events = ep['final_state'], ep['events']
    placed = state['placed_items']
    ids = [i['item_id'] for i in placed]
    orders[slot] = ids
    assert inherited == 1 and ids[0] == 'item_03' and len(set(ids)) == len(ids) == new+1
    assert len(state['pending_items']) == 3 and not state['end_of_stream']
    assert ep['checkpoint']['reason'] == 'STOP_NO_PHYSICAL_CANDIDATE'
    assert row['category'] == 'EMPTY_POOL' and row['completed'] is row['stable_complete'] is False
    d, c = row['diagnostics'], row['cost']
    assert d['arrival_cursor'] == ep['checkpoint']['cursor'] == (11 if slot.startswith('A') else 7)
    assert d['inherited'] == {'items':1,'mass_kg':2.04,'volume_mm3':11020000}
    adds = [e for e in events if e['event'] == 'PLACE']
    assert len(adds) == new and all(e['monitor']['status'] == 'STABLE' for e in adds)
    assert adds[0]['selection']['source'] == 'FORCED_FROM_FROZEN_POOL'
    assert d['first_step_monitor_results'] == 1 and d['suffix_monitor_results'] == new-1
    assert d['assessable_coverage'] == 1 and d['first_predicted_instability_progress'] == 'NA'
    assert adds[0]['action']['candidate_id'] == {'A':'E2_00986aa3a14df465','B':'E2_2aeba209df8e7121'}[slot[0]]
    v = sum(math.prod(i['oriented_size_mm']) for i in placed)
    mass = sum(i['mass_kg'] for i in placed)
    h = max(i['pose']['z_base_mm'] + i['oriented_size_mm'][2] for i in placed)
    container = state['container']
    area = container['width_mm'] * container['length_mm']
    values[slot] = dict(placed_items=len(ids), placed_mass_kg=mass, placed_volume_mm3=v,
        placed_item_ratio=len(ids)/N, placed_volume_ratio=v/V, placed_mass_ratio=mass/M,
        actual_height_mm=h, fixed_container_utilization=v/(area*container['max_height_mm']),
        envelope_utilization=v/(area*h), stable_complete=0)
    for key,value in values[slot].items():
        close(value, {**d, **d['loading'], 'stable_complete':row['stable_complete']}[key])
    samples = c['request_samples']
    assert len(samples) == c['confirmed_network_attempts'] == row['send_quota_used'] == calls
    assert all(c[k] == 0 for k in ('unknown_send_count','provider_failures','invalid_responses','singleton_actions','failed_requests'))
    assert c['actual_cost_usd'] == hist['actual_cost_usd'] == 'UNKNOWN'
    for item in samples:
        saved = read(path/'ledger/timings'/f"{item['decision_id']}.json")
        assert saved['duration_s'] == item['total_request_s'] and item['network_attempted'] is True
    all_samples.extend(samples)
    seconds = sum(x['total_request_s'] for x in samples)
    assert c['order_wall_s'] == read(path/'end.json')['duration_s']
    use = c['usage']
    print(f'{slot} {len(ids)}/{N} volume={v} mass={mass:.3f} height={h} requests={calls} '
          f'tokens={use["input_tokens"]}/{use["output_tokens"]} request_s={seconds:.6f} slot_s={c["order_wall_s"]:.6f}')
assert len(all_samples) == 16
assert [sum(x['usage'][k] for x in all_samples) for k in ('input_tokens','output_tokens')] == [187090,4973]
ts = [x['total_request_s'] for x in all_samples]
print(f'request_s={sum(ts):.6f} range={min(ts):.6f}..{max(ts):.6f} prefix_import_s={schedule["prefix_import_s"]:.6f}')
assert set(orders['A_R1'])-set(orders['A_R2']) == {'item_07'}
assert set(orders['A_R2'])-set(orders['A_R1']) == {'item_06'}
assert set(orders['B_R1'])-set(orders['B_R2']) == {'item_05'}
assert set(orders['B_R2'])-set(orders['B_R1']) == {'item_06'}
assert orders['B_R1'].index('item_01') != orders['B_R2'].index('item_01')
assert {(volume(i),i['mass_kg']) for i in task if i['item_id'] in {'item_05','item_06','item_07'}} == {(64428000,6.529)}
for p,h in zip(metrics['pairs'],hist['pair_results'],strict=True):
    rep = p['repeat_slot']
    a,b = values[f'A_{rep}'],values[f'B_{rep}']
    for key in a:
        close(a[key]-b[key],p['delta_superset_a_minus_b'][key])
        close(b[key]-a[key],p['delta_b_minus_a'][key])
    assert p['valid'] and p['primary_outcome'] == h['primary_outcome'] == 'A'
    assert p['secondary_pareto'] == h['secondary_pareto'] == 'TRADE_OFF'
    assert h['stable_completion_tier'] == [0,0]
    close(h['volume_ratio_a_minus_b'],a['placed_volume_ratio']-b['placed_volume_ratio'])
    close(h['volume_ratio_b_minus_a'],b['placed_volume_ratio']-a['placed_volume_ratio'])
    print(rep,'primary A','A-B pp',round(100*h['volume_ratio_a_minus_b'],6),'TRADE_OFF')
counts = {}
for path in sorted((out/'JEV_JM_DESC_D0_20261116_01').glob('*_pair_inventory.jsonl')):
    counts[path.name.split('_')[0]] = sum(json.loads(line).get('fit_relation') in {
        'A_STRICT_SUPERSET','B_STRICT_SUPERSET'} for line in path.read_text().splitlines())
assert counts == {'P01':14,'P02':0,'P03':0,'P04':0,'P05':0}
print('D0 strict-superset pairs',counts)
print('offline audit PASS')

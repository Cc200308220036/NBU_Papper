import base64
import hashlib
import json
import math
import subprocess
from collections import Counter
from pathlib import Path

reviewed_head = '75feff08f584b78eca5ee8c0973199e1decb6342'
outputs = Path('semantic_pallet_planner/outputs')
batch = outputs / 'JEV_JM_D1_P01_PRODUCTION_20261203_01'
qa = outputs / 'JEV_JM_D1_P01_PRODUCTION_QA_INPUT_20261203_01'
old = outputs / 'JEV_JM_D1_P01_PRODUCTION_QA_REJECTED_CLI_20261203_01'
package = Path('semantic_pallet_planner/src/semantic_pallet_planner')
slots = ['A_R1', 'B_R1', 'B_R2', 'A_R2']

def sha(raw):
    return hashlib.sha256(raw).hexdigest()

def digest(value):
    return sha(json.dumps(value, ensure_ascii=False, sort_keys=True,
                          separators=(',', ':'), allow_nan=False).encode())

def read(path):
    return json.loads(path.read_bytes())

def seal(value):
    assert value['record_digest'] == digest({k: v for k, v in value.items() if k != 'record_digest'})

def manifest(path, remap=lambda p: p):
    rows = read(path)['files']
    assert len({row['path'] for row in rows}) == len(rows)
    for row in rows:
        path = remap(Path(row['path']))
        if path.as_posix() == 'docs/03_阶段产出分析/Jev/README.md':
            raw = subprocess.check_output(['git', 'show', f'{reviewed_head}:{path}'])
        else:
            raw = path.read_bytes()
        assert (len(raw), sha(raw)) == (row['bytes'], row['sha256']), row['path']
    print('manifest', path.parent.name, len(rows), 'PASS')

def reference(ref):
    raw = Path(ref['path']).read_bytes()
    assert (len(raw), sha(raw)) == (ref['bytes'], ref['sha256'])
    value = json.loads(raw)
    for key in ref['pointer'].split('/')[1:]:
        value = value[int(key)] if isinstance(value, list) else value[key]
    assert ref['value_digest'] == digest(value)
    return value

def journal(path, owner):
    rows = sorted(p for p in path.glob('*.json') if p.name != 'head.json')
    payload = []
    for i, p in enumerate(rows):
        row = read(p)
        seal(row)
        assert (p.stem, row['sequence'], row['owner'], row['previous_digest']) == (f'{i:06}', i, owner, previous if i else owner)
        previous = digest(row)
        payload.append(row['payload'])
    assert read(path/'head.json') == {'sequence': len(rows)-1, 'digest': previous}
    return payload, previous

manifest(batch/'delivery_manifest.json')
manifest(qa/'delivery_manifest.json')
manifest(old/'qa_input/delivery_manifest.json', lambda p: (
    old/'unlaunched_batch'/p.relative_to(batch) if p.is_relative_to(batch)
    else old/'qa_input'/p.name if p.is_relative_to(qa)
    else old/'admission_report_snapshot.md' if p.suffix == '.md' else p
))
s, q, launch = read(batch/'schedule.json'), read(qa/'independent_qa_ready.json'), read(batch/'launch.json')
result, metrics = read(batch/'batch_result.json'), read(batch/'metrics.json')
for value in (s, q):
    seal(value)
assert q['status'] == 'READY' and q['schedule_digest'] == digest(s)
assert q['permit_digests'] == [digest(p) for p in s['permits']]
assert launch == {'schedule_digest': digest(s), 'review_digest': digest(q)}
assert read(batch/'handoff.json')['review_digest'] == digest(q)
assert result['status'] == 'COMPLETE' and metrics['batch_result_digest'] == digest(result)
assert s['sequence'] == slots and s['global_max_sends'] == 68
assert len({e['allocation_id'] for e in s['executions']}) == len({e['job_id'] for e in s['executions']}) == 4
for field in ('source_files', 'physical_files'):
    for path, expected in s['identity'][field].items():
        assert sha((package/path).read_bytes()) == expected, (field, path)
    print(field, len(s['identity'][field]), 'PASS')
assert sha((package.parent/'jev_d1_metrics/__init__.py').read_bytes()) == s['identity']['metrics_sha256']
assert sha((package/'jev_select/tests/test_d1_production.py').read_bytes()) == read(qa/'tests.json')['test_source_sha256']
task = s['executions'][0]['task']
items = {x['item_id']: x for x in task['items']}
N = len(items)
V = sum(int(math.prod(x['dimensions_mm'].values())) for x in items.values())
M = sum(x['mass_kg'] for x in items.values())
assert (N, V) == (19, 948801000) and math.isclose(M, 114.538)
assert metrics['whole_order']['items'] == N and metrics['whole_order']['volume_mm3'] == V
assert math.isclose(metrics['whole_order']['mass_kg'], M)
configs = [e['config'] for e in s['executions']]
assert all(c == configs[0] for c in configs)
config = configs[0]
assert config['selector'] == 'jev_no_memory' and config['memory_mode'] == 'none'
assert config['model'] == 'jev-1.14.0' and config['max_retries'] == 0
assert config['stability_monitor']['algorithm'] == 'pct_exact_pose_network_v3'
assert read(qa/'official_service_and_solver_identity.json')['solver'] == config['stability_monitor']
counts = []
volumes = {}
end_times = []
checkpoint_count = request_checkpoint_count = 0
for slot, ex, permit, summary, row_metrics in zip(slots, s['executions'], s['permits'], result['slots'], metrics['slots'], strict=True):
    path = batch/'slots'/slot
    seal(ex)
    seal(permit)
    assert ex['task'] == task and ex['slot'] == permit['slot'] == summary['slot'] == row_metrics['slot'] == slot
    assert permit == read(path/'ledger/permit.json') and permit['execution_digest'] == digest(ex)
    assert Path(permit['ledger_root']).parent == Path(ex['storage_root'])
    assert ex['max_sends'] == permit['max_sends'] == 17 and ex['forced_sends'] == 0
    material = ex['material']
    inherited = material['inherited_prefix']
    prefix = material['retained']['state']
    assert len(material['retained']['bundle']['physical_candidates']) == 48
    assert digest(prefix) == inherited['state_digest'] and prefix['placed_count'] == 1 and prefix['arrival_count'] == 4
    assert reference(material['task_bindings']['runtime_task']) == task
    reference(material['task_bindings']['raw_task'])
    ready = reference(inherited['ready_record'])
    assert ready['placed_items'] == prefix['placed_items'] and ready['arrival_count'] == 3
    reference(inherited['events'])
    assert read(Path(inherited['events']['path']))['checkpoint']['state'] == prefix
    inherited_monitor = reference(inherited['monitor_record'])
    inherited_commit = reference(inherited['commit_record'])
    assert inherited_monitor['monitor']['status'] == 'STABLE'
    assert inherited_monitor['monitor']['result_digest'] == inherited['monitor_result_digest']
    assert inherited_commit['event'] == 'PLACE'
    checkpoints, cp_tail = journal(path/'checkpoints', digest(ex))
    requests, request_tail = journal(path/'ledger/requests', digest(permit))
    checkpoint_count += len(checkpoints)
    request_checkpoint_count += len(requests)
    assert result['stop_points'][slots.index(slot)] == {'slot': slot, 'started': True, 'journal_digest': cp_tail, 'request_digest': request_tail}
    assert checkpoints[0]['phase'] == 'SELECTED' and requests[0]['requests'] == []
    episode = read(path/'episode.json')
    cp = checkpoints[-1]
    assert episode['checkpoint'] == cp and episode['events'] == cp['events'] and cp['state'] == episode['final_state']
    assert row_metrics['checkpoint_digest'] == digest(cp)
    assert cp['phase'] == 'TERMINATED' and cp['reason'] == summary['reason'] == 'STOP_NO_PHYSICAL_CANDIDATE'
    events = cp['events']
    first = events[0]
    expected = {'A': 'E2_00986aa3a14df465', 'B': 'E2_2aeba209df8e7121'}[slot[0]]
    assert first['selection']['source'] == 'FORCED_FROM_FROZEN_POOL'
    assert first['action']['candidate_id'] == material['first_step']['candidate']['candidate_id'] == expected
    assert first['before'] == prefix and first['event'] == 'PLACE'
    assert events[-1]['bundle']['physical_candidates'] == events[-1]['bundle']['selectable_candidates'] == []
    placements = [e for e in events if e['event'] == 'PLACE']
    assert len(placements) == summary['new_commits']
    for event in placements:
        monitor = event['monitor']
        assert monitor['status'] == monitor['result']['status'] == 'STABLE' and monitor['attempted']
        assert monitor['result']['algorithm_identity'] == config['stability_monitor']['algorithm_identity']
        assert monitor['result_digest'] == digest(monitor['result'])
        assert monitor['binding']['config_digest'] == digest(config)
        assert monitor['binding']['decision_id'] == event['decision_id']
        assert event['after']['placed_count'] == event['before']['placed_count'] + 1
    placed = {x['item_id'] for x in cp['state']['placed_items']}
    assert len(placed) == 1 + len(placements) == cp['state']['placed_count']
    assert placed <= items.keys()
    mv = sum(int(math.prod(items[i]['dimensions_mm'].values())) for i in placed)
    mass = sum(items[i]['mass_kg'] for i in placed)
    volumes[slot] = mv / V
    diag = row_metrics['diagnostics']['loading']
    assert (len(placed), mv) == (diag['placed_items'], diag['placed_volume_mm3'])
    assert math.isclose(mass, diag['placed_mass_kg']) and math.isclose(mv/V, diag['placed_volume_ratio'])
    assert row_metrics['stable_complete'] is False and row_metrics['valid_strategy_result'] is True
    rows = requests[-1]['requests']
    assert row_metrics['requests_digest'] == digest(rows)
    assert [e['decision_id'] for e in placements[1:]] == [r['decision_id'] for r in rows]
    assert len(rows) == summary['confirmed_network_attempts'] == summary['send_quota_used'] <= 17
    assert summary['unknown_send_count'] == 0
    tokens = Counter()
    for request in rows:
        did = request['decision_id']
        assert [h['state'] for h in request['history']] == ['INTENT','SENDING','RESPONSE_SAVED','SELECTION_SAVED']
        assert request['send_started'] and request['origin'] == 'jev' and request['state'] == 'SELECTION_SAVED'
        ctx = read(path/'ledger/contexts'/f'{did}.json')
        decision = next(e for e in events if e.get('decision_id') == did)
        assert ctx == decision['context'] and digest(ctx) == request['context_digest']
        body = ctx['request_body']
        assert set(body) == {'model', 'state', 'questions'} and body['model'] == config['model']
        assert body['state']['memories'] == []
        assert digest(body) == request['body_digest'] and digest(ctx['display_mapping']) == request['mapping_digest']
        t = request['transport']
        assert t['network_attempted'] and t['http_status'] == 200 and digest(t) == request['transport_digest']
        raw = base64.b64decode(t['raw_body_b64'], validate=True)
        assert sha(raw) == t['raw_sha256']
        reply = json.loads(raw)
        choice = reply['answers']['next_action']['choice']
        assert reply['model'] == config['model'] and choice in body['questions']['next_action']['criteria']
        assert request['selection'] == decision['selection'] and choice == request['selection']['selected_display_id']
        assert ctx['display_mapping'][choice]['candidate_id'] == decision['action']['candidate_id']
        timing = read(path/'ledger/timings'/f'{did}.json')
        seal(timing)
        assert timing['owner'] == digest(permit) and timing['outcome_digest'] == digest(t) and timing['duration_s'] >= t['latency_s'] > 0
        sample = next(j for j in row_metrics['cost']['request_samples'] if j['decision_id'] == did)
        assert sample['total_request_s'] == timing['duration_s'] and sample['actual_cost_usd'] == 'UNKNOWN'
        assert sample['usage'] == reply['usage']
        tokens.update(reply['usage'])
    assert tokens == row_metrics['cost']['usage']
    start, end = read(path/'start.json'), read(path/'end.json')
    seal(start)
    seal(end)
    assert start['owner'] == end['owner'] == digest(ex) and end['outcome_digest'] == digest(cp)
    assert end['observed_at']-start['observed_at'] == end['duration_s'] == row_metrics['cost']['order_wall_s']
    assert not end_times or start['observed_at'] >= end_times[-1]
    end_times.append(end['observed_at'])
    counts.append(len(rows))
    print(slot, 'placed', len(placed), 'volume_mm3', mv, 'network', len(rows), 'usage', dict(tokens))

assert counts == [6,2,2,6] and sum(counts) == metrics['confirmed_network_attempts'] == 16
assert metrics['valid_pairs'] == 2
for rep, pair in enumerate(metrics['pairs'], 1):
    delta = volumes[f'A_R{rep}'] - volumes[f'B_R{rep}']
    assert pair['valid'] and pair['primary_outcome'] == 'A'
    assert pair['delta_b_minus_a']['placed_volume_ratio'] == -delta
    assert pair['delta_superset_a_minus_b']['placed_volume_ratio'] == delta
    print(f'R{rep} A-B volume ratio {delta:.12f}')
print('checkpoint journal rows', checkpoint_count, 'request journal rows', request_checkpoint_count)
print('frozen git HEAD', s['identity']['git_head'], 'archived git HEAD',
      subprocess.check_output(['git','rev-parse','HEAD'], text=True).strip())

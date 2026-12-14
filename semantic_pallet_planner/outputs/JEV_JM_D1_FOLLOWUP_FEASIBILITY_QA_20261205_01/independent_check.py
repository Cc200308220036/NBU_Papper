import hashlib
import json
from collections import Counter
from decimal import Decimal
from itertools import combinations
from pathlib import Path
import re
import subprocess

out = Path('semantic_pallet_planner/outputs')
dev = out/'JEV_JM_D1_FOLLOWUP_FEASIBILITY_20261205_01'
d0 = out/'JEV_JM_DESC_D0_20261116_01'
rev1 = out/'JEV_JM_REV1_FS_ENGINEERING_20261116_01'
parent = out/'JEV_JM_D1_P01_OFFLINE_ANALYSIS_QA_20261203_01'
base = '980e2f87c8f8c214cac24539adf2ecd68a675eaf'
reviewed = '37a0622b7e8a7c014df54003d97bde7d9bff7e66'
prod_index = 'docs/03_阶段产出分析/Jev/README.md'

def git(*args):
    return subprocess.check_output(['git', *args])

def read(path):
    return json.loads(Path(path).read_bytes())

def sha(raw):
    return hashlib.sha256(raw).hexdigest()

def match(row, raw=None):
    if raw is None:
        raw = Path(row['path']).read_bytes()
    assert sha(raw) == row['sha256'], row['path']
    if 'bytes' in row:
        assert len(raw) == row['bytes'], row['path']

def unique(rows, key):
    result = {row[key]:row for row in rows}
    assert len(result) == len(rows)
    return result

for folder, n, index_commit in ((dev,9,None),(d0,24,'d8712f699'),(parent,8,base)):
    rows = unique(read(folder/'delivery_manifest.json')['files'],'path')
    assert len(rows) == n
    for path, row in rows.items():
        match(row, git('show',f'{index_commit}:{path}') if path == prod_index else None)
    print(folder.name,'manifest',n,'PASS')
changed = set(git('diff','--name-only','-z',base,reviewed).decode().strip('\0').split('\0'))
dev_paths = {r['path'] for r in read(dev/'delivery_manifest.json')['files']}
assert changed == dev_paths | {(dev/'delivery_manifest.json').as_posix()}
source_refs = unique(read(dev/'input_receipts.json')['files'],'path')
assert len(source_refs) == 54
for row in source_refs.values():
    match(row)
print('input receipts',len(source_refs),'PASS; reviewed Git diff limited to',len(changed),'paths')
handoff = read(dev/'handoff.json')
report = Path(handoff['report'])
links = re.findall(r'\]\(([^)]+)\)',report.read_text())
assert all((report.parent/link.split('#',1)[0]).is_file() for link in links)
assert report.name in Path(handoff['index']).read_text()
print('report links',len(links),'PASS')
assert handoff['decision'] == 'STOP_INSUFFICIENT_OTHER_STATE_MATERIAL'
assert handoff['stop'] and handoff['selection']['new_selected_pairs'] == []
assert handoff['selection']['new_question'] == 'NONE' and handoff['selection']['new_controls'] == []
assert handoff['real_calls'] == handoff['real_calls_authorized'] == 0
assert handoff['selection']['old_d1_unused_allowance_reusable'] is False
assert handoff['GP6'] == 'PAUSED' and handoff['PLAN_01'] == 'BLOCKED'

preserve = read(dev/'preservation_receipt.json')
receipt_items = preserve['files']
receipt_sha = sha(json.dumps(receipt_items,ensure_ascii=False,sort_keys=True,separators=(',',':')).encode())
assert receipt_sha == preserve['canonical_file_table_sha256_before'] == preserve['canonical_file_table_sha256_after']
tracked = set(git('ls-files','-z').decode().strip('\0').split('\0'))
local_only = []
for row in receipt_items:
    p = Path(row['path'])
    if row['path'] in tracked:
        match(row)
    else:
        assert p.name == '.writer.lock' or any(part.endswith('.egg-info') for part in p.parts), p
        local_only.append(p)
assert len(receipt_items) == 1153 and len(local_only) == 16
assert {row['path'] for row in preserve['existing_untracked_writer_locks_retained']} == {
    p.as_posix() for p in local_only if p.name == '.writer.lock'}
print('preservation',len(receipt_items)-len(local_only),'tracked bytes PASS;',len(local_only),'developer-local records not reverified')

def classify(a,b):
    ap,bp = a['pose'],b['pose']
    if Decimal(ap['z_base_mm']) != 0 or Decimal(bp['z_base_mm']) != 0:
        return 'OUT_OF_SCOPE_NONFLOOR'
    if a['pick_item_id'] != b['pick_item_id']:
        return 'OUT_OF_SCOPE_CROSS_BOX'
    if Decimal(ap['yaw_deg']) != Decimal(bp['yaw_deg']):
        return 'OUT_OF_SCOPE_YAW'
    assert list(map(Decimal,a['oriented_size_mm'])) == list(map(Decimal,b['oriented_size_mm']))
    if all(Decimal(ap[k]) == Decimal(bp[k]) for k in ('x_mm','y_mm')):
        return 'DUPLICATE_EXACT_ACTION'
    return 'ELIGIBLE_FS_PAIR'

points = unique(read(rev1/'saved_input_inventory.json')['points'],'point_id')
roles = unique(read(out/'JEV_JM_REV0_DESIGN_20261116_01/source_role_matrix.json')['rows'],'original_source')
summaries = unique(read(d0/'diagnostic_summary.json')['states'],'point_id')
declared = unique(read(dev/'evidence_check.json')['states'],'point_id')
assert points.keys() == summaries.keys() == declared.keys() and len(points) == 5
totals = Counter()
sources, components = set(), set()
other = Counter()
for key in sorted(points):
    point, summary, declaration = points[key], summaries[key], declared[key]
    for original in ('state','pool'):
        match(point[original])
    raw_in, raw_result = summary['input_evidence']
    match(raw_in)
    match(raw_result)
    inp, given = read(raw_in['path']), read(raw_result['path'])['semantic']
    assert inp['descriptor_scope']['mode'] == 'FULL_POOL'
    assert inp['provenance'] == {'state_sha256':point['state']['sha256'],'pool_sha256':point['pool']['sha256']}
    assert given['input_sha256'] == raw_in['sha256']
    source, component = summary['source_order'],summary['source_component']
    role = roles[source]
    match(declaration['admission_ref'])
    assert source in read(declaration['admission_ref']['path'])['job_id']
    assert read(declaration['admission_ref']['path'])['job_id'] == declaration['historical_job_id']
    assert role['component'] == component == declaration['source_component'] and source == declaration['source_order']
    assert role['JM_training_exposure'] == declaration['exposure'] == 'EXPOSED_PER_FORMAL_RESERVATIONS_AND_C2_QA'
    assert declaration['saved_public_state'] == point['state']
    sources.add(source)
    components.add(component)
    actions = unique(inp['pool'],'candidate_id')
    fits = unique(given['actions'],'candidate_id')
    assert actions.keys() == fits.keys()
    archive = Path(summary['pair_inventory']['path'])
    match(summary['pair_inventory'])
    rows = [json.loads(line) for line in archive.read_text().splitlines()]
    local, areas = Counter(), Counter()
    for ordinal, (pair,row) in enumerate(zip(combinations(sorted(actions),2),rows,strict=True)):
        a,b = pair
        assert (row['A'],row['B'],row['point_id'],row['ordinal']) == (a,b,key,ordinal)
        status = classify(actions[a],actions[b])
        assert status == row['classification']
        local[status] += 1
        if status != 'ELIGIBLE_FS_PAIR':
            continue
        assert fits[a]['status'] == fits[b]['status'] == 'VALUE'
        fa,fb = set(fits[a]['fit_ids']),set(fits[b]['fit_ids'])
        direction = 'A_STRICT_SUPERSET' if fa > fb else 'B_STRICT_SUPERSET' if fb > fa else 'NO_DIRECTION' if fa == fb else 'TRADEOFF'
        assert direction == row['fit_relation']
        assert fa == set(row['A_fit_ids']) and fb == set(row['B_fit_ids'])
        local[direction] += 1
        if direction == 'NO_DIRECTION':
            areas[row['area_status']] += 1
    strict = local['A_STRICT_SUPERSET']+local['B_STRICT_SUPERSET']
    assert len(actions) == declaration['actions'] and len(rows) == declaration['all_pairs']
    assert strict == declaration['strict_pairs']
    assert dict(areas) == declaration['equal_fit_area_counts_from_saved_labels_only']
    totals.update(local)
    if not key.startswith('P01'):
        other.update(all_pairs=len(rows), eligible=local['ELIGIBLE_FS_PAIR'], strict=strict)
    print(key,source,'actions',len(actions),'all',len(rows),'eligible',local['ELIGIBLE_FS_PAIR'],
          'strict',strict,'equal',local['NO_DIRECTION'],'equal_fit_area_diff',areas['EQUAL_FIT_AREA_DIFF'])
assert len(sources) == 4 and len(components) == 3
assert totals == dict(OUT_OF_SCOPE_NONFLOOR=2018,OUT_OF_SCOPE_CROSS_BOX=1912,OUT_OF_SCOPE_YAW=297,
                      ELIGIBLE_FS_PAIR=663,A_STRICT_SUPERSET=5,B_STRICT_SUPERSET=9,NO_DIRECTION=649)
assert dict(other) == dict(all_pairs=3762,eligible=470,strict=0)
print('all classifications and saved Fit relations PASS; other states',dict(other))

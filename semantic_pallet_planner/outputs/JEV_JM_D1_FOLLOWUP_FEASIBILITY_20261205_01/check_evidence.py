"""Read sealed artifacts only; no project imports, simulation, selection or sends.

Run from the NBU_Papper root. JSON on stdout is the static evidence audit.
This audits saved IDs, sets, references and denominators; it does not rerun D0.
"""
import hashlib
import itertools
import json
from collections import Counter
from pathlib import Path
import platform
import subprocess


OUT = Path('semantic_pallet_planner/outputs')
D0 = OUT / 'JEV_JM_DESC_D0_20261116_01'
REV1 = OUT / 'JEV_JM_REV1_FS_ENGINEERING_20261116_01'
QA = OUT / 'JEV_JM_D1_P01_OFFLINE_ANALYSIS_QA_20261203_01'
BASELINE = '980e2f87c8f8c214cac24539adf2ecd68a675eaf'
D0_COMMIT = 'd8712f699'
INDEX = 'docs/03_阶段产出分析/Jev/README.md'
reads = {}


def raw(path):
    path = Path(path)
    data = path.read_bytes()
    reads[path.as_posix()] = {'path': path.as_posix(), 'bytes': len(data),
                              'sha256': hashlib.sha256(data).hexdigest()}
    return data


def read(path):
    return json.loads(raw(path))


def check_ref(ref):
    data = raw(ref['path'])
    assert hashlib.sha256(data).hexdigest() == ref['sha256'], ref['path']
    if 'bytes' in ref:
        assert len(data) == ref['bytes'], ref['path']
    return json.loads(data)


def manifest(folder, commit):
    data = read(folder / 'delivery_manifest.json')
    rows = data['files']
    assert len({r['path'] for r in rows}) == len(rows)
    for row in rows:
        if row['path'] == INDEX:
            data = subprocess.check_output(['git', 'show', f'{commit}:{INDEX}'])
            assert (len(data), hashlib.sha256(data).hexdigest()) == (row['bytes'], row['sha256'])
        else:
            check_ref(row) if row['path'].endswith('.json') else None
            data = raw(row['path'])
            assert (len(data), hashlib.sha256(data).hexdigest()) == (row['bytes'], row['sha256'])
    return {'entries': len(rows), 'status': 'MATCH',
            'index_policy': f'IMMUTABLE_GIT_BLOB:{commit}:{INDEX}'}


assert Path('AGENTS.md').is_file() and Path('.git').is_dir(), 'run at repository root'
d0_manifest = manifest(D0, D0_COMMIT)
qa_manifest = manifest(QA, BASELINE)
assert d0_manifest['entries'] == 24
frozen_inputs = read(D0 / 'input_manifest.json')
input_refs = {r['path']: r for r in frozen_inputs['files']}
summary = read(D0 / 'diagnostic_summary.json')
inventory = check_ref(input_refs[str(REV1 / 'saved_input_inventory.json')])
points = {p['point_id']: p for p in inventory['points']}
role_path = OUT / 'JEV_JM_REV0_DESIGN_20261116_01/source_role_matrix.json'
roles = check_ref(input_refs[str(role_path)])
sources = {r['original_source']: (i, r) for i, r in enumerate(roles['rows'])}
states = []
totals = Counter()
all_classifications, all_relations, all_areas = Counter(), Counter(), Counter()
for state_index, saved in enumerate(summary['states']):
    point = saved['point_id']
    source_input, result = [check_ref(r) for r in saved['input_evidence']]
    actions = {a['candidate_id']: a for a in source_input['pool']}
    results = {a['candidate_id']: a for a in result['semantic']['actions']}
    assert len(actions) == len(source_input['pool']) == saved['actions_planned']
    assert set(actions) == set(results)
    assert result['semantic']['input_sha256'] == saved['input_evidence'][0]['sha256']
    for ref in saved['input_evidence']:
        assert input_refs[ref['path']]['sha256'] == ref['sha256']
    path = Path(saved['pair_inventory']['path'])
    data = raw(path)
    assert hashlib.sha256(data).hexdigest() == saved['pair_inventory']['sha256']
    rows = [json.loads(line) for line in data.splitlines()]
    expected = list(itertools.combinations(sorted(actions), 2))
    assert [(r['A'], r['B']) for r in rows] == expected
    assert [r['ordinal'] for r in rows] == list(range(len(rows)))
    assert len(rows) == saved['pairs_planned'] == saved['pairs_enumerated']
    counts, relations, areas, strict_ordinals = Counter(), Counter(), Counter(), []
    for row in rows:
        assert row['point_id'] == point
        counts[row['classification']] += 1
        if row['classification'] != 'ELIGIBLE_FS_PAIR':
            continue
        a, b = actions[row['A']], actions[row['B']]
        assert a['pick_item_id'] == b['pick_item_id']
        assert a['pose']['yaw_deg'] == b['pose']['yaw_deg']
        assert a['pose']['z_base_mm'] == b['pose']['z_base_mm'] == '0'
        assert a['oriented_size_mm'] == b['oriented_size_mm']
        assert a['pose'] != b['pose']
        assert results[row['A']]['status'] == results[row['B']]['status'] == 'VALUE'
        assert row['A_fit_ids'] == results[row['A']]['fit_ids']
        assert row['B_fit_ids'] == results[row['B']]['fit_ids']
        a_fit, b_fit = set(row['A_fit_ids']), set(row['B_fit_ids'])
        relation = ('A_STRICT_SUPERSET' if a_fit > b_fit else
                    'B_STRICT_SUPERSET' if b_fit > a_fit else
                    'NO_DIRECTION' if a_fit == b_fit else 'TRADEOFF')
        assert row['fit_relation'] == relation
        relations[relation] += 1
        if relation in {'A_STRICT_SUPERSET', 'B_STRICT_SUPERSET'}:
            strict_ordinals.append(row['ordinal'])
        if relation == 'NO_DIRECTION':
            areas[row['area_status']] += 1
    for actual, saved_counts in [(counts, saved['classification_counts']),
                                  (relations, saved['fit_relation_counts']),
                                  (areas, saved['area_counts'])]:
        assert dict(actual) == {k: v for k, v in saved_counts.items() if v}
    source_index, source = sources[saved['source_order']]
    assert source['component'] == saved['source_component']
    assert source['JM_training_exposure'] == 'EXPOSED_PER_FORMAL_RESERVATIONS_AND_C2_QA'
    job = {'P01': 1, 'P02': 2, 'P03': 4, 'P04': 5, 'P05': 6}[point[:3]]
    admission_path = OUT / f'JEV_JM1_C1_REAL_BASELINES_20261112_01/job_{job}_admission.json'
    admission = check_ref(input_refs[str(admission_path)])
    assert saved['source_order'] in admission['job_id']
    strict_count = len(strict_ordinals)
    states.append({'point_id': point, 'source_order': saved['source_order'],
                   'source_component': saved['source_component'], 'historical_job_id': admission['job_id'],
                   'saved_public_state': points[point]['state'], 'exposure': source['JM_training_exposure'],
                   'other_unrecorded_uses': source['exposure']['other_unrecorded_uses'],
                   'actions': len(actions), 'all_pairs': len(rows),
                   'classification_counts': dict(counts), 'fit_relation_counts': dict(relations),
                   'equal_fit_area_counts_from_saved_labels_only': dict(areas),
                   'strict_pairs': strict_count, 'strict_pair_ordinals': strict_ordinals,
                   'same_hypothesis_material': 'AVAILABLE_EXPOSED_P01_ALREADY_CLOSED' if strict_count
                        else 'OUT_OF_SCOPE_NONFLOOR' if not counts['ELIGIBLE_FS_PAIR'] else 'NO_STRICT_PAIR',
                   'summary_ref': {'path': str(D0 / 'diagnostic_summary.json'), 'pointer': f'/states/{state_index}'},
                   'source_ref': {'path': str(role_path), 'pointer': f'/rows/{source_index}'},
                   'admission_ref': input_refs[str(admission_path)],
                   'input_evidence': saved['input_evidence'], 'pair_inventory': saved['pair_inventory']})
    totals.update(actions=len(actions), all_pairs=len(rows), eligible_pairs=counts['ELIGIBLE_FS_PAIR'],
                  strict_pairs=strict_count, equal_fit_pairs=relations['NO_DIRECTION'])
    all_classifications.update(counts)
    all_relations.update(relations)
    all_areas.update(areas)
assert totals == dict(actions=220, all_pairs=4890, eligible_pairs=663, strict_pairs=14, equal_fit_pairs=649)
assert sum(s['strict_pairs'] > 0 for s in states) == 1
assert all(not s['strict_pairs'] for s in states[1:])
assert len({s['source_order'] for s in states}) == 4
assert len({s['source_component'] for s in states}) == 3
assert summary['pairs_planned'] == summary['pairs_enumerated'] == 4890
assert sum(all_classifications.values()) == 4890
print(json.dumps({'version': 'jm_d1_followup_feasibility_evidence_v1',
                  'python': platform.python_version(), 'qa_baseline': BASELINE,
                  'audit_scope': 'SAVED_BYTES_IDS_SETS_AND_DENOMINATORS_ONLY_NO_GEOMETRY_OR_TRAJECTORY_RERUN',
                  'status': 'STATIC_EVIDENCE_MATCH', 'd0_manifest': d0_manifest, 'parent_qa_manifest': qa_manifest,
                  'historical_d0_input_manifest_entries': len(input_refs),
                  'historical_d0_input_manifest_all_files_revalidated': False,
                  'input_scope_note': 'Only 10 fixed FULL_POOL files and source/inventory/admission metadata used here are revalidated against D0; no current source/AGENTS re-signing.',
                  'states': states, 'totals': dict(totals),
                  'classification_counts': dict(all_classifications), 'fit_relation_counts': dict(all_relations),
                  'equal_fit_area_counts_from_saved_labels_only': dict(all_areas),
                  'other_state_denominator': {'states': 4, 'all_pairs': 3762,
                                               'eligible_pairs': 470, 'strict_pairs': 0},
                  'source_denominator': {'original_orders': 4, 'conservative_components': 3,
                                         'states': 5, 'certified_unseen': 0},
                  'decision': 'STOP_INSUFFICIENT_OTHER_STATE_MATERIAL',
                  'new_question': 'NONE', 'selected_new_pairs': [], 'real_sends': 0,
                  'reads': sorted(reads.values(), key=lambda r: r['path'])},
                 ensure_ascii=False, indent=2))

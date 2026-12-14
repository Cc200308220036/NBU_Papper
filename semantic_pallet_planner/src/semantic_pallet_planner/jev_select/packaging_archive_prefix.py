"""JM-D2B fixed historical evidence validator. No runtime/transport/solver imports.

The public API pins original bytes before calling the semantic checker. The
checker is also tested on resealed temporary copies; it cannot issue envelopes.
An envelope contains references/digests and observed IDs, never a runnable state.
Legacy seals use contracts.digest, including the complete sealed predecessor.
"""
from __future__ import annotations

import argparse
import copy
from decimal import Decimal
import hashlib
from importlib.metadata import version
import json
import math
from pathlib import Path
import platform
import sys

from jsonschema import Draft202012Validator
from .contracts import canonical, digest, validate_schema, JevSelectError
from .packaging_versions import (JM_ARCHIVE_INPUT, JM_ARCHIVE_RESULT_V2,
                                 JM_ARCHIVE_ENVELOPE, JM_ARCHIVE_PREFIX_SCHEMAS)

PACKAGE = Path(__file__).parent
SCOPE = PACKAGE / 'configs/jm_archive_prefix_scope_v1.json'
B = 'semantic_pallet_planner/outputs/JEV_JM1_B2_FREEZE_CLOSURE_20261112_01'
C = 'semantic_pallet_planner/outputs/JEV_JM1_C1_REAL_BASELINES_20261112_01'
R = B + '/materials/future_runs/baseline_1'
D = 'semantic_pallet_planner/outputs/JEV_JM_DESC_D1_DESIGN_20261116_01'
A = 'semantic_pallet_planner/outputs/JEV_JM_DESC_D2A_20261116_01'
Q = 'semantic_pallet_planner/outputs/JEV_JM_DESC_D2A_QA_20261116_01'
TASK = 'semantic_pallet_planner/outputs/DATA_JEV_PACKAGING_LOAD_20261102_02/tasks/NEW_00100027_controlled_base.json'
STAGE = lambda n: R + f'/stages/{n:06}.json'
TARGET = {'point_id': 'P01_ffcfcc6e4af4',
          'decision_id': 'JM1_C1_NEW_00100027_controlled_base_3632016712acb138_D0001', 'stage': 10}
PAIR = {'A': ('E2_00986aa3a14df465', 'C37', '-300', '87.5'),
        'B': ('E2_2aeba209df8e7121', 'C46', '80', '-12.5')}


class ArchiveRejected(ValueError):
    def __init__(self, code, path, pointer=''):
        self.failure = {'code': code, 'path': str(path), 'pointer': pointer}
        super().__init__(code + ': ' + str(path) + '#' + pointer)


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def strict_load(raw, *, exact=False):
    def pairs(values):
        out = {}
        for k, v in values:
            if k in out:
                raise ValueError('duplicate key')
            out[k] = v
        return out
    def reject(_):
        raise ValueError('nonfinite number')
    return json.loads(raw, object_pairs_hook=pairs, parse_constant=reject,
                      parse_float=Decimal if exact else float)


def seal(value):
    # Same convention as packaging_jev_forks.seal, without importing the engine.
    value['record_digest'] = digest({k: v for k, v in value.items() if k != 'record_digest'})
    return value


def path_under(root, relative):
    root = Path(root).resolve()
    p = (root / relative).resolve()
    if Path(relative).is_absolute() or not p.is_relative_to(root):
        raise ArchiveRejected('PATH_OUTSIDE_ROOT', relative)
    return p


def scope():
    return strict_load(SCOPE.read_bytes())


def source_paths():
    """Exact validator dependency closure plus tests and public registry edits."""
    base = 'semantic_pallet_planner/src/semantic_pallet_planner/'
    local = ['__init__.py', 'jev_select/__init__.py', 'jev_select/contracts.py',
             'jev_select/packaging_versions.py', 'jev_select/packaging_archive_prefix.py',
             'jev_select/packaging_jev_v13.py',
             'jev_select/configs/jm_archive_prefix_scope_v1.json',
             'jev_select/tests/test_archive_prefix.py']
    schemas = ['jm_v13_start', 'jm_v13_execution', 'jm_v13_journal', 'checkpoint_v13',
               'candidate_bundle_v13', 'decision_context_v13', 'selection_result_v13']
    schemas += list(JM_ARCHIVE_PREFIX_SCHEMAS.values())
    local += ['jev_select/schemas/' + n + '.schema.json' for n in schemas]
    local += ['jev_select/stability/schemas/stability_result_v3.schema.json']
    return sorted(base + n for n in local)


def current_identity():
    # Identity always describes the code actually imported, independent of evidence root.
    root = Path(__file__).resolve().parents[4]
    rows = []
    for p in source_paths():
        raw = path_under(root, p).read_bytes()
        rows.append({'path': p, 'sha256': sha(raw), 'bytes': len(raw)})
    return {'role': 'ARCHIVE_VALIDATOR_ONLY', 'source_files': rows,
            'source_digest': digest(rows), 'config_digest': sha(SCOPE.read_bytes()),
            'environment': {'python': platform.python_version(), 'platform': platform.platform(),
                            'executable_sha256': sha(Path(sys.executable).read_bytes()),
                            'jsonschema': version('jsonschema')}}


def prepare_input(root):
    """Freeze current validator/environment separately from original evidence."""
    value = {'version': JM_ARCHIVE_INPUT, 'target': copy.deepcopy(TARGET),
             'evidence': scope()['files'], 'current_validator_identity': current_identity()}
    validate_schema(JM_ARCHIVE_INPUT, value)
    return value


class Checks:
    def __init__(self):
        self.rows = []
        self.path = '<input>'
        self.pointer = ''
        self.current_source_digest = current_identity()['source_digest']

    def need(self, ok, code, path=None, pointer=''):
        self.path = path or self.path
        self.pointer = pointer
        if not ok:
            raise ArchiveRejected(code, self.path, pointer)
        self.rows.append({'check': code, 'path': self.path, 'pointer': pointer, 'status': 'VERIFIED'})

    def equal(self, actual, expected, code, path=None, pointer=''):
        self.need(canonical(actual) == canonical(expected), code, path, pointer)

    def sealed(self, value, path, pointer=''):
        self.need(value.get('record_digest') == digest({k: v for k, v in value.items() if k != 'record_digest'}),
                  'RECORD_SEAL', path, pointer)

    def schema(self, name, value, path, pointer=''):
        try:
            validate_schema(name, value)
        except JevSelectError as exc:
            raise ArchiveRejected('SAVED_SCHEMA_' + name, path, pointer) from exc
        self.need(True, 'SCHEMA_' + name, path, pointer)


def load_originals(root, request, checks):
    checks.equal(request['evidence'], scope()['files'], 'PINNED_WHITELIST', '<input>', '/evidence')
    docs, raws = {}, {}
    for ref in request['evidence']:
        p = ref['path']
        try:
            raw = path_under(root, p).read_bytes()
        except OSError as exc:
            raise ArchiveRejected('MISSING_EVIDENCE', p) from exc
        checks.need(len(raw) == ref['bytes'] and sha(raw) == ref['sha256'], 'ORIGINAL_BYTES', p)
        try:
            docs[p] = strict_load(raw)
            canonical(docs[p])  # Reject overflow to infinity as well as NaN tokens.
        except (ValueError, JevSelectError) as exc:
            raise ArchiveRejected('INVALID_SAVED_JSON', p) from exc
        raws[p] = raw
    return docs, raws


def _box_projection(obj):
    """Serialization-only projection of saved inputs; no physical assessment."""
    return {'item_id': obj['item_id'],
            'dimensions_mm': [obj['dimensions_mm'][k] for k in ('length', 'width', 'height')],
            'mass_kg': obj['mass_kg'],
            'bottom_center_mm': [obj['pose'][k] for k in ('x_mm', 'y_mm', 'z_base_mm')],
            'yaw_deg': obj['pose']['yaw_deg']}


def _validate_monitor(event, ex, checks, path):
    m = event['monitor']; config = ex['config']; frozen = config['stability_monitor']
    checks.need(type(m) is dict and set(m) == {'version', 'binding', 'status', 'result', 'attempted',
                'committed', 'result_digest', 'credential_digest'}, 'MONITOR_SHAPE', path, '/checkpoint/pending_event/monitor')
    checks.need(m['version'] == 'selected_action_monitor_v1' and m['status'] == 'STABLE'
                and m['attempted'] is True and m['committed'] is False,
                'SAVED_STABLE_PRECOMMIT', path, '/checkpoint/pending_event/monitor')
    checks.need(m['credential_digest'] == digest({k: v for k, v in m.items() if k != 'credential_digest'})
                and m['result_digest'] == digest(m['result']), 'MONITOR_SEALS', path)
    candidates = event['bundle']['selectable_candidates']
    selected = [x for x in candidates if x['candidate_id'] == event['selection']['selected_candidate_id']]
    checks.need(len(selected) == 1, 'COMMITTED_CANDIDATE_MEMBER', path)
    chosen = selected[0]
    selection = event['selection']; checks.schema('selection_result', selection, path)
    ctx = event['context']; obs = event['observation']; proposed = event['proposed_action']
    checks.need(selection['status'] in ('selected','singleton')
                and selection['local_binding_digest'] == digest(ctx['local_binding'])
                and ctx['display_mapping'][selection['selected_display_id']]['candidate_id'] == chosen['candidate_id'],
                'PREFIX_SELECTION_BINDING', path)
    action = {k:obs[k] for k in ('request_id','state_hash','observation_digest','instruction_digest')}
    action.update(candidate_id=chosen['candidate_id'], candidate_set_digest=digest(candidates))
    checks.equal(proposed, action, 'PREFIX_PROPOSED_ACTION_BINDING', path)
    expected = {k + '_digest': digest(event[v]) for k, v in
                [('state', 'before'), ('action', 'proposed_action'), ('selection', 'selection'),
                 ('context', 'context'), ('bundle', 'bundle')]}
    expected.update(candidate_digest=digest(chosen), config_digest=digest(config),
                    decision_id=event['decision_id'], runtime_identity=config['runtime_identity'])
    checks.equal(m['binding'], expected, 'MONITOR_OUTER_BINDING', path)
    checks.need(frozen['enabled'] is True and frozen['algorithm'] == 'pct_exact_pose_network_v3',
                'SUPPORTED_MONITOR_ALGORITHM', path)
    result = m['result']
    schema_path = PACKAGE / 'stability/schemas/stability_result_v3.schema.json'
    raw = schema_path.read_bytes()
    checks.need(sha(raw) == frozen['algorithm_identity']['files_sha256']['schemas/stability_result_v3.schema.json'],
                'SAVED_RESULT_SCHEMA_IDENTITY', path)
    errors = list(Draft202012Validator(strict_load(raw)).iter_errors(result))
    checks.need(not errors, 'SAVED_RESULT_REPRESENTATION', path, '/checkpoint/pending_event/monitor/result')
    checks.need(result['version'] == 'pct_stability_result_v3' and result['status'] == 'STABLE'
                and result['baseline_status'] == 'STABLE' and result['reason_code'] == 'CONTACT_NETWORK_BALANCED'
                and result['first_bad_prefix'] is None and result['failed_item_id'] is None
                and result['height_delta_mm'] == 0 and result['kernel_calls'] == 1,
                'SAVED_RESULT_STATUS', path)
    checks.equal(result['algorithm_identity'], frozen['algorithm_identity'], 'RESULT_ALGORITHM_BINDING', path)
    checks.need(result['config_digest'] == digest(frozen['kernel_config'])
                and result['candidate_id'] == chosen['pick_item_id'], 'RESULT_CONFIG_ITEM_BINDING', path)
    before = event['before']; c = before['container']
    state_projection = {'container_mm': [c[k] for k in ('length_mm', 'width_mm', 'max_height_mm')],
                        'placed': [_box_projection(x) for x in before['placed_items']]}
    obj = next(x['item'] for x in before['pending_items'] if x['item']['item_id'] == chosen['pick_item_id'])
    candidate_projection = _box_projection({**obj, 'pose': chosen['pose']})
    checks.need(result['state_digest'] == digest(state_projection)
                and result['candidate_digest'] == digest(candidate_projection), 'RESULT_INPUT_PROJECTION_BINDING', path)
    # Compare recorded evaluated pose to the saved candidate; simple coordinate serialization only.
    pose = chosen['pose']; size = chosen['oriented_size_mm']
    evaluated = {'item_id': chosen['pick_item_id'],
                 'original_bottom_center_mm': [pose[k] for k in ('x_mm', 'y_mm', 'z_base_mm')],
                 'kernel_corner_mm': [pose['x_mm'] + c['length_mm']/2 - size[0]/2,
                                      pose['y_mm'] + c['width_mm']/2 - size[1]/2, pose['z_base_mm']],
                 'oriented_size_mm': size, 'density_kg_mm3': obj['mass_kg']/(size[0]*size[1]*size[2])}
    checks.equal(result['evaluated_pose'], evaluated, 'RESULT_EVALUATED_POSE_BINDING', path)
    diag = result['diagnostics']
    checks.need(diag.get('evaluated_scope') == 'exact_pose_contact_network'
                and diag.get('geometry_revision') == 'exact_pose_v3'
                and diag.get('vertical_drop_reconstruction') is False,
                'SUPPORTED_SAVED_DIAGNOSTICS', path)
    checks.equal(diag.get('config'), frozen['kernel_config'], 'RESULT_DIAGNOSTIC_CONFIG', path)
    return chosen


def _validate_state(state, task, cursor, checks, path):
    items = {x['item_id']: x for x in task['items']}
    arrived = task['arrival_order'][:cursor]
    checks.need(type(cursor) is int and 0 <= cursor <= 4 and state['arrival_count'] == cursor,
                'ARRIVAL_CURSOR', path)
    checks.equal(state['arrived_ids'], arrived, 'ARRIVAL_PREFIX', path)
    checks.equal(state['container'], task['container'], 'STATE_CONTAINER', path)
    checks.need(state['buffer_capacity'] == task['buffer_capacity'] == 3 and state['end_of_stream'] is False,
                'STATE_BUFFER_STREAM', path)
    checks.need(state['event_index'] == cursor + state['placed_count'], 'STATE_EVENT_INDEX', path)
    pending = state['pending_items']; placed = state['placed_items']
    ids = [x['item']['item_id'] for x in pending] + [x['item_id'] for x in placed]
    checks.need(len(ids) == len(set(ids)) and set(ids) == set(arrived)
                and state['placed_count'] == len(placed), 'ARRIVED_PARTITION', path)
    checks.equal(state['attributes'], {k: task['attributes'][k] for k in arrived}, 'ARRIVED_ATTRIBUTES_ONLY', path)
    checks.need([x['slot'] for x in pending] == list(range(len(pending))), 'BUFFER_SLOTS', path)
    for x in pending:
        checks.equal(x['item'], items[x['item']['item_id']], 'BUFFER_ITEM_PAYLOAD', path)
        checks.need(type(x['arrival_index']) is int and 0 <= x['arrival_index'] < cursor
                    and task['arrival_order'][x['arrival_index']] == x['item']['item_id'], 'BUFFER_ARRIVAL_INDEX', path)
    for x in placed:
        checks.equal({k: x[k] for k in items[x['item_id']]}, items[x['item_id']], 'PLACED_ITEM_PAYLOAD', path)
        # Only the single admitted floor prefix is supported; no ledger reconstruction.
        checks.need(x['item_id'] == 'item_03' and x['supported_load_kg'] == 0
                    and x['support_fractions'] == [] and x['top_load_limit_kg_synthetic'] == 54,
                    'SAVED_AREA_LOAD_LEDGER', path)


def _validate_saved_resources(candidate, criterion, state, aliases, checks, path, index, label):
    """Only the archived floor/empty-support representation is assessable here.

    No candidate after-state or load allocation is reconstructed. Nonempty load
    deltas/fractions have no independently saved witness in this fixed prefix.
    Check observable aliases and existing ledger values before refusing them.
    """
    base = '/checkpoint/pending_event/context/criteria/' + label
    support_base = f'/checkpoint/pending_event/bundle/selectable_candidates/{index}/support'
    placed = {x['item_id']: x for x in state['placed_items']}
    placed_aliases = {aliases[name]: obj for name, obj in placed.items()}
    observed_aliases = set(aliases.values())
    supports = candidate['support']['support_item_ids']
    for i, name in enumerate(supports):
        checks.need(name in placed, 'PUBLIC_SUPPORT_OBJECT_NOT_PLACED', path,
                    support_base + f'/support_item_ids/{i}')
    features = criterion['features']
    checks.need(set(features) == {'com_margin_mm','geometry_score','resulting_max_height_mm',
                'resulting_volume_utilization','support_fractions','support_ratio','supported_by'},
                'UNSUPPORTED_SAVED_FEATURE_FIELDS', path, base + '/features')
    for i, alias in enumerate(features['supported_by']):
        checks.need(alias in placed_aliases, 'PUBLIC_SUPPORT_ALIAS_NOT_PLACED', path,
                    base + f'/features/supported_by/{i}')
    checks.equal(features['supported_by'], [aliases[name] for name in supports],
                 'PUBLIC_SUPPORT_ALIAS_BINDING', path, base + '/features/supported_by')
    for i, fraction in enumerate(features['support_fractions']):
        pointer = base + f'/features/support_fractions/{i}'
        checks.need(fraction['object_id'] in placed_aliases, 'PUBLIC_FRACTION_ALIAS_NOT_PLACED',
                    path, pointer + '/object_id')
        checks.need(False, 'UNVERIFIABLE_SAVED_SUPPORT_FRACTION', path, pointer)
    for i, change in enumerate(criterion['load_changes']):
        pointer = base + f'/load_changes/{i}'
        alias = change['object_id']
        checks.need(alias in observed_aliases, 'PUBLIC_LOAD_ALIAS_NOT_OBSERVED', path, pointer + '/object_id')
        checks.need(alias in placed_aliases, 'PUBLIC_LOAD_OBJECT_NOT_PLACED', path, pointer + '/object_id')
        saved = placed_aliases[alias]
        checks.need(change['before_top_load_kg'] == saved['supported_load_kg']
                    and change['max_top_load_kg'] == saved['top_load_limit_kg_synthetic'],
                    'PUBLIC_LOAD_LEDGER_BINDING', path, pointer)
        checks.need(False, 'UNVERIFIABLE_SAVED_LOAD_CHANGE', path, pointer)
    # All 24 first-prefix and 48 target saved candidates use this representation.
    # Other forms need independent evidence; never infer them from public geometry.
    checks.need(candidate['pose']['z_base_mm'] == 0 and supports == []
                and features['supported_by'] == [] and features['support_fractions'] == []
                and candidate['load'] == {'downward_load_kg':0.0,'minimum_remaining_capacity_kg':None},
                'UNSUPPORTED_SAVED_SUPPORT_REPRESENTATION', path, support_base)
    checks.equal(criterion['load_changes'], [], 'SAVED_FLOOR_LOAD_LEDGER_UNCHANGED', path, base + '/load_changes')


def _validate_public(event, ex, checks, path):
    s = event['before']; o = event['observation']; b = event['bundle']; ctx = event['context']
    checks.schema('candidate_bundle', b, path); checks.schema('decision_context', ctx, path)
    checks.need(set(o) == {'available_objects','buffer_context','capability_version','container','coordinate_convention',
                'images','instruction_digest','instruction_text','observation_digest','placed_objects','placement_convention',
                'regions','rendering_version','request_id','sampling_grid_mm','schema_version','spatial_eps_mm','state_hash','units'},
                'SUPPORTED_OBSERVATION_FIELDS', path)
    checks.need(ctx['version'] == 'jev_decision_context_v13' and b['version'] == 'jev_candidate_bundle_v13',
                'SUPPORTED_PUBLIC_VERSIONS', path)
    checks.need(b['physical_candidates'] == b['selectable_candidates'] and b['physical_digest'] == digest(b['physical_candidates'])
                and b['selectable_digest'] == digest(b['selectable_candidates'])
                and b['observation_digest'] == o['observation_digest'], 'BUNDLE_DIGESTS', path)
    available = []
    for slot in s['pending_items']:
        item = slot['item']; name = item['item_id']
        available.append({**{k: item[k] for k in ('dimensions_mm', 'mass_kg', 'stackable', 'fragile', 'weight_class')},
                          **s['attributes'][name]})
    placed = []
    for item in s['placed_items']:
        placed.append({**{k: item[k] for k in ('dimensions_mm', 'mass_kg', 'stackable', 'fragile', 'weight_class', 'pose', 'oriented_size_mm')},
                       **s['attributes'][item['item_id']]})
    checks.equal(o['available_objects'], available, 'OBSERVATION_BUFFER_PAYLOAD', path)
    checks.equal(o['placed_objects'], placed, 'OBSERVATION_PLACED_PAYLOAD', path)
    checks.equal(o['container'], s['container'], 'OBSERVATION_CONTAINER', path)
    pending = [{k: v for k, v in x.items() if k != 'item'} | {'object_id': x['item']['item_id']} for x in s['pending_items']]
    checks.equal(o['buffer_context'], {'capacity': 3, 'end_of_stream': False,
                 'event_index': s['event_index'], 'pending': pending}, 'OBSERVATION_BUFFER_CONTEXT', path)
    state_keys = ('container','placed_objects','available_objects','regions','buffer_context','capability_version',
                  'coordinate_convention','placement_convention','rendering_version','spatial_eps_mm','sampling_grid_mm')
    checks.need(o['state_hash'] == digest({k:o[k] for k in state_keys})
                and o['observation_digest'] == digest({k:v for k,v in o.items() if k not in ('request_id','observation_digest')}),
                'OBSERVATION_DIGESTS', path)
    checks.need(o['images'] == [] and o['regions'] == [] and o['instruction_text'] == ex['task']['instruction_text']
                and o['instruction_digest'] == digest(o['instruction_text']), 'OBSERVATION_SCOPE', path)
    pool = b['selectable_candidates']; mapping = ctx['display_mapping']; criteria = ctx['criteria']
    ids = {x['candidate_id']: x for x in pool}
    checks.need(len(ids) == len(pool) and set(mapping) == set(criteria)
                and len(mapping) == len(ids) and {x['candidate_id'] for x in mapping.values()} == set(ids),
                'COMPLETE_UNIQUE_MAPPING', path)
    aliases = {x['object_id']: f'B{i:03d}' for i, x in enumerate(placed + available, 1)}
    for label, entry in mapping.items():
        candidate = ids[entry['candidate_id']]
        checks.equal(entry, {'candidate_id': candidate['candidate_id'], 'pick_item_id': candidate['pick_item_id'],
                            'candidate_digest': digest(candidate)}, 'MAPPING_MEMBER', path, '/context/display_mapping/' + label)
        checks.need(candidate['pick_item_id'] in {x['item']['item_id'] for x in s['pending_items']}, 'CANDIDATE_OBSERVED_ONLY', path)
        criterion = criteria[label]
        checks.need(set(criterion) == {'pick_object','pose','oriented_size_mm','features','load_changes'}, 'SUPPORTED_CRITERION_FIELDS', path)
        _validate_saved_resources(candidate, criterion, s, aliases, checks, path,
                                  pool.index(candidate), label)
        features = criterion['features']
        checks.need(features['support_ratio'] == candidate['support']['support_ratio']
                    and features['com_margin_mm'] == candidate['support']['com_margin_mm']
                    and features['resulting_max_height_mm'] == candidate['resulting_geometry']['max_height_mm']
                    and features['resulting_volume_utilization'] == candidate['resulting_geometry']['volume_utilization']
                    and features['supported_by'] == [aliases[x] for x in candidate['support']['support_item_ids']],
                    'SAVED_CRITERION_FEATURE_BINDING', path)
        checks.need(criterion['pick_object'] == aliases[candidate['pick_item_id']]
                    and criterion['pose'] == candidate['pose'] and criterion['oriented_size_mm'] == candidate['oriented_size_mm'],
                    'PUBLIC_EXACT_CANDIDATE', path, '/context/criteria/' + label)
    local = ctx['local_binding']
    expected = {k: o[k] for k in ('request_id', 'state_hash', 'observation_digest', 'instruction_digest')}
    expected.update(event_index=s['event_index'], decision_id=event['decision_id'], job_id=ex['job_id'],
                    runtime_identity=ex['config']['runtime_identity'], config_digest=digest(ex['config']),
                    generator_config_digest=b['generator_config_digest'], physical_digest=b['physical_digest'],
                    selectable_digest=b['selectable_digest'], policy_digest=b['policy_digest'],
                    prompt_version=ex['config']['prompt_version'], feature_version=ex['config']['feature_version'])
    for key, value in [('mapping_digest', mapping), ('model_state_digest', ctx['model_state']),
                       ('criteria_digest', criteria), ('request_body_digest', ctx['request_body'])]:
        expected[key] = digest(value)
    checks.equal(local, expected, 'CONTEXT_LOCAL_BINDINGS', path)
    body = ctx['request_body']; model = ctx['model_state']
    checks.need(set(body) == {'model', 'state', 'questions'} and body['state'] == model
                and body['model'] == ex['config']['model']
                and body['questions']['next_action']['criteria'] == criteria and model['memories'] == [],
                'SAVED_REQUEST_PROJECTION', path)
    # Inspect only saved public data. No call to public_facts/apply_candidate/layout_facts.
    checks.need(set(model) == {'assumptions','available_objects','buffer','container','coordinate_convention',
                'memories','objective','placed_objects','units'}, 'SUPPORTED_MODEL_STATE_FIELDS', path)
    checks.equal(model['buffer'], {'capacity': 3, 'end_of_stream': False,
                 'pending': [{**x, 'object_id': aliases[x['object_id']]} for x in pending]}, 'MODEL_BUFFER', path)
    checks.equal(model['container'], {k: s['container'][k] for k in ('length_mm','width_mm','max_height_mm','max_payload_kg')}, 'MODEL_CONTAINER', path)
    for key, objects in [('available_objects', available), ('placed_objects', placed)]:
        checks.need(len(model[key]) == len(objects), 'MODEL_OBJECT_COUNT', path)
        for pub, obj in zip(model[key], objects):
            checks.need(pub['object_id'] == aliases[obj['object_id']]
                        and all(pub[k] == obj[k] for k in ('dimensions_mm', 'mass_kg', 'stackable')),
                        'MODEL_OBJECT_PAYLOAD', path)
            load = next((x['supported_load_kg'] for x in s['placed_items'] if x['item_id'] == obj['object_id']), 0)
            cap = obj['physical_top_load_limit_kg']
            checks.need(pub['current_top_load_kg'] == load and pub['max_top_load_kg'] == cap
                        and pub['remaining_top_load_kg'] == cap-load
                        and pub['effective_top_permission_kg'] == cap
                        and pub['capacity_utilization'] == load/cap and pub['utilization_status'] == 'APPLICABLE', 'MODEL_AREA_LEDGER', path)
            if key == 'placed_objects':
                checks.need(pub['pose'] == obj['pose'] and pub['oriented_size_mm'] == obj['oriented_size_mm']
                            and pub['support_fractions'] == []
                            and pub['centroid_mm'] == [obj['pose']['x_mm'],obj['pose']['y_mm'],obj['pose']['z_base_mm']+obj['oriented_size_mm'][2]/2], 'MODEL_PLACED_GEOMETRY', path)


def _validate_saved(docs, raws, checks):
    """Pure semantic checker. Never generates a result envelope or writes files.

    Internal seam permits tests to reach semantics after resealing copies. The
    public validator has no switch to bypass its immutable byte trust anchors.
    """
    admission = docs[Q + '/next_stage_admission.json']
    checks.need(admission['version'] == 'jm_d2b_scoped_engineering_v1' and admission['status'] == 'CONDITIONAL'
                and admission['execution_admission'] == 'NOT_READY' and admission['real_calls_authorized'] == 0,
                'D2A_QA_SCOPE', Q + '/next_stage_admission.json')
    for name in ('input_manifest.json','input_manifest_sequence2.json'):
        saved_scope = docs[A + '/' + name]
        checks.need(saved_scope['target_stage'] == '000010.json' and saved_scope['phase'] == 'DECISION_READY'
                    and saved_scope['prior_commit_stage'] == '000007.json' and saved_scope['stop_stage_inclusive'] == 10,
                    'D2A_SAVED_SCOPE', A + '/' + name)
    checks.need(docs[C + '/handoff.json']['frozen_parent'] == B + '/handoff.json'
                and docs[C + '/handoff.json']['freeze_identity'] == docs[B + '/handoff.json']['final_plan_identity'],
                'C1_B2_HANDOFF_BINDING', C + '/handoff.json')
    checks.equal(docs[D + '/handoff.json']['selected_pair'],
                 {'A':PAIR['A'][0], 'B':PAIR['B'][0], 'point_id':TARGET['point_id'], 'superset':'A'},
                 'D1_HANDOFF_PAIR', D + '/handoff.json')
    # Only listed bytes are examined even when a historical manifest lists suffixes.
    refs = {p: {'sha256': sha(raw), 'bytes': len(raw)} for p, raw in raws.items()}
    for base in (B, C, D, A, Q, 'semantic_pallet_planner/outputs/JEV_JM_DESC_D1_QA_20261116_01'):
        manifest_path = base + '/delivery_manifest.json'
        for row in docs[manifest_path]['files']:
            if row['path'] in refs and '/src/' not in row['path'] and not row['path'].endswith('/README.md'):
                checks.need(row['sha256'] == refs[row['path']]['sha256'], 'HISTORICAL_MANIFEST_BYTES', manifest_path, '/files')
    act = docs[R + '/activation.json']; ex = act['execution']; task = ex['task']; config = ex['config']
    checks.sealed(act, R + '/activation.json'); checks.sealed(ex, R + '/activation.json', '/execution')
    checks.need(ex['version'] == 'jev_jm_v13_execution_v1' and ex['kind'] == 'BASELINE' and ex['start'] is None
                and ex['forced_label'] is None and config['version'] == 'jev_packaging_jm_no_memory_v13'
                and config['runtime_identity']['task_identity'] == digest(task)
                and config['runtime_identity']['monitor_identity'] == digest(config['stability_monitor']),
                'HISTORICAL_EXECUTION_CONFIG_BINDING', R + '/activation.json')
    source = docs[B + '/source_manifest.json']
    checks.need(ex['identity']['source'] == digest(source) and len(source) == 505,
                'HISTORICAL_SOURCE_DECLARATION', B + '/source_manifest.json')
    checks.equal(ex['identity'], docs[B + '/source_identity.json']['runtime_identity'], 'HISTORICAL_IDENTITY_BINDING', R + '/activation.json')
    checks.need(ex['identity']['source'] != checks.current_source_digest, 'HISTORICAL_CURRENT_SEPARATION', R + '/activation.json')
    raw_task = docs[TASK]
    assignment = docs[B + '/materials/training_plan.json']['assignments'][0]
    checks.need(assignment['task_ref']['path'] == TASK and assignment['task_id'] == task['task_id']
                and assignment['job_id'] == ex['job_id'] and assignment['arrival_digest'] == digest(task['items'])
                and assignment['data_identity'] == config['runtime_identity']['data_identity'], 'TRAINING_ASSIGNMENT_IDENTITY', TASK)
    checks.need(assignment['task_ref']['sha256'] == refs[TASK]['sha256'] and task['frozen_task_digest'] == digest(raw_task)
                and assignment['runtime_task_digest'] == digest(task), 'RAW_RUNTIME_TASK_IDENTITIES', TASK)
    checks.need(task['instruction_text'] == 'Packaging/load protocol v1: use current geometry, mass, support eligibility and capacity only.'
                and task['reference_policy'] == {'version':'jev_packaging_load_dataset_v1','rules':[]}, 'RUNTIME_POLICY_SCOPE', TASK)
    checks.need(len(raw_task['items']) == len(task['items']) == 19 and len(task['arrival_order']) == 19
                and len(set(task['arrival_order'])) == 19, 'TASK_COUNTS', TASK)
    excluded = {'attributes', 'frozen_task_digest', 'instruction_text', 'items', 'reference_policy'}
    checks.equal({k:v for k,v in task.items() if k not in excluded}, {k:v for k,v in raw_task.items() if k not in excluded}, 'RAW_RUNTIME_UNCHANGED_FIELDS', TASK)
    keys = ('item_id','dimensions_mm','mass_kg','stackable','top_load_limit_kg_synthetic','fragile','weight_class')
    for old, new in zip(raw_task['items'], task['items']):
        checks.equal(new, {**{k: old[k] for k in keys}, 'product_category': 'general'}, 'RUNTIME_ITEM_PROJECTION', TASK)
        attr = {'object_id': new['item_id'], 'cargo_category':'general', 'packaging':{'reinforced':False},
                'labels':{'no_top_load':not new['stackable'], 'max_top_load_kg':new['top_load_limit_kg_synthetic']},
                'physical_top_load_limit_kg':new['top_load_limit_kg_synthetic']}
        checks.equal(task['attributes'][new['item_id']], attr, 'RUNTIME_ATTRIBUTE_PROJECTION', TASK)
    checks.need(set(task['attributes']) == {x['item_id'] for x in task['items']}
                and set(task['arrival_order']) == set(task['attributes']), 'TASK_ITEM_IDENTITIES', TASK)
    stages = [docs[STAGE(i)] for i in range(1,11)]
    # (phase, cursor, decision count, completed event prefix length), fixed by
    # the original 1..10 journal. Equal adjacent READY prefixes are not arrivals.
    progress = [('READY',1,0,1), ('READY',2,0,2), ('READY',3,0,3),
                ('DECISION_READY',3,0,3), ('SELECTED',3,0,3), ('MONITORED',3,0,3),
                ('COMMITTED',3,0,3), ('READY',3,1,4), ('READY',4,1,5),
                ('DECISION_READY',4,1,5)]
    previous = act
    for i, (row, (phase, cursor, decision, event_count)) in enumerate(zip(stages, progress), 1):
        path = STAGE(i); cp = row['checkpoint']
        checks.schema('jm_v13_journal', row, path)
        checks.schema('checkpoint_v13', cp, path, '/checkpoint')
        checks.sealed(row, path); checks.sealed(cp, path, '/checkpoint')
        checks.need(row['sequence'] == i and cp['phase'] == phase, 'STAGE_ORDER_PHASE', path)
        checks.need(row['previous_digest'] == digest(previous), 'COMPLETE_PREDECESSOR_DIGEST', path)
        checks.need(row['execution_digest'] == digest(ex), 'STAGE_EXECUTION_IDENTITY', path)
        checks.need(cp['cursor'] == cursor, 'FIXED_STAGE_CURSOR', path, '/checkpoint/cursor')
        checks.need(cp['decision'] == decision, 'FIXED_STAGE_DECISION', path, '/checkpoint/decision')
        checks.need(len(cp['events']) == event_count, 'FIXED_STAGE_EVENT_PREFIX_LENGTH', path, '/checkpoint/events')
        pending = cp['pending_event']
        if phase == 'READY':
            valid_pending = pending is None
        else:
            valid_pending = (pending is not None
                and pending['decision_id'] == ex['job_id'] + f'_D{decision:04d}'
                and pending['event'] == ('PLACE' if phase == 'COMMITTED' else 'STOP')
                and (pending['selection'] is not None) == (phase != 'DECISION_READY')
                and (pending['monitor'] is not None) == (phase in ('MONITORED','COMMITTED'))
                and (pending['proposed_action'] is not None) == (phase != 'DECISION_READY')
                and (pending['action'] is not None) == (phase == 'COMMITTED'))
        checks.need(valid_pending, 'FIXED_STAGE_PENDING_RULE', path, '/checkpoint/pending_event')
        checks.need(cp['task_digest'] == digest(task) and cp['config_digest'] == digest(config)
                    and cp['runtime_identity'] == config['runtime_identity'] and cp['job_id'] == ex['job_id']
                    and cp['method'] == 'jev_no_memory' and cp['reason'] is None,
                    'CHECKPOINT_TASK_CONFIG_IDENTITY', path)
        _validate_state(cp['state'], task, cp['cursor'], checks, path)
        previous = row
    cp = stages[-1]['checkpoint']; event = cp['pending_event']; state = cp['state']
    checks.need(event['decision_id'] == TARGET['decision_id'] and cp['cursor'] == 4 and cp['decision'] == 1
                and state['placed_count'] == 1 and [x['item']['item_id'] for x in state['pending_items']] == ['item_01','item_02','item_04'],
                'FIXED_DECISION_READY_TARGET', STAGE(10))
    checks.need(event['event'] == 'STOP' and event['route'] == 'CHOICE_REQUIRED'
                and event['reason'] is None and event['error'] is None, 'TARGET_DECISION_ROUTE', STAGE(10))
    checks.need(event['selection'] is None and event['monitor'] is None and event['action'] is None
                and event['proposed_action'] is None, 'UNSELECTED_TARGET', STAGE(10))
    checks.equal(event['before'], state, 'TARGET_STATE_BEFORE', STAGE(10))
    checks.equal(event['after'], state, 'TARGET_STATE_AFTER', STAGE(10))
    monitored = stages[5]['checkpoint']['pending_event']; commit = stages[6]['checkpoint']['pending_event']
    chosen = _validate_monitor(monitored, ex, checks, STAGE(6))
    checks.equal(commit['monitor'], monitored['monitor'], 'COMMIT_MONITOR_RETAINED', STAGE(7))
    checks.need(commit['event'] == 'PLACE' and commit['action'] == commit['proposed_action'] == monitored['proposed_action']
                and commit['action']['candidate_id'] == chosen['candidate_id'], 'EXACT_PLACE_COMMIT', STAGE(7))
    checks.equal(commit['before'], monitored['before'], 'COMMIT_BEFORE', STAGE(7))
    checks.equal(stages[6]['checkpoint']['state'], commit['after'], 'COMMIT_AFTER_STATE', STAGE(7))
    checks.need(commit['before']['placed_count'] == 0 and commit['after']['placed_count'] == 1, 'PREFIX_COMMIT_COUNTS', STAGE(7))
    saved = commit['after']['placed_items'][0]
    checks.need(saved['item_id'] == chosen['pick_item_id'] == 'item_03' and saved['pose'] == chosen['pose']
                and saved['oriented_size_mm'] == chosen['oriented_size_mm'], 'COMMITTED_GEOMETRY', STAGE(7))
    _validate_public(monitored, ex, checks, STAGE(6))
    for n in (4,5,6):
        saved_cp = stages[n-1]['checkpoint']; pe = saved_cp['pending_event']
        checks.equal(saved_cp['state'], stages[2]['checkpoint']['state'], 'PRECOMMIT_STATE_CONTINUITY', STAGE(n))
        checks.equal(pe['before'], saved_cp['state'], 'PRECOMMIT_EVENT_BEFORE', STAGE(n))
        checks.equal(pe['after'], saved_cp['state'], 'PRECOMMIT_EVENT_AFTER', STAGE(n))
        for key in ('bundle','context','observation','decision_id'):
            checks.equal(pe[key], monitored[key], 'PRECOMMIT_PUBLIC_RETAINED_' + key, STAGE(n))
    selected_event = stages[4]['checkpoint']['pending_event']
    checks.equal(selected_event['selection'], monitored['selection'], 'SELECTION_RETAINED', STAGE(6))
    checks.equal(selected_event['proposed_action'], monitored['proposed_action'], 'SELECTED_ACTION_RETAINED', STAGE(6))
    checks.need(selected_event['monitor'] is None and stages[3]['checkpoint']['pending_event']['selection'] is None
                and stages[3]['checkpoint']['pending_event']['monitor'] is None, 'PREFIX_SELECTION_PHASES', STAGE(6))
    for key in ('bundle','context','observation','selection','decision_id'):
        checks.equal(commit[key], monitored[key], 'COMMIT_PUBLIC_RETAINED_' + key, STAGE(7))
    checks.equal(stages[7]['checkpoint']['state'], commit['after'], 'COMMITTED_TO_READY', STAGE(8))
    checks.equal(stages[8]['checkpoint']['state'], state, 'READY_TO_TARGET_STATE', STAGE(10))
    checks.equal(state['placed_items'], commit['after']['placed_items'], 'PLACED_LEDGER_PRESERVED', STAGE(10))
    for n in (8,9,10):
        checks.need(stages[n-1]['checkpoint']['pending_event'] is None if n != 10 else True, 'READY_PENDING_EMPTY', STAGE(n))
        retained = [x for x in stages[n-1]['checkpoint']['events'] if x.get('decision_id') == commit['decision_id']]
        keys = ('decision_id','event','before','after','action','proposed_action','monitor','selection','bundle','context','observation')
        checks.need(len(retained) == 1 and all(retained[0][k] == commit[k] for k in keys), 'COMMITTED_EVENT_RETAINED', STAGE(n))
    # Event lists preserve every receive/commit and exact before/after continuity.
    events = cp['events']
    checks.need(len(events) == 5 and [x['event'] for x in events] == ['WAIT_RECEIVE']*3 + ['PLACE','WAIT_RECEIVE'], 'SAVED_EVENT_SEQUENCE', STAGE(10))
    for n, row in enumerate(stages, 1):
        own_events = row['checkpoint']['events']
        checks.equal(own_events, events[:len(own_events)], 'SAVED_EVENT_LIST_PREFIX', STAGE(n))
    for n, row in enumerate(stages, 1):
        saved_cp = row['checkpoint']
        expected_state = (saved_cp['pending_event']['after'] if saved_cp['phase'] == 'COMMITTED'
                          else saved_cp['events'][-1]['after'])
        checks.equal(saved_cp['state'], expected_state, 'CHECKPOINT_EVENT_STATE_CONTINUITY', STAGE(n))
    checks.schema('checkpoint_v13', act['initial_checkpoint'], R + '/activation.json', '/initial_checkpoint')
    running = act['initial_checkpoint']['state']
    checks.sealed(act['initial_checkpoint'], R + '/activation.json', '/initial_checkpoint')
    _validate_state(running, task, 0, checks, R + '/activation.json')
    for e in events:
        checks.equal(e['before'], running, 'SAVED_EVENT_STATE_CHAIN', STAGE(10), '/checkpoint/events')
        if e['event'] == 'WAIT_RECEIVE':
            before, after = e['before'], e['after']
            unchanged = ('container','buffer_capacity','end_of_stream','placed_count','placed_items')
            checks.equal({k:before[k] for k in unchanged}, {k:after[k] for k in unchanged}, 'RECEIVE_PRESERVES_PLACED_LEDGER', STAGE(10))
            checks.need(after['arrival_count'] == before['arrival_count'] + 1
                        and after['event_index'] == before['event_index'] + 1
                        and after['pending_items'][:-1] == before['pending_items'], 'SAVED_RECEIVE_CONTINUITY', STAGE(10))
        running = e['after']
    checks.equal(running, state, 'EVENT_CHAIN_TO_TARGET', STAGE(10))
    _validate_public(event, ex, checks, STAGE(10))
    pool = docs[C + '/public/baseline_1/D0001/pool.json']
    checks.equal(pool, event['bundle']['selectable_candidates'], 'FULL_POOL_EXACT_OBJECTS', STAGE(10))
    checks.need(len(pool) == 48 and len(event['context']['display_mapping']) == 48, 'POOL_MAPPING_48', STAGE(10))
    ctxpath = R + '/ledger/contexts/' + TARGET['decision_id'] + '.json'
    checks.equal(docs[ctxpath], event['context'], 'SAVED_CONTEXT_EXACT', ctxpath)
    public = docs[C + '/public/baseline_1/D0001/prefix.json']
    def public_item(x):
        return {'item_id':x['item_id'], 'mass_kg':x['mass_kg'], 'max_top_load_kg':x['top_load_limit_kg_synthetic'],
                'size_mm':[x['dimensions_mm'][k] for k in ('length','width','height')], 'stackable':x['stackable']}
    expected_public = {'container':{k:state['container'][k] for k in ('length_mm','width_mm','max_height_mm','max_payload_kg')},
                       'buffer':[public_item(x['item']) for x in state['pending_items']],
                       'placed_objects':[{**public_item(x), 'pose':x['pose'], 'oriented_size_mm':x['oriented_size_mm'],
                                          'area_current_top_load_kg':x['supported_load_kg'],
                                          'area_remaining_top_load_kg':x['top_load_limit_kg_synthetic']-x['supported_load_kg']} for x in state['placed_items']]}
    checks.equal(public, expected_public, 'COMPLETE_PUBLIC_PROJECTION', C + '/public/baseline_1/D0001/prefix.json')
    selected = docs[D + '/selected_pair.json']; fixed_pair = {}
    checks.need(selected['pair']['point_id'] == TARGET['point_id'] and selected['geometric_superset'] == 'A', 'D1_FIXED_PAIR', D + '/selected_pair.json')
    exact_pool = strict_load(raws[C + '/public/baseline_1/D0001/pool.json'], exact=True)
    for role, (cid, label, x, y) in PAIR.items():
        candidate = next(v for v in pool if v['candidate_id'] == cid)
        exact = next(v for v in exact_pool if v['candidate_id'] == cid)
        desired = {'x_mm':Decimal(x),'y_mm':Decimal(y),'z_base_mm':Decimal(0),'yaw_deg':Decimal(0)}
        checks.need(exact['pose'] == desired and exact['oriented_size_mm'] == [600,395,320]
                    and exact['pick_item_id'] == 'item_02' and event['context']['display_mapping'][label]['candidate_id'] == cid,
                    'FIXED_EXACT_ACTION_' + role, C + '/public/baseline_1/D0001/pool.json')
        d1 = selected['selected_candidates'][role]
        checks.need(d1['candidate_id'] == cid and d1['pick_item_id'] == 'item_02'
                    and {k:Decimal(v) for k,v in d1['pose'].items()} == desired
                    and [Decimal(v) for v in d1['oriented_size_mm']] == [600,395,320], 'D1_ACTION_BINDING_' + role, D + '/selected_pair.json')
        fixed_pair[role] = {'candidate_id':cid, 'historical_alias':label, 'candidate_digest':digest(candidate),
                            'pick_item_id':'item_02', 'pose_mm':{k:format(v, 'f') for k,v in desired.items()},
                            'oriented_size_mm':['600','395','320']}
    return {'historical_identity':ex['identity'], 'fixed_pair':fixed_pair,
            'observed_prefix':{'cursor':4,'arrived_ids':state['arrived_ids'], 'pending_ids':['item_01','item_02','item_04'],
                               'placed_ids':['item_03'], 'pool_count':48, 'mapping_count':48},
            'saved_bindings':{k:digest(v) for k,v in {'activation':act,'execution':ex,'raw_task':raw_task,'runtime_task':task,
                 'config':config,'target_record':stages[-1],'state':state,'observation':event['observation'],'bundle':event['bundle'],
                 'context':event['context'],'public_projection':public,'inherited_monitor_result':monitored['monitor']['result'],
                 'pair':selected}.items()}}


def _require_input_utf8(value, input_path, pointer):
    try:
        value.encode('utf-8')
    except UnicodeEncodeError as exc:
        raise ArchiveRejected('INPUT_INVALID_UNICODE', input_path, pointer) from exc


def _noncanonical_pointer(value, pointer='', *, input_path='<input>'):
    """Locate unsupported JSON values without normalizing or inventing a digest."""
    if type(value) is float and not math.isfinite(value):
        return pointer
    if type(value) is dict:
        if any(type(key) is not str for key in value):
            return pointer
        for key in value:
            # An unencodable key cannot appear in a safe JSON Pointer. Locate
            # its containing object rather than inventing an escaped key name.
            _require_input_utf8(key, input_path, pointer)
        for key in sorted(value):
            escaped = key.replace('~', '~0').replace('/', '~1')
            bad = _noncanonical_pointer(value[key], pointer + '/' + escaped, input_path=input_path)
            if bad is not None:
                return bad
    elif type(value) is list:
        for index, child in enumerate(value):
            bad = _noncanonical_pointer(child, pointer + '/' + str(index), input_path=input_path)
            if bad is not None:
                return bad
    elif type(value) is str:
        _require_input_utf8(value, input_path, pointer)
    elif type(value) not in (int, float, bool, type(None)):
        return pointer
    return None


def _result_frame(identity, checks):
    return {'version':JM_ARCHIVE_RESULT_V2, 'status':'REJECTED', 'target':copy.deepcopy(TARGET),
            'input_digest':None, 'input_digest_status':'UNAVAILABLE',
            'current_validator_identity':identity, 'historical_identity':None,
            'historical_dependencies':'SAVED_DECLARATION_ONLY', 'checks':checks, 'failure':None}


def validate_archive(root, request, *, input_path='<input>'):
    """Return (sealed validation result, sealed evidence or None); never write.

    A rejection has a stable code and evidence location. No old start validator,
    checkpoint importer, physical checker or monitor is invoked by this module.
    """
    checks = Checks(); identity = current_identity(); facts = None
    result = _result_frame(identity, checks.rows)
    try:
        try:
            pointer = _noncanonical_pointer(request, input_path=input_path)
            if pointer is not None:
                raise ArchiveRejected('INPUT_NOT_CANONICAL', input_path, pointer)
            try:
                result['input_digest'] = digest(request)
            except JevSelectError as exc:
                raise ArchiveRejected('INPUT_NOT_CANONICAL', input_path) from exc
            result['input_digest_status'] = 'CANONICAL'
            checks.schema(JM_ARCHIVE_INPUT, request, input_path)
        except RecursionError as exc:
            raise ArchiveRejected('INPUT_NESTING_TOO_DEEP', input_path) from exc
        except UnicodeError as exc:
            raise ArchiveRejected('INPUT_INVALID_UNICODE', input_path) from exc
        checks.equal(request['current_validator_identity'], identity, 'CURRENT_VALIDATOR_IDENTITY', input_path, '/current_validator_identity')
        checks.current_source_digest = identity['source_digest']
        docs, raws = load_originals(root, request, checks)
        facts = _validate_saved(docs, raws, checks)
        result.update(status='VALID', historical_identity=facts['historical_identity'])
    except ArchiveRejected as exc:
        result['failure'] = exc.failure
    except (KeyError, TypeError, ValueError, StopIteration, IndexError) as exc:
        result['failure'] = {'code':'UNSUPPORTED_SAVED_REPRESENTATION_' + type(exc).__name__,
                             'path':checks.path, 'pointer':checks.pointer}
    seal(result); validate_schema(JM_ARCHIVE_RESULT_V2, result)
    if result['status'] != 'VALID':
        return result, None
    envelope = {'version':JM_ARCHIVE_ENVELOPE,'classification':'NON_EXECUTABLE',
                'purpose':'SAVED_PREFIX_EVIDENCE_ONLY','execution_admission':'NOT_READY',
                'target':copy.deepcopy(TARGET),'historical_dependencies':'SAVED_DECLARATION_ONLY',
                'current_validator_identity':identity,'validation_result_digest':digest(result),
                'evidence':copy.deepcopy(request['evidence']), **copy.deepcopy(facts)}
    seal(envelope); validate_schema(JM_ARCHIVE_ENVELOPE, envelope)
    return result, envelope


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', default='.')
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument('--prepare-input', action='store_true')
    group.add_argument('--input', type=Path)
    args = parser.parse_args()
    if args.prepare_input:
        print(json.dumps(prepare_input(args.root), ensure_ascii=False, indent=2)); return 0
    try:
        request = strict_load(args.input.read_bytes())
    except (OSError, ValueError, RecursionError) as exc:
        result = _result_frame(current_identity(), [])
        code = 'INPUT_NESTING_TOO_DEEP' if isinstance(exc, RecursionError) else 'INVALID_INPUT_JSON_OR_READ'
        result['failure'] = {'code':code,'path':str(args.input),'pointer':''}
        seal(result); validate_schema(JM_ARCHIVE_RESULT_V2, result)
        envelope = None
    else:
        result, envelope = validate_archive(args.root, request, input_path=str(args.input))
    print(json.dumps({'validation_result':result, 'evidence_envelope':envelope}, ensure_ascii=False, indent=2))
    return 0 if envelope is not None else 1


if __name__ == '__main__':
    raise SystemExit(main())

"""Fixed P01 offline pair construction and read-only validation.

No engine, legacy start, selector, transport or numerical kernel imports. Saved
public objects are copied, never regenerated. These are sealed audit materials,
not checkpoints or production forced selections. All APIs are read-only.
"""
from __future__ import annotations

import argparse
import copy
from importlib.metadata import version
import json
from pathlib import Path

from . import packaging_archive_prefix as archive
from .contracts import canonical, digest, validate_schema, schema_validator
from .packaging_versions import (JM_PAIR_INPUT, JM_PAIR_INPUT_V2, JM_PAIR_MATERIAL,
                                JM_PAIR_RESULT, JM_PAIR_SCHEMAS)

PACKAGE = Path(__file__).parent
POLICY = PACKAGE / 'configs/jm_offline_pair_v1.json'
REBIND_PATHS = ('/observation/request_id', '/context/local_binding/request_id',
                '/context/local_binding/job_id', '/context/local_binding/decision_id')


def policy():
    value = archive.strict_load(POLICY.read_bytes())
    expected = {'version':'jm_offline_pair_policy_v1', 'point_id':archive.TARGET['point_id'],
                'stage':10, 'pair':{k:v[0] for k,v in archive.PAIR.items()},
                'rebind_paths':list(REBIND_PATHS), 'classification':'NON_EXECUTABLE',
                'real_calls_authorized':0}
    if value != expected:
        raise archive.ArchiveRejected('CONSTRUCTOR_POLICY', str(POLICY))
    return value


def current_identity():
    """Freeze actual source bytes and metadata without importing runtime code.

    The broad source inventory also records physical/strategy/monitor source and
    config bytes. It is an offline fingerprint, NOT an execution environment or
    a claim that solver binaries were reproduced or assessed.
    """
    root = Path(__file__).resolve().parents[4]
    package = PACKAGE.parent
    paths = {p.relative_to(root).as_posix() for p in package.rglob('*')
             if p.is_file() and p.suffix in ('.py', '.json')
             and not {'tests', '__pycache__'}.intersection(p.relative_to(package).parts)}
    paths.update(archive.source_paths())
    paths.add((PACKAGE / 'tests/test_offline_pair.py').relative_to(root).as_posix())
    # Include the non-code upstream provenance referenced by the v3 algorithm.
    paths.update(p.relative_to(root).as_posix() for p in (PACKAGE / 'stability').rglob('*')
                 if p.is_file() and (p.suffix in ('.md', '.patch') or p.name == 'LICENSE'))
    rows = []
    for path in sorted(paths):
        raw = (root / path).read_bytes()
        rows.append({'path':path, 'sha256':archive.sha(raw), 'bytes':len(raw)})
    validator = archive.current_identity()
    return {'role':'OFFLINE_PAIR_CONSTRUCTOR_ONLY', 'source_files':rows,
            'source_digest':digest(rows), 'policy_digest':archive.sha(POLICY.read_bytes()),
            'validator_identity_digest':digest(validator),
            'environment':{**validator['environment'],
                           'numpy_metadata':version('numpy'), 'scipy_metadata':version('scipy')},
            'runtime_environment_status':'NOT_FROZEN_FOR_EXECUTION'}


def _canonical(value, path):
    try:
        pointer = archive._noncanonical_pointer(value, input_path=path)
        if pointer is not None:
            raise archive.ArchiveRejected('INPUT_NOT_CANONICAL', path, pointer)
        return digest(value)
    except RecursionError as exc:
        raise archive.ArchiveRejected('INPUT_NESTING_TOO_DEEP', path) from exc


def _schema(name, value, path):
    schemas = {**archive.JM_ARCHIVE_PREFIX_SCHEMAS, **JM_PAIR_SCHEMAS}
    errors = sorted(schema_validator(schemas[name]).iter_errors(value),
                    key=lambda error: str(list(error.path)))
    if errors:
        error = errors[0]
        pointer = ''
        for key in error.path:
            pointer = _pointer(pointer, key)
        if error.validator == 'required':
            missing = next(key for key in error.validator_value if key not in error.instance)
            pointer = _pointer(pointer, missing)
        raise archive.ArchiveRejected('SCHEMA_' + name, path, pointer)


def _need(ok, code, path='<input>', pointer=''):
    if not ok:
        raise archive.ArchiveRejected(code, path, pointer)


def _equal(actual, expected, code, path='<input>', pointer=''):
    _need(canonical(actual) == canonical(expected), code, path, pointer)


def _pointer(parent, key):
    return parent + '/' + str(key).replace('~','~0').replace('/','~1')


def _compare(actual, expected, code, path, pointer=''):
    """Compare all leaves, preserving list order, key sets and JSON number forms."""
    if type(expected) is dict and type(actual) is dict:
        _need(set(actual) == set(expected), code, path, pointer)
        return sum(_compare(actual[k], v, code, path, _pointer(pointer, k)) for k,v in expected.items())
    if type(expected) is list and type(actual) is list:
        _need(len(actual) == len(expected), code, path, pointer)
        return sum(_compare(x, y, code, path, _pointer(pointer, i)) for i,(x,y) in enumerate(zip(actual,expected)))
    _equal(actual, expected, code, path, pointer)
    return 1


def _get(value, pointer):
    for key in pointer.strip('/').split('/'):
        value = value[key]
    return value


def _set(value, pointer, replacement):
    keys = pointer.strip('/').split('/')
    for key in keys[:-1]:
        value = value[key]
    value[keys[-1]] = replacement


def _role_document(value, name, path, *, sealed=False):
    _need(type(value) is dict, 'INPUT_OBJECT_REQUIRED', path)
    _canonical(value, path)
    _need('version' in value, 'INPUT_REQUIRED', path, '/version')
    _equal(value['version'], name, 'INPUT_VERSION', path, '/version')
    _schema(name, value, path)
    if sealed:
        _equal(value['record_digest'], digest({k:v for k,v in value.items() if k != 'record_digest'}),
               'RECORD_SEAL', path, '/record_digest')


def _prepare_input(archive_input, validation_result, evidence_envelope, paths):
    ap, rp, ep = paths
    # Versions are selected by fixed roles, never by caller-supplied dispatch.
    _role_document(archive_input, archive.JM_ARCHIVE_INPUT, ap)
    _role_document(validation_result, archive.JM_ARCHIVE_RESULT_V2, rp, sealed=True)
    _role_document(evidence_envelope, archive.JM_ARCHIVE_ENVELOPE, ep, sealed=True)
    _need(validation_result['status'] == 'VALID', 'ARCHIVE_NOT_VALID', rp, '/status')
    _equal(validation_result['input_digest'], digest(archive_input), 'ARCHIVE_INPUT_BINDING', rp, '/input_digest')
    _equal(evidence_envelope['validation_result_digest'], digest(validation_result),
           'ARCHIVE_RESULT_BINDING', ep, '/validation_result_digest')
    _equal(archive_input['current_validator_identity'], archive.current_identity(),
           'CURRENT_VALIDATOR_IDENTITY', ap, '/current_validator_identity')
    for value, path in ((validation_result, rp), (evidence_envelope, ep)):
        for key in ('target', 'current_validator_identity'):
            _equal(value[key], archive_input[key], 'ARCHIVE_' + key.upper() + '_BINDING', path, '/' + key)
    _equal(evidence_envelope['evidence'], archive_input['evidence'], 'ARCHIVE_EVIDENCE_BINDING', ep, '/evidence')
    _equal(evidence_envelope['historical_identity'], validation_result['historical_identity'],
           'ARCHIVE_HISTORICAL_BINDING', ep, '/historical_identity')
    rows = validation_result['checks']
    _need(len(rows) >= 2, 'ARCHIVE_DIAGNOSTIC_BINDING', rp, '/checks')
    location = rows[0]['path']
    for index, (check, pointer) in enumerate((('SCHEMA_' + archive.JM_ARCHIVE_INPUT, ''),
                                            ('CURRENT_VALIDATOR_IDENTITY', '/current_validator_identity'))):
        for key, expected in (('check', check), ('path', location), ('pointer', pointer)):
            _equal(rows[index][key], expected, 'ARCHIVE_DIAGNOSTIC_BINDING', rp, f'/checks/{index}/{key}')
    value = {'version':JM_PAIR_INPUT_V2, 'archive_input':copy.deepcopy(archive_input),
             'validation_input_path':location,
             'validation_result_digest':digest(validation_result),
             'evidence_envelope_digest':digest(evidence_envelope),
             'constructor_identity':current_identity()}
    validate_schema(JM_PAIR_INPUT_V2, value)
    return value


def prepare_input(archive_input=None, validation_result=None, evidence_envelope=None, *, input_directory=None):
    """Return a v2 construction input OR a sealed REJECTED pair result.

    File roles and accepted versions are fixed. input_directory only locates
    diagnostics; this API does not read it. The archive input has no record seal
    in its existing protocol; result and envelope seals are mandatory.

    The exact D2B diagnostic input path participates in both receipt digests. It
    is replayed as a diagnostic only, never opened as evidence. construct_pair
    independently reruns all D2B byte/identity/semantic gates before comparing
    the COMPLETE sealed result and envelope digests. No historical seal changes.
    """
    names = ('archive_input.json', 'validation_result.json', 'start_evidence.json')
    paths = [str(Path(input_directory) / name) if input_directory is not None else name for name in names]
    try:
        return _prepare_input(archive_input, validation_result, evidence_envelope, paths)
    except archive.ArchiveRejected as exc:
        return _rejected(exc.failure)


def _load(root, request):
    _need(type(request) is dict, 'INPUT_OBJECT_REQUIRED')
    name = request.get('version')
    _need(name in (JM_PAIR_INPUT, JM_PAIR_INPUT_V2), 'INPUT_VERSION', pointer='/version')
    _schema(name, request, '<input>')
    policy()
    _equal(request['constructor_identity'], current_identity(), 'CONSTRUCTOR_IDENTITY',
           pointer='/constructor_identity')
    # v1 keeps its original API-only <input> diagnostic contract. v2 carries
    # the path from the sealed D2B success checks, preserving API and CLI seals.
    result, envelope = archive.validate_archive(root, request['archive_input'],
                                               input_path=request.get('validation_input_path', '<input>'))
    if envelope is None:
        raise archive.ArchiveRejected('D2B_' + result['failure']['code'],
                                      result['failure']['path'], result['failure']['pointer'])
    _equal(request['validation_result_digest'], digest(result), 'VALIDATION_RECEIPT_IDENTITY',
           pointer='/validation_result_digest')
    _equal(request['evidence_envelope_digest'], digest(envelope), 'EVIDENCE_RECEIPT_IDENTITY',
           pointer='/evidence_envelope_digest')
    # The second pinned read is deliberate: any change since the semantic check
    # is refused; no unverified root file or terminal checkpoint is read.
    docs, _ = archive.load_originals(root, request['archive_input'], archive.Checks())
    return docs, result, envelope


def _ref(request, path, pointer='', value=None):
    ref = copy.deepcopy(next(x for x in request['archive_input']['evidence'] if x['path'] == path))
    ref.update(pointer=pointer, value_digest=digest(value))
    return ref


def _build(request, docs, result, envelope):
    cp = docs[archive.STAGE(10)]['checkpoint']; event = cp['pending_event']
    ex = docs[archive.R + '/activation.json']['execution']
    origin = {k:copy.deepcopy(event[k]) for k in ('observation','bundle','context')}
    pair_id = 'JM_OFFLINE_P01_' + digest(request)[:24]
    materials = {}
    for role, (candidate_id, label, _, _) in archive.PAIR.items():
        job_id = pair_id + '_' + role
        ids = {'job_id':job_id, 'request_id':job_id + '_Q0000', 'decision_id':job_id + '_D0000'}
        public = copy.deepcopy(origin)
        values = [ids['request_id'], ids['request_id'], ids['job_id'], ids['decision_id']]
        changes = []
        for pointer, value in zip(REBIND_PATHS, values):
            changes.append({'pointer':pointer, 'before':_get(public,pointer), 'after':value})
            _set(public, pointer, value)
        restored = copy.deepcopy(public)
        for pointer in REBIND_PATHS:
            _set(restored, pointer, _get(origin,pointer))
        leaf_count = _compare(restored, origin, 'PUBLIC_REBIND_OUTSIDE_WHITELIST', '<build>')
        # In this saved protocol request_id is excluded from observation_digest.
        # Thus no public digest except the enclosing local binding is changed.
        obs = public['observation']; ctx = public['context']
        _equal(obs['observation_digest'], digest({k:v for k,v in obs.items()
               if k not in ('request_id','observation_digest')}), 'REBOUND_OBSERVATION_DIGEST')
        chosen = copy.deepcopy(next(x for x in public['bundle']['selectable_candidates']
                                    if x['candidate_id'] == candidate_id))
        proposed = {k:obs[k] for k in ('request_id','state_hash','observation_digest','instruction_digest')}
        proposed.update(candidate_id=candidate_id, candidate_set_digest=digest(public['bundle']['physical_candidates']))
        material = {
            'version':JM_PAIR_MATERIAL, 'classification':'NON_EXECUTABLE',
            'purpose':'OFFLINE_FORCED_PAIR_MATERIAL_ONLY', 'execution_admission':'NOT_READY',
            'real_calls_authorized':0, 'pair_id':pair_id, 'role':role, 'new_identity':ids,
            'lineage':{'target':copy.deepcopy(archive.TARGET),
                       'historical_identity':copy.deepcopy(envelope['historical_identity']),
                       'historical_dependencies':'SAVED_DECLARATION_ONLY',
                       'current_validator_identity':copy.deepcopy(result['current_validator_identity']),
                       'constructor_identity':copy.deepcopy(request['constructor_identity']),
                       'construction_input_digest':digest(request),
                       'validation_result_digest':digest(result), 'evidence_envelope_digest':digest(envelope),
                       'saved_bindings':copy.deepcopy(envelope['saved_bindings'])},
            'task_bindings':{
                'raw_task':_ref(request,archive.TASK,value=docs[archive.TASK]),
                'runtime_task':_ref(request,archive.R+'/activation.json','/execution/task',ex['task']),
                'frozen_task_digest':ex['task']['frozen_task_digest'],
                'historical_runtime_identity':copy.deepcopy(cp['runtime_identity']),
                'historical_config':_ref(request,archive.R+'/activation.json','/execution/config',ex['config'])},
            'retained':{'state':copy.deepcopy(cp['state']), 'arrival_cursor':cp['cursor'],
                        'historical_decision_index':cp['decision'], **public},
            'inherited_prefix':{
                'status':'SAVED_STABLE_COMMIT_EVIDENCE',
                'monitor_record':_ref(request,archive.STAGE(6),'/checkpoint/pending_event',docs[archive.STAGE(6)]['checkpoint']['pending_event']),
                'commit_record':_ref(request,archive.STAGE(7),'/checkpoint/pending_event',docs[archive.STAGE(7)]['checkpoint']['pending_event']),
                'ready_record':_ref(request,archive.STAGE(8),'/checkpoint/state',docs[archive.STAGE(8)]['checkpoint']['state']),
                'events':_ref(request,archive.STAGE(10),'/checkpoint/events',cp['events']),
                'state_digest':digest(cp['state']),
                'monitor_result_digest':envelope['saved_bindings']['inherited_monitor_result']},
            'first_step':{
                'version':'jm_offline_forced_choice_v1', 'phase':'FORCED_SELECTED_NOT_MONITORED',
                'source':'FIXED_PAIR_FROM_SAVED_POOL', 'selected_candidate_id':candidate_id,
                'selected_display_id':label, 'candidate':chosen, 'candidate_digest':digest(chosen),
                'local_binding_digest':digest(ctx['local_binding']), 'proposed_action':proposed,
                'monitor':None, 'action':None, 'committed':False,
                'model_call_count':0, 'network_attempted':False},
            'preservation_audit':{'rebind_paths':list(REBIND_PATHS), 'changes':changes,
                                  'unchanged_public_leaf_count':leaf_count - len(REBIND_PATHS),
                                  'original_public_digest':digest(origin), 'rebound_public_digest':digest(public),
                                  'historical_local_binding_digest':digest(origin['context']['local_binding']),
                                  'new_local_binding_digest':digest(ctx['local_binding'])}}
        archive.seal(material)
        _schema(JM_PAIR_MATERIAL, material, role)
        materials[role] = material
    return materials


def _receipt(identity):
    return {'version':JM_PAIR_RESULT, 'classification':'NON_EXECUTABLE',
            'status':'REJECTED', 'execution_admission':'NOT_READY', 'real_calls_authorized':0,
            'input_digest':None, 'input_digest_status':'UNAVAILABLE',
            'constructor_identity':identity, 'materials_digests':None, 'failure':None}


def _rejected(failure):
    receipt = _receipt(current_identity())
    receipt['failure'] = failure
    archive.seal(receipt)
    validate_schema(JM_PAIR_RESULT, receipt)
    return receipt


def _process(root, request, supplied=None, *, verify=False):
    receipt = _receipt(current_identity()); materials = None
    try:
        receipt['input_digest'] = _canonical(request, '<input>')
        receipt['input_digest_status'] = 'CANONICAL'
        docs, result, envelope = _load(root, request)
        materials = _build(request, docs, result, envelope)
        if verify:
            _canonical(supplied, '<materials>')
            _need(type(supplied) is dict and set(supplied) == {'A','B'}, 'PAIR_MEMBERS', '<materials>')
            for role, expected in materials.items():
                _schema(JM_PAIR_MATERIAL, supplied[role], role)
                # Compare content BEFORE seal: a resealed mutation must still fail.
                for key, value in expected.items():
                    if key == 'record_digest':
                        continue
                    code = ('PUBLIC_CONTENT_DRIFT' if key == 'retained' else
                            'EXACT_FORCED_CHOICE' if key == 'first_step' else 'MATERIAL_BINDING')
                    _compare(supplied[role][key], value, code, role, '/' + key)
                _equal(supplied[role]['record_digest'], expected['record_digest'], 'MATERIAL_SEAL', role, '/record_digest')
        receipt.update(status='VALID', materials_digests={k:digest(v) for k,v in materials.items()})
    except archive.ArchiveRejected as exc:
        receipt['failure'] = exc.failure; materials = None
    archive.seal(receipt); validate_schema(JM_PAIR_RESULT, receipt)
    return receipt, materials


def construct_pair(root, request):
    return _process(root, request)


def validate_pair(root, request, materials):
    """Recheck saved output against current code and pinned original evidence."""
    return _process(root, request, materials, verify=True)[0]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', default='.')
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument('--prepare', type=Path, help='directory containing fresh D2B receipts')
    group.add_argument('--input', type=Path)
    args = parser.parse_args()
    def read(path):
        try:
            return archive.strict_load(path.read_bytes())
        except (OSError, ValueError, RecursionError) as exc:
            code = 'INPUT_NESTING_TOO_DEEP' if isinstance(exc, RecursionError) else 'INVALID_INPUT_JSON_OR_READ'
            raise archive.ArchiveRejected(code, path) from exc
    try:
        if args.prepare:
            value = prepare_input(*(read(args.prepare / name) for name in
                                  ('archive_input.json', 'validation_result.json', 'start_evidence.json')),
                                  input_directory=args.prepare)
            if value['version'] == JM_PAIR_INPUT_V2:
                print(json.dumps(value, ensure_ascii=False, indent=2)); return 0
            receipt, materials = value, None
        else:
            receipt, materials = construct_pair(args.root, read(args.input))
    except archive.ArchiveRejected as exc:
        receipt, materials = _rejected(exc.failure), None
    print(json.dumps({'construction_result':receipt,'materials':materials}, ensure_ascii=False, indent=2))
    return 0 if materials is not None else 1


if __name__ == '__main__':
    raise SystemExit(main())

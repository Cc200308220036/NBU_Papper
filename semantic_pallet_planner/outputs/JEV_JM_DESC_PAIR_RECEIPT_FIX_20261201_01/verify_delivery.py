"""Scoped offline recheck; writes only this new delivery and temporary negatives.

Run at the repository root with the planner on PYTHONPATH. Never run a historical
delivery builder. No production entry, credentials, monitor, solver or transport.
"""
import ast
import copy
import importlib.util
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile

from semantic_pallet_planner.jev_select import packaging_archive_prefix as a
from semantic_pallet_planner.jev_select import packaging_offline_pair as p
from semantic_pallet_planner.jev_select.contracts import validate_schema, JevSelectError
from semantic_pallet_planner.jev_select.tests.test_offline_pair import preparation_cases

ROOT = Path.cwd()
OUT = Path(__file__).resolve().parent.relative_to(ROOT)
DEV = Path('semantic_pallet_planner/outputs/JEV_JM_DESC_PAIR_START_20261130_01')
QA = Path('semantic_pallet_planner/outputs/JEV_JM_DESC_PAIR_START_QA_20261201_01')
PARENT = Path('semantic_pallet_planner/outputs/JEV_JM_DESC_D2B_QA_20261130_03')
REVIEWED = 'f6dab280bfff6f752da3ef135b623c817155b9a0'
SYNCED = 'f90cdd2411056b71cb098fba34c57dc2a27acbb8'
BASE = 'semantic_pallet_planner/src/semantic_pallet_planner/jev_select/'
CHANGED = {BASE + name for name in ('packaging_offline_pair.py', 'packaging_versions.py',
                                    'tests/test_offline_pair.py')}
NAV = 'docs/03_阶段产出分析/Jev/README.md'


def read(path):
    return a.strict_load(Path(path).read_bytes())


def write(name, value):
    path = OUT / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + '\n')


def git_blob(commit, path):
    return subprocess.check_output(['git', 'show', commit + ':' + path])


def check_rows(rows, commit=None):
    for row in rows:
        path = row['path']
        raw = git_blob(commit, path) if commit and path in CHANGED | {NAV} else Path(path).read_bytes()
        assert len(raw) == row['bytes'] and a.sha(raw) == row['sha256'], path
    return len(rows)


def sealed(value):
    validate_schema(value['version'], value)
    assert value['record_digest'] == a.digest({k:v for k,v in value.items() if k != 'record_digest'})


def cli(module, *options):
    proc = subprocess.run([sys.executable, '-B', '-m', module.__name__, *map(str, options)],
                          capture_output=True, text=True)
    assert proc.stderr == '', proc.stderr
    return proc, json.loads(proc.stdout)


def main():
    assert subprocess.check_output(['git', 'rev-parse', 'HEAD'], text=True).strip() == SYNCED
    protected = read(OUT / 'protected_before.json')['files']
    check_rows(protected)
    manifest_counts = {}
    for name, folder, commit in (('reviewed_delivery', DEV, REVIEWED),
                                  ('parent_QA', PARENT, None), ('pair_QA', QA, None)):
        manifest_counts[name] = check_rows(read(folder / 'delivery_manifest.json')['files'], commit)
    inventory = read(DEV / 'source_identity.json')
    original_identity = inventory['current_constructor_identity']
    check_rows(original_identity['source_files'], REVIEWED)
    check_rows(inventory['current_validator_identity']['source_files'], REVIEWED)
    actual_changes = {row['path'] for row in original_identity['source_files']
                      if a.sha(Path(row['path']).read_bytes()) != row['sha256']}
    assert actual_changes == CHANGED, actual_changes
    assert (p.PACKAGE / 'packaging_archive_prefix.py').read_bytes() == git_blob(SYNCED, BASE+'packaging_archive_prefix.py')
    assert (p.PACKAGE / 'schemas/jm_offline_pair_input_v1.schema.json').read_bytes() == git_blob(SYNCED, BASE+'schemas/jm_offline_pair_input_v1.schema.json')
    visual = 'report/visualization/GP6_EMS_原指令与靠角指令对比_20261123/index.html'
    assert Path(visual).read_bytes() == git_blob(SYNCED, visual)

    # Reuse the independent QA leaf/reference assertions without executing its
    # old-current-identity main routine or modifying its frozen script.
    spec = importlib.util.spec_from_file_location('historical_pair_qa', QA / 'recheck.py')
    assertions = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(assertions)
    archive_input = a.prepare_input(ROOT)
    result, envelope = a.validate_archive(ROOT, archive_input)
    assert result['status'] == 'VALID' and envelope is not None
    docs, raw = a.load_originals(ROOT, archive_input, a.Checks())
    saved_request = read(DEV / 'construction_input.json')
    assertions.inspect_materials({role:read(DEV/f'pair_{role}.json') for role in a.PAIR}, docs, raw,
                                saved_request, read(DEV/'construction_result.json'))
    write('source_identity.json', {'version':'jm_pair_receipt_fix_identity_v1',
          'current_validator_identity':archive_input['current_validator_identity'],
          'current_constructor_identity':p.current_identity(),
          'historical_identity':envelope['historical_identity'],
          'historical_dependencies':'SAVED_DECLARATION_ONLY',
          'runtime_environment_status':'NOT_FROZEN_FOR_EXECUTION'})

    chains = {}
    for name in ('api', 'cli'):
        folder = OUT / name
        folder.mkdir(exist_ok=True)
        write(name+'/archive_input.json', archive_input)
        if name == 'cli':
            proc, payload = cli(a, '--input', folder/'archive_input.json', '--root', '.')
            assert proc.returncode == 0
            chain_result, chain_envelope = payload['validation_result'], payload['evidence_envelope']
        else:
            chain_result, chain_envelope = result, envelope
        for obj in (chain_result, chain_envelope):
            sealed(obj)
        write(name+'/validation_result.json', chain_result)
        write(name+'/start_evidence.json', chain_envelope)
        proc, request = cli(p, '--prepare', folder)
        assert proc.returncode == 0 and request['validation_input_path'] == chain_result['checks'][0]['path']
        assert request == p.prepare_input(archive_input, chain_result, chain_envelope)
        write(name+'/construction_input.json', request)
        proc, built = cli(p, '--input', folder/'construction_input.json', '--root', '.')
        assert proc.returncode == 0
        receipt, materials = built['construction_result'], built['materials']
        sealed(receipt)
        assertions.inspect_materials(materials, docs, raw, request, receipt)
        assert p.validate_pair(ROOT, request, materials) == receipt
        write(name+'/construction_result.json', receipt)
        for role, value in materials.items():
            write(name+'/pair_'+role+'.json', value)
        chains[name] = {'d2b_status':chain_result['status'], 'prepare_exit':0, 'construct_exit':0,
                        'status':receipt['status'], 'validation_input_path':request['validation_input_path'],
                        'validation_result_digest':a.digest(chain_result),
                        'evidence_envelope_digest':a.digest(chain_envelope),
                        'construction_input_digest':a.digest(request),
                        'construction_result_digest':a.digest(receipt),
                        'materials_digests':receipt['materials_digests']}
    assert chains['api']['validation_result_digest'] != chains['cli']['validation_result_digest']

    refusals = []
    # Explicitly repeat the two original QA cases via BOTH public interfaces.
    with tempfile.TemporaryDirectory() as temp:
        folder = Path(temp)
        (folder/'archive_input.json').write_text(a.canonical(archive_input))
        (folder/'start_evidence.json').write_text(a.canonical(envelope))
        for label, value in (('empty_object', {}), ('array', [])):
            (folder/'validation_result.json').write_text(a.canonical(value))
            api_refusal = p.prepare_input(archive_input, value, envelope)
            proc, response = cli(p, '--prepare', folder)
            assert proc.returncode == 1 and response['materials'] is None
            for interface, receipt in (('API', api_refusal), ('CLI', response['construction_result'])):
                sealed(receipt)
                assert receipt['status'] == 'REJECTED' and receipt['materials_digests'] is None
                assert 'archive_input' not in receipt
                assert receipt['failure']['path'].endswith('validation_result.json')
                expected = ('INPUT_REQUIRED', '/version') if label == 'empty_object' else ('INPUT_OBJECT_REQUIRED', '')
                assert (receipt['failure']['code'], receipt['failure']['pointer']) == expected
                write('refusals/'+label+'_'+interface.lower()+'.json', receipt)
                refusals.append({'case':label,'interface':interface,'failure':receipt['failure'],
                                 'receipt_digest':a.digest(receipt),'materials':None})
            assert {path.name for path in folder.iterdir()} == {'archive_input.json','validation_result.json','start_evidence.json'}

    # Static production isolation only; inspect, never import/call production.
    production = p.PACKAGE / 'packaging_jev_v13.py'
    assert production.read_bytes() == git_blob(SYNCED, BASE+'packaging_jev_v13.py')
    func = next(n for n in ast.parse(production.read_text()).body if isinstance(n,ast.FunctionDef) and n.name=='validate_send_permit')
    comparison = next(n for n in ast.walk(func) if isinstance(n,ast.Compare) and isinstance(n.left,ast.Name) and n.left.id=='value')
    declared = comparison.comparators[0]
    keys = [key.value for key in declared.keys]
    permit = {'type':'object','properties':{key:{} for key in keys},'required':keys,'additionalProperties':False}
    permit['properties']['version'] = {'const':declared.values[keys.index('version')].value}
    isolated = []
    for role, material in materials.items():
        for name in ('jm_v13_start','jm_v13_execution','jm_v13_journal','checkpoint_v13','jm_forced_selection_v1'):
            try:
                validate_schema(name,material)
            except JevSelectError:
                isolated.append({'role':role,'contract':name,'status':'REJECTED_STATIC'})
            else:
                raise AssertionError(name)
        assert list(a.Draft202012Validator(permit).iter_errors(material))
        isolated.append({'role':role,'contract':permit['properties']['version']['const'],'status':'REJECTED_STATIC'})
    write('static_production_checks.json',{'version':'jm_pair_receipt_fix_isolation_v1','refusals':isolated,
          'production_source_unchanged':True,'production_entry_calls':0})
    check_rows(protected)
    write('original_integrity.json',{'version':'jm_pair_receipt_fix_integrity_v1',
          'protected_count':len(protected),'original_count':len(raw),'all_bytes_unchanged':True,'files':protected})
    log = (OUT/'tests.log').read_text()
    match = re.search(r'Ran (\d+) tests in ([\d.]+)s',log)
    assert match and log.rstrip().endswith('OK')
    case_count = len(list(preparation_cases(archive_input,result,envelope)))
    write('test_results.json',{'version':'jm_pair_receipt_fix_test_results_v1',
          'tests_run':int(match[1]),'seconds':float(match[2]),'failures':0,'errors':0,
          'prepare_negative_cases_each_interface':case_count,'cli_file_read_cases':6,
          'log':'tests.log','initial_log':'tests_first.log'})
    summary = {'version':'jm_pair_receipt_fix_recheck_v1','synced_head':SYNCED,'reviewed_head':REVIEWED,
               'manifest_rows':manifest_counts,'source_changes':sorted(actual_changes),
               'new_schema':BASE+'schemas/jm_offline_pair_input_v2.schema.json',
               'archived_constructor_sources_verified':len(original_identity['source_files']),
               'current_constructor_sources':len(p.current_identity()['source_files']),
               'archive_checks':len(result['checks']),'fixed_candidates':{k:v[0] for k,v in a.PAIR.items()},
               'candidate_pool_size':48,'chains':chains,'original_negative_cases':refusals,
               'static_isolation_refusals':len(isolated),'protected_bytes_unchanged':len(protected),
               'originals_bytes_unchanged':len(raw),'real_calls_authorized':0,'real_calls':0,
               'execution_admission':'NOT_READY','independent_QA':'PENDING','GP6':'PAUSED'}
    write('recheck_result.json',summary)
    print(json.dumps(summary,ensure_ascii=False,indent=2))


if __name__ == '__main__':
    main()

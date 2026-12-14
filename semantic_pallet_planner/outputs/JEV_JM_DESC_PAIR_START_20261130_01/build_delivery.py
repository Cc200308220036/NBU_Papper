"""Freeze and construct ONLY offline P01 materials; write this delivery only.

Run from NBU_Papper root. Does not invoke any production start, execution,
monitor, physical checker, credentials, transport, replay or pool generator.
"""
import ast
import copy
import json
from pathlib import Path
import subprocess

from semantic_pallet_planner.jev_select import packaging_archive_prefix as a
from semantic_pallet_planner.jev_select import packaging_offline_pair as p
from semantic_pallet_planner.jev_select.contracts import validate_schema, JevSelectError
from semantic_pallet_planner.jev_select.tests.test_offline_pair import INPUT_CASES, MATERIAL_CASES, set_path

ROOT = Path.cwd()
OUT = Path(__file__).resolve().parent.relative_to(Path.cwd().resolve())
PREV = Path('semantic_pallet_planner/outputs/JEV_JM_DESC_D2B_INPUT_FIX_20261130_01')
QA = Path('semantic_pallet_planner/outputs/JEV_JM_DESC_D2B_QA_20261130_03')
REVIEWED = '356fa0911396a2231bd597be9a36eeea349a0428'
SYNCED = '9096e67d4a1240db77e9e677678aef169256b175'


def read(path):
    return a.strict_load(Path(path).read_bytes())


def write(name,value):
    (OUT/name).write_text(json.dumps(value,ensure_ascii=False,indent=2,allow_nan=False)+'\n')


def rows(paths):
    result=[]
    for path in sorted(set(str(x) for x in paths)):
        raw=Path(path).read_bytes()
        result.append({'path':path,'bytes':len(raw),'sha256':a.sha(raw)})
    return result


def main():
    assert subprocess.check_output(['git','rev-parse','HEAD'],text=True).strip()==SYNCED
    # Prior receipts remain historical. Only the two intentional central edits
    # differ from their old source inventory; verify old source via reviewed Git.
    old_identity=read(PREV/'source_identity.json')['current_validator_identity']
    for row in old_identity['source_files']:
        raw=subprocess.check_output(['git','show',REVIEWED+':'+row['path']])
        assert len(raw)==row['bytes'] and a.sha(raw)==row['sha256'],row['path']
    protected_rows=read(PREV/'protected_before.json')['files']+read(QA/'delivery_manifest.json')['files']
    for row in protected_rows:
        raw=Path(row['path']).read_bytes()
        assert len(raw)==row['bytes'] and a.sha(raw)==row['sha256'],row['path']
    protected_paths={r['path'] for r in protected_rows}
    for directory in Path('semantic_pallet_planner/outputs').glob('JEV_JM_DESC_D2B*'):
        protected_paths.update(str(x) for x in directory.rglob('*') if x.is_file() and '__pycache__' not in x.parts)
    # Guard the existing v13 and D2B implementation/closed schemas as well.
    protected_paths.update(path for path in a.source_paths() if not path.endswith(('/contracts.py','/packaging_versions.py')))
    protected_paths.update(r['path'] for r in a.scope()['files'])
    before=rows(protected_paths)
    write('protected_before.json',{'version':'jm_pair_protected_v1','files':before})
    archive_input=a.prepare_input(ROOT)
    result,envelope=a.validate_archive(ROOT,archive_input)
    assert result['status']=='VALID' and len(result['checks'])==1231
    assert envelope is not None
    old_envelope=read(PREV/'start_evidence.json')
    for key in ('target','historical_identity','fixed_pair','saved_bindings','observed_prefix','evidence'):
        assert old_envelope[key]==envelope[key],key
    assert old_identity != archive_input['current_validator_identity']
    write('archive_input.json',archive_input)
    write('validation_result.json',result)
    write('start_evidence.json',envelope)
    request=p.prepare_input(archive_input,result,envelope)
    receipt,materials=p.construct_pair(ROOT,request)
    assert materials is not None and receipt['status']=='VALID',receipt['failure']
    write('construction_input.json',request)
    write('construction_result.json',receipt)
    for role,value in materials.items():write('pair_'+role+'.json',value)
    checked=p.validate_pair(ROOT,request,materials)
    assert checked==receipt
    write('construction_revalidation.json',checked)
    write('source_identity.json',{'version':'jm_pair_identity_receipt_v1',
        'historical_identity':envelope['historical_identity'],
        'historical_dependencies':'SAVED_DECLARATION_ONLY',
        'previous_validator_source_digest':old_identity['source_digest'],
        'current_validator_identity':archive_input['current_validator_identity'],
        'current_constructor_identity':request['constructor_identity'],
        'execution_environment':'NOT_FROZEN_FOR_EXECUTION'})
    cases=[]
    for name,pointer,value,code in INPUT_CASES:
        changed=copy.deepcopy(request);set_path(changed,pointer,value)
        rejected,output=p.construct_pair(ROOT,changed)
        assert output is None and rejected['failure']['code']==code,rejected['failure']
        cases.append({'case':'input_'+name,'status':rejected['status'],'failure':rejected['failure'],
                      'receipt_digest':a.digest(rejected),'receipt_seal':rejected['record_digest']})
    for name,pointer,value,code in MATERIAL_CASES:
        changed=copy.deepcopy(materials);set_path(changed['A'],pointer,value);a.seal(changed['A'])
        rejected=p.validate_pair(ROOT,request,changed)
        assert rejected['status']=='REJECTED' and rejected['failure']['code']==code,rejected['failure']
        cases.append({'case':'resealed_'+name,'status':rejected['status'],'failure':rejected['failure'],
                      'receipt_digest':a.digest(rejected),'receipt_seal':rejected['record_digest']})
    write('rejection_cases.json',a.seal({'version':'jm_pair_rejection_audit_v1','cases':cases,
                                        'additional_boundary_cases':'tests.log: missing bytes/materials, truncation, unknown future fields, first-step monitor/commit, malformed JSON'}))
    # Static contract inspection only, including unchanged old start protection.
    source_path=p.PACKAGE/'packaging_jev_v13.py'
    raw=source_path.read_bytes();relative=source_path.relative_to(ROOT).as_posix()
    assert raw==subprocess.check_output(['git','show',SYNCED+':'+relative])
    tree=ast.parse(raw)
    func=next(n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name=='validate_send_permit')
    comparison=next(n for n in ast.walk(func) if isinstance(n,ast.Compare) and isinstance(n.left,ast.Name) and n.left.id=='value')
    declared=comparison.comparators[0];keys=[k.value for k in declared.keys]
    version=declared.values[keys.index('version')].value
    permit={'type':'object','properties':{k:{} for k in keys},'required':keys,'additionalProperties':False}
    permit['properties']['version']={'const':version}
    refusals=[]
    for role,value in materials.items():
        for name in ('jm_v13_start','jm_v13_execution','jm_v13_journal','checkpoint_v13','jm_forced_selection_v1'):
            try:validate_schema(name,value)
            except JevSelectError:refusals.append({'role':role,'contract':name,'status':'REJECTED_STATIC'})
            else:raise AssertionError(name)
        assert list(a.Draft202012Validator(permit).iter_errors(value))
        refusals.append({'role':role,'contract':version,'status':'REJECTED_STATIC'})
    write('static_production_checks.json',{'version':'jm_pair_static_exclusion_v1',
        'old_v13_source':{'path':relative,'sha256':a.sha(raw),'matches_synced_HEAD':True},
        'contracts':refusals,'production_entry_calls':0,
        'old_start_guard':'validate_start -> validate_execution(parent) -> preflight remains unchanged',
        'selection_alias':'jm_offline_forced_choice_v1 is not registered as a production selection_result'})
    after=rows(protected_paths);assert after==before
    write('original_integrity.json',{'version':'jm_pair_integrity_v1','protected_count':len(before),
        'all_bytes_unchanged':True,'files':after,'prior_validator_source_git_rows_verified':len(old_identity['source_files'])})
    write('offline_summary.json',{
        'version':'jm_pair_offline_summary_v1','archive_checks':len(result['checks']),
        'roles':{k:{'candidate_id':v['first_step']['selected_candidate_id'],
                    'new_identity':v['new_identity'],'pool_count':len(v['retained']['bundle']['selectable_candidates']),
                    'unchanged_public_leaf_count':v['preservation_audit']['unchanged_public_leaf_count'],
                    'state_digest':a.digest(v['retained']['state']),'phase':v['first_step']['phase'],
                    'material_digest':a.digest(v)} for k,v in materials.items()},
        'source_digest':request['constructor_identity']['source_digest'],
        'validator_source_digest':archive_input['current_validator_identity']['source_digest'],
        'source_file_count':len(request['constructor_identity']['source_files']),
        'rejection_audit_count':len(cases),'protected_count':len(before),
        'real_calls_authorized':0,'real_calls':0,'execution_admission':'NOT_READY'})
    print(json.dumps(read(OUT/'offline_summary.json'),ensure_ascii=False,indent=2))


if __name__=='__main__':main()

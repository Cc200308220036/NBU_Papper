"""Write scoped handoff/manifest, then verify delivery bytes and document links."""
import json
from pathlib import Path
import re
import subprocess

from semantic_pallet_planner.jev_select import packaging_archive_prefix as a
from semantic_pallet_planner.jev_select import packaging_offline_pair as p

OUT=Path(__file__).resolve().parent.relative_to(Path.cwd().resolve())
BASE=Path('semantic_pallet_planner/src/semantic_pallet_planner/jev_select')
REPORT=Path('docs/03_阶段产出分析/Jev/Jev_JM新配对起点离线构造与身份绑定验收_20261130_01.md')
INDEX=REPORT.parent/'README.md'
SYNCED='9096e67d4a1240db77e9e677678aef169256b175'
REVIEWED='356fa0911396a2231bd597be9a36eeea349a0428'


def read(name):return a.strict_load((OUT/name).read_bytes())
def write(name,value):(OUT/name).write_text(json.dumps(value,ensure_ascii=False,indent=2)+'\n')
def command(cmd):return subprocess.check_output(cmd,text=True).strip()


def main():
    assert command(['git','rev-parse','HEAD'])==SYNCED
    assert command(['git','branch','--show-current'])=='dev/jev-select'
    assert command(['git','rev-parse','--abbrev-ref','--symbolic-full-name','@{upstream}'])=='origin/dev/jev-select'
    assert not command(['git','diff','--cached','--name-only'])
    summary=read('offline_summary.json')
    identity=read('source_identity.json')
    assert p.current_identity()==identity['current_constructor_identity']
    assert a.current_identity()==identity['current_validator_identity']
    test_text=(OUT/'tests.log').read_text()
    assert re.search(r'Ran 113 tests in [0-9.]+s\s+OK\s*$',test_text)
    assert 'Ran 35 tests' in (OUT/'tests_first.log').read_text()
    assert 'FAILED (failures=1)' in (OUT/'tests_first.log').read_text()
    for row in read('original_integrity.json')['files']:
        raw=Path(row['path']).read_bytes()
        assert len(raw)==row['bytes'] and a.sha(raw)==row['sha256'],row['path']
    write('sync.json',{'version':'jm_pair_sync_v1','root':'NBU_Papper',
        'branch':'dev/jev-select','upstream':'origin/dev/jev-select',
        'initial_head':REVIEWED,'reviewed_development_commit':REVIEWED,'synced_head':SYNCED,
        'initial_worktree':'CLEAN','initial_index':'CLEAN','final_index':'CLEAN',
        'pull_attempts':[{'command':'git pull --ff-only','exit_code':1,
                          'reason':'.git/FETCH_HEAD read-only sandbox'},
                         {'command':'git pull --ff-only','exit_code':0,'result':'FAST_FORWARD',
                          'permission':'tool escalation under explicit user synchronization authorization'}],
        'conflicts':False,'divergence':False,'commits':0,'pushes':0})
    write('test_results.json',{'version':'jm_pair_test_results_v1','final_exit_code':0,
        'final_methods':113,'new_methods':38,'D2B_regression_methods':75,
        'final_result':'OK','log':'tests.log',
        'first_run':{'methods':35,'passed':34,'failed':1,'exit_code':1,'log':'tests_first.log',
                     'cause':'audit test mistook public snapshot credential Schema filenames for model credential files',
                     'resolution':'test permits schema.json source files; production algorithm and public restrictions unchanged'},
        'rejection_audit_cases':28,'static_production_refusals':12,
        'scope':'fixed original data plus temporary/offline mutations; no production behavior'})
    write('commands.json',{'version':'jm_pair_commands_v1','cwd':'NBU_Papper root','python':'existing python 3.13.5',
        'commands':[
            {'command':"pwd && git rev-parse --show-toplevel && git branch --show-current && git rev-parse --abbrev-ref --symbolic-full-name '@{upstream}' && git status --short && git diff --stat && git diff --cached --stat && git log -6 --oneline && cat AGENTS.md",'exit_code':0,'result':'correct root/branch/upstream; clean worktree/index; initial 356fa0911'},
            {'command':'git pull --ff-only','attempts':[1,0],'result':'read-only FETCH_HEAD then successful authorized tool escalation; FAST_FORWARD','receipt':'sync.json'},
            {'command':'PYTHONDONTWRITEBYTECODE=1 python semantic_pallet_planner/outputs/JEV_JM_DESC_PAIR_START_20261130_01/build_schemas.py','exit_code':0,'runs':2,'result':'initial authoring and result-condition refinement; three closed offline schemas'},
            {'command':'PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=semantic_pallet_planner/src python -','exit_code':0,'stdin_scope':'early smoke: prepare/validate D2B input, construct pair and print status/identities; no writes','result':'VALID; pre-final smoke identities superseded by frozen source_identity.json'},
            {'command':'PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=semantic_pallet_planner/src python -m unittest semantic_pallet_planner.jev_select.tests.test_offline_pair -v > semantic_pallet_planner/outputs/JEV_JM_DESC_PAIR_START_20261130_01/tests_first.log 2>&1','exit_code':1,'result':'34 pass / 1 test-guard false positive'},
            {'command':'PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=semantic_pallet_planner/src python -m unittest semantic_pallet_planner.jev_select.tests.test_offline_pair semantic_pallet_planner.jev_select.tests.test_archive_prefix -v > semantic_pallet_planner/outputs/JEV_JM_DESC_PAIR_START_20261130_01/tests.log 2>&1','exit_code':0,'result':'113 pass; new 38 + D2B 75'},
            {'command':'PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=semantic_pallet_planner/src python semantic_pallet_planner/outputs/JEV_JM_DESC_PAIR_START_20261130_01/build_delivery.py > semantic_pallet_planner/outputs/JEV_JM_DESC_PAIR_START_20261130_01/build_delivery.log 2>&1','exit_code':0,'result':'new D2B freeze VALID/1231; A/B construct+validate; 28 refusal receipts; protected 153 unchanged'},
            {'command':'git diff --check','exit_code':0,'result':'no whitespace errors'},
            {'command':'PYTHONDONTWRITEBYTECODE=1 python -','stdin_scope':'post-manifest byte hashes, unique entries and complete directory coverage',
             'attempts':[1,0],'result':'first coverage assertion found absolute output paths; normalized only delivery tooling paths and repeated successfully',
             'failure_receipt':'delivery_check_first.json'},
            {'command':'PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=semantic_pallet_planner/src python semantic_pallet_planner/outputs/JEV_JM_DESC_PAIR_START_20261130_01/finalize_delivery.py','exit_code':0,'result':'source/environment/seals/links/manifest/history checks; writes only scoped delivery metadata'}]})
    not_run=['legacy start/production execution entry','prefix replay','pool rebuild','physical assessment',
             'monitor/LP','orders/forks','model credential read','model calls','GP6 tests',
             'historical binary environment reproduction','historical 505-source full blob rerun',
             'business-side-effect full regression','driver','four-slot permits and ledgers',
             'recovery wiring','formal metrics','service cost/latency and research gain']
    write('handoff.json',{'version':'jm_pair_offline_handoff_v1','date':'2026-11-30',
        'branch':'dev/jev-select','upstream':'origin/dev/jev-select','synced_head':SYNCED,
        'reviewed_development_commit':REVIEWED,
        'parent_handoff':'semantic_pallet_planner/outputs/JEV_JM_DESC_D2B_QA_20261130_03/handoff.json',
        'parent_admission':'semantic_pallet_planner/outputs/JEV_JM_DESC_D2B_QA_20261130_03/next_stage_admission.json',
        'scope':'new P01 pair-start offline construction and identity binding only',
        'engineering_status':'SCOPED_OFFLINE_CONSTRUCTION_LOCALLY_VERIFIED_PENDING_INDEPENDENT_QA',
        'independent_QA':'PENDING','execution_admission':'NOT_READY','next_stage_admission':'NOT_ASSESSED',
        'research_result':'NOT_RUN','real_calls_authorized':0,'real_calls':0,
        'point_id':'P01_ffcfcc6e4af4','stage':10,'materials':{'A':'pair_A.json','B':'pair_B.json'},
        'source_identity':'source_identity.json','constructor_source_digest':summary['source_digest'],
        'validator_source_digest':summary['validator_source_digest'],
        'report':str(REPORT),'test_results':'test_results.json','validation':'validation_result.json',
        'envelope':'start_evidence.json','input':'construction_input.json','receipt':'construction_result.json',
        'revalidation':'construction_revalidation.json','refusals':'rejection_cases.json',
        'static_exclusion':'static_production_checks.json','integrity':'original_integrity.json',
        'manifest':'delivery_manifest.json','commands':'commands.json',
        'acceptance':{k:'LOCALLY_PASS_PENDING_QA' for k in ('PAIR-01','PAIR-02','PAIR-03','PAIR-04','PAIR-05','PAIR-06')},
        'further_interfaces':'offline prepare_input/construct_pair/validate_pair only; no execution, checkpoint, allocation or permit',
        'not_run':not_run,'PLAN-01':'BLOCKED','next_prompt_issued':False,
        'commits':0,'pushes':0,'return_to':'INDEPENDENT_QA','stop':True})
    # Revalidate seals and advertised digests using the new closed schemas.
    from semantic_pallet_planner.jev_select.contracts import validate_schema
    for name in ('validation_result.json','start_evidence.json','construction_result.json','construction_revalidation.json','pair_A.json','pair_B.json'):
        value=read(name);validate_schema(value['version'],value)
        assert value['record_digest']==a.digest({k:v for k,v in value.items() if k!='record_digest'}),name
    request=read('construction_input.json');result=read('construction_result.json')
    assert result['input_digest']==a.digest(request)
    for role in ('A','B'):assert result['materials_digests'][role]==a.digest(read('pair_'+role+'.json'))
    subprocess.run(['git','diff','--check'],check=True)
    links=re.findall(r'\]\(([^)]+)\)',REPORT.read_text())
    for link in links:
        assert not link.startswith(('http:','https:'))
        target=(REPORT.parent/link.split('#')[0]).resolve()
        if target== (OUT/'delivery_manifest.json').resolve():continue
        assert target.exists(),link
    assert REPORT.name in INDEX.read_text()
    files=[BASE/'contracts.py',BASE/'packaging_versions.py',BASE/'packaging_offline_pair.py',
           BASE/'configs/jm_offline_pair_v1.json',BASE/'tests/test_offline_pair.py',
           *sorted((BASE/'schemas').glob('jm_offline_pair_*_v1.schema.json')),REPORT,INDEX]
    files.extend(path for path in sorted(OUT.iterdir()) if path.is_file() and path.name not in ('delivery_manifest.json','delivery_checks.json'))
    # checks has no manifest digest, so the manifest can include it without a cycle.
    write('delivery_checks.json',{'version':'jm_pair_delivery_checks_v1','status':'PASS_SCOPED',
        'source_identity_matches_actual':True,'protected_bytes_unchanged':153,
        'seals_and_material_digest_bindings':True,'report_links_checked':len(links),
        'index_link':True,'diff_check':True,'index_empty':True,
        'prior_delivery_check_failure':'delivery_check_first.json; relative paths corrected without source or material changes',
        'tracked_changes':command(['git','diff','--name-only']).splitlines(),
        'independent_QA':'PENDING','execution_admission':'NOT_READY'})
    files.append(OUT/'delivery_checks.json')
    manifest={'version':'jm_pair_offline_delivery_manifest_v1','date':'2026-11-30',
        'synced_head':SYNCED,'reviewed_development_commit':REVIEWED,
        'constructor_source_digest':summary['source_digest'],'validator_source_digest':summary['validator_source_digest'],
        'self_hash_excluded':True,'files':[],
        'excluded':['delivery_manifest.json (self)','historical evidence packages (bound via original_integrity.json)',
                    'existing unchanged v13/D2B source (bound via identity/integrity and Git)',
                    'GP6 visualization and all unrelated files']}
    for path in sorted(set(files)):
        raw=path.read_bytes();manifest['files'].append({'path':str(path),'bytes':len(raw),'sha256':a.sha(raw)})
    write('delivery_manifest.json',manifest)
    for row in read('delivery_manifest.json')['files']:
        raw=Path(row['path']).read_bytes();assert len(raw)==row['bytes'] and a.sha(raw)==row['sha256'],row['path']
    print(json.dumps({'status':'PASS_SCOPED','manifest_files':len(manifest['files']),
                      'source_digest':summary['source_digest'],'report_links':len(links),
                      'protected':153,'tests':113,'independent_QA':'PENDING','execution_admission':'NOT_READY'},ensure_ascii=False))


if __name__=='__main__':main()

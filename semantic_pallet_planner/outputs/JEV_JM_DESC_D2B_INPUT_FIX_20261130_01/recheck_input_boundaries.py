"""Reuse frozen QA input probes; save no mutations outside temporary folders."""
import importlib.util
import json
from pathlib import Path

from semantic_pallet_planner.jev_select import packaging_archive_prefix as validator

ROOT = Path.cwd()
OUT = Path(__file__).parent
QA = Path('semantic_pallet_planner/outputs/JEV_JM_DESC_D2B_QA_20261130_02')


def main():
    for ref in json.loads((QA/'delivery_manifest.json').read_text())['files']:
        raw=Path(ref['path']).read_bytes()
        assert len(raw)==ref['bytes'] and validator.sha(raw)==ref['sha256']
    spec=importlib.util.spec_from_file_location('frozen_input_qa',QA/'recheck.py')
    qa=importlib.util.module_from_spec(spec);spec.loader.exec_module(qa)
    request=validator.prepare_input(ROOT)
    result,envelope=validator.validate_archive(ROOT,request)
    assert result['status']=='VALID' and envelope['classification']=='NON_EXECUTABLE'
    archived=json.loads(Path('semantic_pallet_planner/outputs/JEV_JM_DESC_D2B_FIX_20261130_01/start_evidence.json').read_text())
    for field in ('target','fixed_pair','observed_prefix','historical_identity','saved_bindings','evidence'):
        assert envelope[field]==archived[field]
    probes={}
    cases=[
        ('unpaired_surrogate',b'{"extra":{"label":"\\ud800"}}',None,'INPUT_INVALID_UNICODE','/extra/label','UNAVAILABLE'),
        ('unpaired_surrogate_key',b'{"extra":{"\\ud800":0}}',None,'INPUT_INVALID_UNICODE','/extra','UNAVAILABLE'),
        ('excessive_nesting',b'{"unexpected":'+b'['*1500+b'0'+b']'*1500+b'}',qa.deep_api,'INPUT_NESTING_TOO_DEEP','','UNAVAILABLE'),
        ('overflow',b'{"extra":{"a/b~c":[-1e400]}}',None,'INPUT_NOT_CANONICAL','/extra/a~1b~0c/0','UNAVAILABLE'),
        ('ordinary_extra',validator.canonical({**request,'unexpected':1}).encode(),None,'SAVED_SCHEMA_jev_jm_archive_prefix_input_v1','','CANONICAL'),
    ]
    for name,raw,factory,code,pointer,digest_status in cases:
        api=qa.api_outcome(factory or (lambda:validator.strict_load(raw)),'qa-input.json')
        cli=qa.cli_outcome(raw)
        assert api['failure']=={'code':code,'path':'qa-input.json','pointer':pointer},api
        assert api['input_digest_status']==digest_status and api['has_envelope'] is False
        if digest_status=='UNAVAILABLE':assert api['input_digest'] is None
        assert cli['returncode']==1 and cli['stdout_empty'] is False and cli['traceback'] is False
        assert cli['input_path_matches'] is True and cli['failure']['code']==code and cli['failure']['pointer']==pointer
        assert cli['input_digest_status']==digest_status and cli['has_envelope'] is False
        probes[name]={'api':api,'cli':cli}
    before=json.loads((OUT/'protected_before.json').read_text())
    integrity=[]
    for row in before['files']:
        raw=Path(row['path']).read_bytes();assert len(raw)==row['bytes'] and validator.sha(raw)==row['sha256']
        integrity.append({**row,'after_sha256':validator.sha(raw)})
    print(json.dumps({'version':'jm_d2b_input_boundary_recheck_v1',
        'frozen_QA_script_sha256':validator.sha((QA/'recheck.py').read_bytes()),
        'legitimate':{'input':request,'validation_result':result,'evidence_envelope':envelope},
        'input_refusal_probes':probes,'original_whitelist_count':50,
        'protected_file_count':len(integrity),'protected_integrity':integrity,
        'not_run':['production start/driver','model calls','candidate rebuild','prefix replay','monitor/LP']},
        ensure_ascii=False,indent=2))


if __name__=='__main__':
    main()

"""Offline P01 positives and resealed mutations. No execution entry points."""
import ast
import copy
from decimal import Decimal
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from semantic_pallet_planner.jev_select import packaging_archive_prefix as a
from semantic_pallet_planner.jev_select import packaging_offline_pair as p
from semantic_pallet_planner.jev_select import packaging_versions as versions
from semantic_pallet_planner.jev_select.contracts import validate_schema, schema_validator, JevSelectError

ROOT = Path(__file__).resolve().parents[5]
OBSERVED = {'item_01','item_02','item_03','item_04'}


def set_path(value, pointer, replacement):
    keys = pointer.strip('/').split('/')
    for key in keys[:-1]:
        value = value[int(key)] if type(value) is list else value[key]
    value[int(keys[-1]) if type(value) is list else keys[-1]] = replacement


class OfflinePairTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.archive_input = a.prepare_input(ROOT)
        cls.validation, cls.envelope = a.validate_archive(ROOT,cls.archive_input)
        assert cls.envelope is not None, cls.validation['failure']
        cls.request = p.prepare_input(cls.archive_input,cls.validation,cls.envelope)
        cls.docs, cls.raws = a.load_originals(ROOT,cls.archive_input,a.Checks())
        cls.result, cls.materials = p.construct_pair(ROOT,cls.request)
        assert cls.materials is not None, cls.result['failure']

    @classmethod
    def tearDownClass(cls):
        for path, raw in cls.raws.items():
            assert (ROOT/path).read_bytes() == raw, path

    def check_receipt(self, receipt, status, code=None):
        validate_schema(versions.JM_PAIR_RESULT,receipt)
        self.assertEqual(receipt['status'],status)
        self.assertEqual(receipt['record_digest'],a.digest({k:v for k,v in receipt.items() if k!='record_digest'}))
        self.assertEqual(receipt['execution_admission'],'NOT_READY')
        self.assertEqual(receipt['real_calls_authorized'],0)
        if code:
            self.assertEqual(receipt['failure']['code'],code)
            self.assertIsNone(receipt['materials_digests'])

    def test_fixed_A_B_exact_and_independent(self):
        self.check_receipt(self.result,'VALID')
        cp=self.docs[a.STAGE(10)]['checkpoint']; pe=cp['pending_event']
        for role,x in self.materials.items():
            validate_schema(versions.JM_PAIR_MATERIAL,x)
            cid,label,px,py=a.PAIR[role]
            first=x['first_step'];chosen=next(c for c in pe['bundle']['selectable_candidates'] if c['candidate_id']==cid)
            self.assertEqual(first['candidate'],chosen)
            self.assertEqual(first['selected_display_id'],label)
            self.assertEqual([Decimal(str(first['candidate']['pose'][k])) for k in ('x_mm','y_mm')],[Decimal(px),Decimal(py)])
            self.assertEqual(first['candidate']['oriented_size_mm'],[600,395,320])
            self.assertEqual(first['candidate_digest'],a.digest(chosen))
            self.assertEqual(first['proposed_action']['request_id'],x['new_identity']['request_id'])
            self.assertIsNone(first['monitor']);self.assertIsNone(first['action'])
            self.assertFalse(first['committed']);self.assertFalse(first['network_attempted'])
            self.assertEqual(first['model_call_count'],0)
            self.assertEqual(x['retained']['state'],cp['state'])
            self.assertEqual(x['retained']['arrival_cursor'],4)
            self.assertEqual(x['retained']['historical_decision_index'],1)
            self.assertEqual(x['retained']['bundle'],pe['bundle'])
            self.assertEqual(len(x['retained']['bundle']['selectable_candidates']),48)
            self.assertEqual(len(x['retained']['context']['display_mapping']),48)
            self.assertEqual(x['record_digest'],a.digest({k:v for k,v in x.items() if k!='record_digest'}))
        for name in ('job_id','request_id','decision_id'):
            self.assertNotEqual(self.materials['A']['new_identity'][name],self.materials['B']['new_identity'][name])
        mutated=copy.deepcopy(self.materials)
        mutated['A']['retained']['state']['placed_items'][0]['supported_load_kg']=99
        self.assertEqual(mutated['B']['retained']['state']['placed_items'][0]['supported_load_kg'],0)
        again,materials=p.construct_pair(ROOT,self.request)
        self.assertEqual(again,self.result);self.assertEqual(materials,self.materials)
        self.check_receipt(p.validate_pair(ROOT,self.request,self.materials),'VALID')

    def test_public_whitelist_and_no_future_or_selection_projection(self):
        old=self.docs[a.STAGE(10)]['checkpoint']['pending_event']
        for x in self.materials.values():
            retained=x['retained'];ctx=retained['context']
            self.assertEqual(ctx['request_body'],old['context']['request_body'])
            self.assertEqual(ctx['model_state'],old['context']['model_state'])
            self.assertEqual(ctx['criteria'],old['context']['criteria'])
            self.assertEqual(ctx['display_mapping'],old['context']['display_mapping'])
            self.assertEqual(x['preservation_audit']['rebind_paths'],list(p.REBIND_PATHS))
            self.assertEqual(x['preservation_audit']['unchanged_public_leaf_count'],4004)
            restored={k:copy.deepcopy(retained[k]) for k in ('observation','bundle','context')}
            for pointer in p.REBIND_PATHS:
                set_path(restored,pointer,p._get(old,pointer))
            self.assertEqual(restored,{k:old[k] for k in restored})
            text=a.canonical(retained)
            for word in ('item_05','item_19','arrival_order','witness','probabilities','monitor','first_bad_prefix'):
                self.assertNotIn('"'+word+'"',text)
            for key in ('task','execution','checkpoint','permit','allocation_id','storage_root','max_sends'):
                self.assertNotIn(key,x)

    def test_task_lineage_and_inherited_evidence_refs(self):
        for x in self.materials.values():
            for ref in list(x['task_bindings'].values())+list(x['inherited_prefix'].values()):
                if not isinstance(ref,dict) or 'pointer' not in ref:
                    continue
                raw=self.raws[ref['path']];value=a.strict_load(raw)
                self.assertEqual(len(raw),ref['bytes']);self.assertEqual(a.sha(raw),ref['sha256'])
                if ref['pointer']:
                    value=p._get(value,ref['pointer'])
                self.assertEqual(a.digest(value),ref['value_digest'])
            lineage=x['lineage']
            self.assertEqual(lineage['historical_identity'],self.envelope['historical_identity'])
            self.assertEqual(lineage['current_validator_identity'],self.archive_input['current_validator_identity'])
            self.assertEqual(lineage['constructor_identity'],self.request['constructor_identity'])
            self.assertEqual(len({lineage['historical_identity']['source'],lineage['current_validator_identity']['source_digest'],lineage['constructor_identity']['source_digest']}),3)
            self.assertEqual(x['task_bindings']['frozen_task_digest'],a.digest(self.docs[a.TASK]))
            self.assertEqual(x['task_bindings']['runtime_task']['value_digest'],self.envelope['saved_bindings']['runtime_task'])
            self.assertEqual(x['inherited_prefix']['monitor_result_digest'],self.envelope['saved_bindings']['inherited_monitor_result'])

    def test_closed_schemas_registry_and_no_production_route(self):
        for value in (self.request,self.result,self.materials['A']):
            changed=copy.deepcopy(value);changed['unexpected']=True
            with self.assertRaises(JevSelectError):validate_schema(value['version'],changed)
            changed=copy.deepcopy(value);changed['version'] += '_unknown'
            with self.assertRaises(JevSelectError):validate_schema(value['version'],changed)
        for key,name in versions.JM_PAIR_SCHEMAS.items():
            self.assertEqual(versions.JM_PAIR_PROTOCOLS[key],'packaging_offline_pair')
            schema=schema_validator(name).schema
            def closed(value):
                if type(value) is dict:
                    if value.get('type')=='object':self.assertIs(value.get('additionalProperties'),False)
                    for child in value.values():closed(child)
                elif type(value) is list:
                    for child in value:closed(child)
            closed(schema)
        with self.assertRaises(JevSelectError):schema_validator('jm_offline_pair_material_v99')
        for name in ('GEOMETRY_EXECUTABLE_CONFIGS','GEOMETRY_CONFIGS'):
            self.assertTrue(set(versions.JM_PAIR_SCHEMAS).isdisjoint(getattr(versions,name)))
        for material in self.materials.values():
            for name in ('jm_v13_start','jm_v13_execution','jm_v13_journal','checkpoint_v13','jm_forced_selection_v1'):
                with self.assertRaises(JevSelectError):validate_schema(name,material)
            with self.assertRaises(JevSelectError):validate_schema('selection_result',material['first_step'])
            src=(p.PACKAGE/'packaging_jev_v13.py').read_text()
            tree=ast.parse(src)
            func=next(n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name=='validate_send_permit')
            comparison=next(n for n in ast.walk(func) if isinstance(n,ast.Compare) and isinstance(n.left,ast.Name) and n.left.id=='value')
            declared=comparison.comparators[0];keys=[key.value for key in declared.keys]
            permit={'type':'object','properties':{k:{} for k in keys},'required':keys,'additionalProperties':False}
            permit['properties']['version']={'const':declared.values[keys.index('version')].value}
            self.assertTrue(list(a.Draft202012Validator(permit).iter_errors(material)))
            self.assertEqual(permit['properties']['version']['const'],'jev_jm_v13_send_permit_v1')

    def test_missing_and_modified_archive_no_fallback(self):
        for mode in ('missing','modified'):
            with tempfile.TemporaryDirectory() as temp:
                for path,raw in self.raws.items():
                    target=Path(temp)/path;target.parent.mkdir(parents=True,exist_ok=True);target.write_bytes(raw)
                target=Path(temp)/a.STAGE(10)
                if mode=='missing':target.unlink()
                else:target.write_bytes(target.read_bytes()+b'\n')
                result,materials=p.construct_pair(temp,self.request)
                self.check_receipt(result,'REJECTED','D2B_MISSING_EVIDENCE' if mode=='missing' else 'D2B_ORIGINAL_BYTES')
                self.assertIsNone(materials)

    def test_old_sealed_receipts_cannot_be_current(self):
        old=ROOT/'semantic_pallet_planner/outputs/JEV_JM_DESC_D2B_INPUT_FIX_20261130_01'
        request=copy.deepcopy(self.request)
        request['archive_input']=a.strict_load((old/'archive_input.json').read_bytes())
        result,materials=p.construct_pair(ROOT,request)
        self.check_receipt(result,'REJECTED','D2B_CURRENT_VALIDATOR_IDENTITY')
        self.assertIsNone(materials)

    def test_missing_or_cross_role_materials(self):
        for materials in ({'A':self.materials['A']},None,{'A':self.materials['A'],'B':self.materials['B'],'C':self.materials['A']}):
            self.check_receipt(p.validate_pair(ROOT,self.request,materials),'REJECTED','PAIR_MEMBERS')
        materials=copy.deepcopy(self.materials);materials['B']=copy.deepcopy(materials['A'])
        self.check_receipt(p.validate_pair(ROOT,self.request,materials),'REJECTED','MATERIAL_BINDING')

    def test_input_encoding_and_cli(self):
        for raw,code,pointer in [(b'{"bad":"\\ud800"}','INPUT_INVALID_UNICODE','/bad'),
                                 (b'{"bad":1e400}','INPUT_NOT_CANONICAL','/bad')]:
            result,materials=p.construct_pair(ROOT,a.strict_load(raw))
            self.check_receipt(result,'REJECTED',code);self.assertIsNone(materials)
            self.assertEqual(result['failure']['pointer'],pointer)
            self.assertIsNone(result['input_digest'])
        value=0
        for _ in range(1500):value=[value]
        result,materials=p.construct_pair(ROOT,{'bad':value})
        self.check_receipt(result,'REJECTED','INPUT_NESTING_TOO_DEEP')
        with tempfile.TemporaryDirectory() as temp:
            path=Path(temp)/'input.json';path.write_text(a.canonical(self.request))
            proc=subprocess.run([sys.executable,'-B','-m',p.__name__,'--input',str(path),'--root',str(ROOT)],capture_output=True,text=True)
            self.assertEqual(proc.returncode,0);self.assertEqual(proc.stderr,'')
            output=json.loads(proc.stdout)
            self.assertEqual(output['materials'],self.materials)
            path.write_text('{')
            proc=subprocess.run([sys.executable,'-B','-m',p.__name__,'--input',str(path)],capture_output=True,text=True)
            self.assertEqual(proc.returncode,1);self.assertEqual(proc.stderr,'')
            output=json.loads(proc.stdout);self.assertIsNone(output['materials'])
            self.check_receipt(output['construction_result'],'REJECTED','INVALID_INPUT_JSON_OR_READ')

    def run_cli(self, module, *args):
        return subprocess.run([sys.executable, '-B', '-m', module.__name__, *map(str,args)],
                              capture_output=True, text=True)

    def test_d2b_api_and_cli_through_both_pair_cli_steps(self):
        with tempfile.TemporaryDirectory() as temp:
            folder=Path(temp);archive_path=folder/'archive_input.json'
            archive_path.write_text(a.canonical(self.archive_input))
            proc=self.run_cli(a,'--root',ROOT,'--input',archive_path)
            self.assertEqual((proc.returncode,proc.stderr),(0,''))
            cli=json.loads(proc.stdout)
            self.assertEqual(cli['validation_result']['checks'][0]['path'],str(archive_path))
            self.assertNotEqual(a.digest(cli['validation_result']),a.digest(self.validation))
            for name,result,envelope in (('API',self.validation,self.envelope),
                                         ('CLI',cli['validation_result'],cli['evidence_envelope'])):
                with self.subTest(source=name):
                    for filename,value in (('validation_result.json',result),('start_evidence.json',envelope)):
                        (folder/filename).write_text(a.canonical(value))
                    before={path:path.read_bytes() for path in folder.iterdir()}
                    prepared=self.run_cli(p,'--prepare',folder)
                    self.assertEqual((prepared.returncode,prepared.stderr),(0,''))
                    request=json.loads(prepared.stdout)
                    self.assertEqual(request['version'],versions.JM_PAIR_INPUT_V2)
                    self.assertEqual(request['validation_input_path'],result['checks'][0]['path'])
                    self.assertEqual(request['validation_result_digest'],a.digest(result))
                    self.assertEqual(request['evidence_envelope_digest'],a.digest(envelope))
                    path=folder/'construction_input.json';path.write_text(prepared.stdout)
                    constructed=self.run_cli(p,'--input',path,'--root',ROOT)
                    self.assertEqual((constructed.returncode,constructed.stderr),(0,''))
                    output=json.loads(constructed.stdout)
                    self.check_receipt(output['construction_result'],'VALID')
                    self.assertEqual(p.validate_pair(ROOT,request,output['materials']),output['construction_result'])
                    for role,material in output['materials'].items():
                        if name=='API':
                            self.assertEqual(material['first_step'],self.materials[role]['first_step'])
                        self.assertEqual(material['retained']['bundle'],self.materials[role]['retained']['bundle'])
                        self.assertEqual(len(material['retained']['bundle']['selectable_candidates']),48)
                    for original,raw in before.items():
                        self.assertEqual(original.read_bytes(),raw)
                    path.unlink()

    def test_v1_contract_keeps_default_diagnostic_path(self):
        request=copy.deepcopy(self.request)
        request['version']=versions.JM_PAIR_INPUT
        del request['validation_input_path']
        validate_schema(versions.JM_PAIR_INPUT,request)
        result,materials=p.construct_pair(ROOT,request)
        self.check_receipt(result,'VALID');self.assertIsNotNone(materials)
        request['validation_input_path']='<input>'
        with self.assertRaises(JevSelectError):validate_schema(versions.JM_PAIR_INPUT,request)

    def test_diagnostic_path_is_exact_bound_data_never_an_evidence_read(self):
        location='not-an-existing-file/诊断~定位.json'
        result,envelope=a.validate_archive(ROOT,self.archive_input,input_path=location)
        request=p.prepare_input(self.archive_input,result,envelope)
        self.assertEqual(request['validation_input_path'],location)
        receipt,materials=p.construct_pair(ROOT,request)
        self.check_receipt(receipt,'VALID');self.assertIsNotNone(materials)
        request['validation_input_path']='<input>'
        receipt,materials=p.construct_pair(ROOT,request)
        self.check_receipt(receipt,'REJECTED','VALIDATION_RECEIPT_IDENTITY');self.assertIsNone(materials)

    def test_prepare_api_structured_fixed_role_refusals(self):
        for name,documents,code,role,pointer in preparation_cases(self.archive_input,self.validation,self.envelope):
            with self.subTest(case=name):
                receipt=p.prepare_input(*documents)
                self.check_receipt(receipt,'REJECTED',code)
                self.assertEqual(receipt['failure']['path'],PREPARE_FILES[role])
                self.assertEqual(receipt['failure']['pointer'],pointer)
                self.assertNotIn('archive_input',receipt)

    def test_prepare_cli_structured_fixed_role_refusals(self):
        with tempfile.TemporaryDirectory() as temp:
            folder=Path(temp)
            for name,documents,code,role,pointer in preparation_cases(self.archive_input,self.validation,self.envelope):
                with self.subTest(case=name):
                    for filename,value in zip(PREPARE_FILES,documents):
                        (folder/filename).write_text(a.canonical(value))
                    proc=self.run_cli(p,'--prepare',folder)
                    self.assertEqual((proc.returncode,proc.stderr),(1,''))
                    output=json.loads(proc.stdout);self.assertIsNone(output['materials'])
                    receipt=output['construction_result'];self.check_receipt(receipt,'REJECTED',code)
                    self.assertEqual(receipt['failure']['path'],str(folder/PREPARE_FILES[role]))
                    self.assertEqual(receipt['failure']['pointer'],pointer)
                    self.assertNotIn('archive_input',receipt)
                    self.assertEqual({x.name for x in folder.iterdir()},set(PREPARE_FILES))

    def test_prepare_cli_missing_and_invalid_json_each_role(self):
        with tempfile.TemporaryDirectory() as temp:
            folder=Path(temp)
            for role,filename in enumerate(PREPARE_FILES):
                for mode in ('missing','invalid_json'):
                    with self.subTest(role=filename,mode=mode):
                        for name,value in zip(PREPARE_FILES,(self.archive_input,self.validation,self.envelope)):
                            (folder/name).write_text(a.canonical(value))
                        if mode=='missing':(folder/filename).unlink()
                        else:(folder/filename).write_text('{')
                        proc=self.run_cli(p,'--prepare',folder)
                        self.assertEqual((proc.returncode,proc.stderr),(1,''))
                        output=json.loads(proc.stdout);self.assertIsNone(output['materials'])
                        receipt=output['construction_result']
                        self.check_receipt(receipt,'REJECTED','INVALID_INPUT_JSON_OR_READ')
                        self.assertEqual(receipt['failure'],{'code':'INVALID_INPUT_JSON_OR_READ',
                            'path':str(folder/filename),'pointer':''})

    def test_prepare_api_noncanonical_and_deep_documents(self):
        for value,code,pointer in (({'version':'\ud800'},'INPUT_INVALID_UNICODE','/version'),
                                   ({'version':float('inf')},'INPUT_NOT_CANONICAL','/version')):
            receipt=p.prepare_input(self.archive_input,value,self.envelope)
            self.check_receipt(receipt,'REJECTED',code)
            self.assertEqual(receipt['failure']['path'],'validation_result.json')
            self.assertEqual(receipt['failure']['pointer'],pointer)
        value=0
        for _ in range(1500):value=[value]
        receipt=p.prepare_input(self.archive_input,{'bad':value},self.envelope)
        self.check_receipt(receipt,'REJECTED','INPUT_NESTING_TOO_DEEP')

    def test_resealed_receipt_content_cannot_replace_independent_recheck(self):
        for role in ('result','envelope'):
            result=copy.deepcopy(self.validation);envelope=copy.deepcopy(self.envelope)
            if role=='result':
                result['checks'][2]['path']='invented-evidence.json';a.seal(result)
                envelope['validation_result_digest']=a.digest(result)
            else:
                envelope['saved_bindings']['runtime_task']='0'*64
            a.seal(envelope)
            request=p.prepare_input(self.archive_input,result,envelope)
            self.assertEqual(request['version'],versions.JM_PAIR_INPUT_V2)
            receipt,materials=p.construct_pair(ROOT,request)
            code='VALIDATION_RECEIPT_IDENTITY' if role=='result' else 'EVIDENCE_RECEIPT_IDENTITY'
            self.check_receipt(receipt,'REJECTED',code);self.assertIsNone(materials)

    def test_read_only_no_engine_no_credentials_no_solver_no_network(self):
        banned=('episode','packaging_runtime','packaging_remote','packaging_jev_v13','selector',
                'stability.monitor','stability.exact_adapter','stability.balance_adapter')
        self.assertFalse(any('semantic_pallet_planner.jev_select.'+name in sys.modules for name in banned))
        self.assertFalse(any(name in sys.modules for name in ('numpy','scipy')))
        events=[];active=[True]
        def guard(event,args):
            if not active[0]:return
            if event.startswith(('socket.','subprocess.')) or event in ('os.system','os.putenv'):
                events.append(event);raise AssertionError('forbidden '+event)
            if event=='open' and isinstance(args[0],(str,bytes)):
                name=str(args[0]).lower();mode=args[1]
                if (any(word in name for word in ('credential','.env','api_key','secret'))
                        and not name.endswith('.schema.json')):
                    events.append(name);raise AssertionError('credential access')
                if isinstance(mode,str) and any(x in mode for x in 'wax+'):
                    events.append('write');raise AssertionError('write in read-only API')
        sys.addaudithook(guard)
        try:
            self.assertEqual(p.prepare_input(self.archive_input,self.validation,self.envelope),self.request)
            result,materials=p.construct_pair(ROOT,self.request)
            verified=p.validate_pair(ROOT,self.request,materials)
        finally:active[0]=False
        self.check_receipt(result,'VALID');self.check_receipt(verified,'VALID');self.assertEqual(events,[])


INPUT_CASES = [
 ('constructor_source','/constructor_identity/source_digest','0'*64,'CONSTRUCTOR_IDENTITY'),
 ('constructor_environment','/constructor_identity/environment/python','other','CONSTRUCTOR_IDENTITY'),
 ('constructor_policy','/constructor_identity/policy_digest','0'*64,'CONSTRUCTOR_IDENTITY'),
 ('validator_source','/archive_input/current_validator_identity/source_digest','0'*64,'D2B_CURRENT_VALIDATOR_IDENTITY'),
 ('validation_receipt','/validation_result_digest','0'*64,'VALIDATION_RECEIPT_IDENTITY'),
 ('envelope_receipt','/evidence_envelope_digest','0'*64,'EVIDENCE_RECEIPT_IDENTITY'),
 ('wrong_target','/archive_input/target/stage',11,'SCHEMA_'+versions.JM_PAIR_INPUT_V2),
 ('diagnostic_path','/validation_input_path','other.json','VALIDATION_RECEIPT_IDENTITY'),
]

PREPARE_FILES=('archive_input.json','validation_result.json','start_evidence.json')


def preparation_cases(archive_input,validation,envelope):
    """Fixed-role shape, seal, version and cross-receipt binding negatives."""
    original=(archive_input,validation,envelope)
    names=(a.JM_ARCHIVE_INPUT,a.JM_ARCHIVE_RESULT_V2,a.JM_ARCHIVE_ENVELOPE)
    for role,version in enumerate(names):
        cases=[('empty_object',{},'INPUT_REQUIRED','/version'),
               ('array',[],'INPUT_OBJECT_REQUIRED',''),('null',None,'INPUT_OBJECT_REQUIRED',''),
               ('scalar',3,'INPUT_OBJECT_REQUIRED',''),('string','x','INPUT_OBJECT_REQUIRED','')]
        for label,value,code,pointer in cases:
            docs=[copy.deepcopy(value) for value in original];docs[role]=value
            yield f'{role}_{label}',docs,code,role,pointer
        for label,value in (('unknown_version',version+'_unknown'),('wrong_role',names[(role+1)%3])):
            docs=[copy.deepcopy(value) for value in original];docs[role]['version']=value
            yield f'{role}_{label}',docs,'INPUT_VERSION',role,'/version'
        docs=[copy.deepcopy(value) for value in original];del docs[role]['target']
        yield f'{role}_missing_field',docs,'SCHEMA_'+version,role,'/target'
        docs=[copy.deepcopy(value) for value in original];docs[role]['target']=[]
        yield f'{role}_nested_shape',docs,'SCHEMA_'+version,role,'/target'
        if role:
            docs=[copy.deepcopy(value) for value in original];docs[role]['record_digest']='0'*64
            yield f'{role}_seal',docs,'RECORD_SEAL',role,'/record_digest'
    mutations=[(1,'/input_digest','0'*64,'ARCHIVE_INPUT_BINDING'),
               (2,'/validation_result_digest','0'*64,'ARCHIVE_RESULT_BINDING'),
               (0,'/current_validator_identity/source_digest','0'*64,'CURRENT_VALIDATOR_IDENTITY'),
               (1,'/current_validator_identity/source_digest','0'*64,'ARCHIVE_CURRENT_VALIDATOR_IDENTITY_BINDING'),
               (2,'/current_validator_identity/source_digest','0'*64,'ARCHIVE_CURRENT_VALIDATOR_IDENTITY_BINDING'),
               (2,'/evidence/0/sha256','0'*64,'ARCHIVE_EVIDENCE_BINDING'),
               (2,'/historical_identity/source','0'*64,'ARCHIVE_HISTORICAL_BINDING'),
               (1,'/checks/1/path','different.json','ARCHIVE_DIAGNOSTIC_BINDING'),
               (1,'/checks',[],'ARCHIVE_DIAGNOSTIC_BINDING')]
    for role,pointer,value,code in mutations:
        docs=[copy.deepcopy(value) for value in original];set_path(docs[role],pointer,value)
        if role:a.seal(docs[role])
        # Keep the envelope's exact result binding valid to reach deeper gates.
        if role==1:
            docs[2]['validation_result_digest']=a.digest(docs[1]);a.seal(docs[2])
        if role==0:
            docs[1]['input_digest']=a.digest(docs[0]);a.seal(docs[1])
            docs[2]['validation_result_digest']=a.digest(docs[1]);a.seal(docs[2])
        location=(pointer if code in ('ARCHIVE_DIAGNOSTIC_BINDING','ARCHIVE_INPUT_BINDING','ARCHIVE_RESULT_BINDING')
                  else '/evidence' if code=='ARCHIVE_EVIDENCE_BINDING'
                  else '/historical_identity' if code=='ARCHIVE_HISTORICAL_BINDING'
                  else '/current_validator_identity')
        yield f'{role}_{code}_{pointer}',docs,code,role,location
MATERIAL_CASES = [
 ('historical_identity','/lineage/historical_identity/source','0'*64,'MATERIAL_BINDING'),
 ('constructor_identity','/lineage/constructor_identity/source_digest','0'*64,'MATERIAL_BINDING'),
 ('runtime_task','/task_bindings/runtime_task/value_digest','0'*64,'MATERIAL_BINDING'),
 ('raw_task','/task_bindings/raw_task/sha256','0'*64,'MATERIAL_BINDING'),
 ('inherited_commit','/inherited_prefix/commit_record/value_digest','0'*64,'MATERIAL_BINDING'),
 ('first_candidate','/first_step/selected_candidate_id','E2_2aeba209df8e7121','EXACT_FORCED_CHOICE'),
 ('first_pose','/first_step/candidate/pose/x_mm',80,'EXACT_FORCED_CHOICE'),
 ('proposed_action','/first_step/proposed_action/candidate_id','E2_2aeba209df8e7121','EXACT_FORCED_CHOICE'),
 ('new_request','/new_identity/request_id','other','MATERIAL_BINDING'),
 ('local_binding','/retained/context/local_binding/job_id','other','PUBLIC_CONTENT_DRIFT'),
 ('historical_config','/retained/context/local_binding/config_digest','0'*64,'PUBLIC_CONTENT_DRIFT'),
 ('buffer_mass','/retained/state/pending_items/0/item/mass_kg',1,'PUBLIC_CONTENT_DRIFT'),
 ('buffer_slot','/retained/state/pending_items/2/slot',0,'PUBLIC_CONTENT_DRIFT'),
 ('placed_pose','/retained/state/placed_items/0/pose/x_mm',99,'PUBLIC_CONTENT_DRIFT'),
 ('arrival_partition','/retained/state/arrived_ids/3','item_05','PUBLIC_CONTENT_DRIFT'),
 ('area_ledger','/retained/state/placed_items/0/supported_load_kg',1,'PUBLIC_CONTENT_DRIFT'),
 ('pool_pose','/retained/bundle/selectable_candidates/22/pose/x_mm',80,'PUBLIC_CONTENT_DRIFT'),
 ('mapping','/retained/context/display_mapping/C37/candidate_digest','0'*64,'PUBLIC_CONTENT_DRIFT'),
 ('public_mass','/retained/context/model_state/available_objects/0/mass_kg',1,'PUBLIC_CONTENT_DRIFT'),
 ('public_question','/retained/context/request_body/questions/next_action/criteria/C37/pick_object','B999','PUBLIC_CONTENT_DRIFT'),
 ('public_future_same_shape','/retained/context/request_body/questions/next_action/criteria/C37/pick_object','item_05','PUBLIC_CONTENT_DRIFT'),
]


def input_case(name,pointer,replacement,code):
    def test(self):
        request=copy.deepcopy(self.request);set_path(request,pointer,replacement)
        result,materials=p.construct_pair(ROOT,request)
        self.check_receipt(result,'REJECTED',code);self.assertIsNone(materials)
    setattr(OfflinePairTests,'test_input_refuse_'+name,test)


def material_case(name,pointer,replacement,code):
    def test(self):
        materials=copy.deepcopy(self.materials);set_path(materials['A'],pointer,replacement)
        a.seal(materials['A'])
        result=p.validate_pair(ROOT,self.request,materials)
        self.check_receipt(result,'REJECTED',code)
        self.assertEqual(result['failure']['pointer'],pointer)
    setattr(OfflinePairTests,'test_resealed_refuse_'+name,test)


for case in INPUT_CASES:input_case(*case)
for case in MATERIAL_CASES:material_case(*case)


class PublicBoundaryChecks:
    # Separate methods exercise NEW keys/list entries, beyond same-shape drift.
    def test_future_extra_and_missing_material_fields(self):
        cases=[('/retained/context/model_state/future',{'item_05':{'mass_kg':1}}),
               ('/retained/observation/future_items',['item_05']),
               ('/retained/state/attributes/item_05',{}),
               ('/retained/context/criteria/C37/load_changes',[{'object_id':'item_05'}]),
               ('/first_step/monitor',{'status':'STABLE'}),('/first_step/committed',True),
               ('/retained/bundle/selectable_candidates',self.materials['A']['retained']['bundle']['selectable_candidates'][:-1])]
        for pointer,value in cases:
            materials=copy.deepcopy(self.materials);set_path(materials['A'],pointer,value);a.seal(materials['A'])
            result=p.validate_pair(ROOT,self.request,materials)
            self.check_receipt(result,'REJECTED','SCHEMA_'+versions.JM_PAIR_MATERIAL)
        materials=copy.deepcopy(self.materials);del materials['A']['inherited_prefix']['commit_record'];a.seal(materials['A'])
        self.check_receipt(p.validate_pair(ROOT,self.request,materials),'REJECTED','SCHEMA_'+versions.JM_PAIR_MATERIAL)


OfflinePairTests.test_future_extra_and_missing_material_fields = PublicBoundaryChecks.test_future_extra_and_missing_material_fields


if __name__=='__main__':unittest.main(verbosity=2)

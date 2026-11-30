"""D2B byte gates and semantic rejection on resealed temporary copies.

Copies get fresh checkpoint/record/predecessor seals AND enclosing manifest byte
hashes. The internal checker cannot generate evidence; public byte anchors have
no test-mode escape. Test names identify the expected reached semantic gate.
"""
import ast
import copy
import json
from pathlib import Path
import sys
import subprocess
import tempfile
import unittest

from semantic_pallet_planner.jev_select import packaging_archive_prefix as a
from semantic_pallet_planner.jev_select.contracts import validate_schema, schema_validator, JevSelectError
from semantic_pallet_planner.jev_select.packaging_versions import (
    JM_ARCHIVE_INPUT, JM_ARCHIVE_RESULT, JM_ARCHIVE_RESULT_V2,
    JM_ARCHIVE_ENVELOPE, JM_ARCHIVE_PREFIX_SCHEMAS)

ROOT = Path(__file__).resolve().parents[5]


def cp(docs, n=10):
    return docs[a.STAGE(n)]['checkpoint']


def pe(docs, n=10):
    return cp(docs, n)['pending_event']


def set_value(container, key, value):
    container[key] = value


def copies(original, raws, mutate, *, resign=True):
    docs = copy.deepcopy(original)
    mutate(docs)
    if resign:
        activation = docs[a.R + '/activation.json']
        a.seal(activation['execution']); a.seal(activation['initial_checkpoint']); a.seal(activation)
        previous = activation
        for n in range(1, 11):
            row = docs[a.STAGE(n)]
            a.seal(row['checkpoint'])
            row['previous_digest'] = a.digest(previous)
            a.seal(row); previous = row
    changed = {p for p in docs if a.canonical(docs[p]) != a.canonical(original[p])}
    output = dict(raws)
    def encode(p):
        output[p] = json.dumps(docs[p], ensure_ascii=False, sort_keys=True, indent=2).encode()
    for p in changed:
        encode(p)
    # Update all enclosing historical byte manifests, in dependency order.
    done = set()
    def manifest(p, active=()):
        if p in done:
            return
        if p in active:
            raise AssertionError('unexpected manifest cycle')
        if p.endswith('/delivery_manifest.json'):
            for ref in docs[p]['files']:
                child = ref['path']
                if child in docs and child != p:
                    manifest(child, active + (p,))
                    ref['sha256'] = a.sha(output[child])
                    if 'bytes' in ref:
                        ref['bytes'] = len(output[child])
            encode(p)
        done.add(p)
    for p in docs:
        manifest(p)
    return output


def reordered_intermediate(docs):
    slots=cp(docs,2)['state']['pending_items']
    slots.reverse()
    for i,x in enumerate(slots):x['slot']=i


def bad_predecessor(docs):
    row=docs[a.STAGE(10)]
    row['previous_digest']=a.digest({k:v for k,v in docs[a.STAGE(9)].items() if k!='record_digest'})
    a.seal(row)


def monitor_change(docs, mutate):
    m = pe(docs, 6)['monitor']
    mutate(m)
    m['result_digest'] = a.digest(m['result'])
    m['credential_digest'] = a.digest({k:v for k,v in m.items() if k != 'credential_digest'})


def public_change(docs, mutate, *, candidate_change=None):
    event = pe(docs); ctx = event['context']; label = 'C37'
    if candidate_change:
        bundle = event['bundle']; cid = ctx['display_mapping'][label]['candidate_id']
        for key in ('physical_candidates','selectable_candidates'):
            candidate = next(x for x in bundle[key] if x['candidate_id'] == cid)
            candidate_change(candidate)
        candidate = next(x for x in bundle['selectable_candidates'] if x['candidate_id'] == cid)
        docs[a.C+'/public/baseline_1/D0001/pool.json'] = copy.deepcopy(bundle['selectable_candidates'])
        ctx['display_mapping'][label]['candidate_digest'] = a.digest(candidate)
        for kind in ('physical','selectable'):
            bundle[kind+'_digest'] = a.digest(bundle[kind+'_candidates'])
            ctx['local_binding'][kind+'_digest'] = bundle[kind+'_digest']
        ctx['local_binding']['mapping_digest'] = a.digest(ctx['display_mapping'])
    mutate(ctx['criteria'][label])
    ctx['request_body']['questions']['next_action']['criteria'] = copy.deepcopy(ctx['criteria'])
    ctx['local_binding']['criteria_digest'] = a.digest(ctx['criteria'])
    ctx['local_binding']['request_body_digest'] = a.digest(ctx['request_body'])
    docs[a.R+'/ledger/contexts/'+a.TARGET['decision_id']+'.json'] = copy.deepcopy(ctx)


def load_change(docs, alias='item_05', before=0):
    change = {'object_id':alias,'before_top_load_kg':before,'increment_top_load_kg':1,
              'after_top_load_kg':1,'max_top_load_kg':54,'remaining_top_load_kg':53}
    public_change(docs, lambda c:set_value(c,'load_changes',[change]))


class ArchivePrefixTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.request = a.prepare_input(ROOT)
        cls.docs, cls.raws = a.load_originals(ROOT, cls.request, a.Checks())
        cls.before = {p:a.sha(raw) for p,raw in cls.raws.items()}
        cls.result, cls.envelope = a.validate_archive(ROOT, cls.request)
        if cls.envelope is None:
            raise AssertionError(cls.result['failure'])

    @classmethod
    def tearDownClass(cls):
        after = {p:a.sha((ROOT/p).read_bytes()) for p in cls.before}
        if after != cls.before:
            raise AssertionError('Original bytes changed')

    def test_legitimate_original_and_sealed_evidence(self):
        self.assertEqual(self.result['status'], 'VALID')
        self.assertIsNone(self.result['failure'])
        e = self.envelope
        self.assertEqual(e['classification'], 'NON_EXECUTABLE')
        self.assertEqual(e['execution_admission'], 'NOT_READY')
        self.assertEqual(e['validation_result_digest'], a.digest(self.result))
        self.assertEqual(e['record_digest'], a.digest({k:v for k,v in e.items() if k != 'record_digest'}))
        self.assertEqual(e['historical_identity'], self.docs[a.R+'/activation.json']['execution']['identity'])
        self.assertNotEqual(e['historical_identity']['source'], e['current_validator_identity']['source_digest'])
        self.assertEqual(e['observed_prefix']['pending_ids'], ['item_01','item_02','item_04'])
        self.assertEqual(e['fixed_pair']['A']['pose_mm']['x_mm'], '-300')
        self.assertEqual(e['fixed_pair']['B']['pose_mm']['y_mm'], '-12.5')

    def test_public_has_no_private_task_or_old_selection(self):
        text = a.canonical(self.envelope)
        for word in ('item_05','item_19','probabilities','witness','arrival_order','max_sends','send_permit_ref'):
            self.assertNotIn('"'+word+'"', text)
        for key in ('state','task','config','pending_event','selection','monitor','execution','permit','checkpoint'):
            self.assertNotIn(key, self.envelope)

    def test_closed_contracts_and_unsupported_versions(self):
        for version, value in [(JM_ARCHIVE_INPUT,self.request),(JM_ARCHIVE_RESULT_V2,self.result),(JM_ARCHIVE_ENVELOPE,self.envelope)]:
            validate_schema(version,value)
            extra = copy.deepcopy(value); extra['unexpected'] = True
            with self.assertRaises(JevSelectError):
                validate_schema(version,extra)
            wrong = copy.deepcopy(value);wrong['version'] += '_unsupported'
            with self.assertRaises(JevSelectError):
                validate_schema(version,wrong)
            nested = copy.deepcopy(value);nested['current_validator_identity']['environment']['unexpected']=True
            with self.assertRaises(JevSelectError):
                validate_schema(version,nested)
        pair=copy.deepcopy(self.envelope);pair['fixed_pair']['A']['pose_mm']['x_mm']='80'
        with self.assertRaises(JevSelectError):
            validate_schema(JM_ARCHIVE_ENVELOPE,pair)
        with self.assertRaises(JevSelectError):
            schema_validator('jm_archive_prefix_evidence_v99')
        self.assertEqual(set(JM_ARCHIVE_PREFIX_SCHEMAS),{JM_ARCHIVE_INPUT,JM_ARCHIVE_RESULT,JM_ARCHIVE_RESULT_V2,JM_ARCHIVE_ENVELOPE})

    def test_result_v1_preserved_and_v2_digest_contract(self):
        old=json.loads((ROOT/'semantic_pallet_planner/outputs/JEV_JM_DESC_D2B_20261130_01/validation_result.json').read_text())
        validate_schema(JM_ARCHIVE_RESULT,old)
        self.assertEqual(self.result['version'],JM_ARCHIVE_RESULT_V2)
        self.assertEqual(self.result['input_digest_status'],'CANONICAL')
        self.assertEqual(self.result['input_digest'],a.digest(self.request))
        invalid=copy.deepcopy(self.result)
        invalid.update(input_digest=None,input_digest_status='UNAVAILABLE')
        with self.assertRaises(JevSelectError):validate_schema(JM_ARCHIVE_RESULT_V2,invalid)

    def test_overflow_api_is_structured_and_located(self):
        for sign in ('','-'):
            request=a.strict_load('{"a/b~c": [0,'+sign+'1e400]}')
            result,envelope=a.validate_archive(ROOT,request)
            self.assertIsNone(envelope)
            self.assertEqual(result['failure'],{'code':'INPUT_NOT_CANONICAL','path':'<input>','pointer':'/a~1b~0c/1'})
            self.assertEqual(result['status'],'REJECTED')
            self.assertIsNone(result['input_digest'])
            self.assertEqual(result['input_digest_status'],'UNAVAILABLE')
            validate_schema(JM_ARCHIVE_RESULT_V2,result)
            self.assertEqual(result['record_digest'],a.digest({k:v for k,v in result.items() if k!='record_digest'}))

    def test_cli_overflow_extra_and_parse_error_receipts(self):
        ordinary=copy.deepcopy(self.request);ordinary['unexpected']=1
        inputs=[(a.canonical(self.request)[:-1]+',"unexpected":1e400}','INPUT_NOT_CANONICAL','/unexpected','UNAVAILABLE'),
                (a.canonical(ordinary),'SAVED_SCHEMA_'+JM_ARCHIVE_INPUT,'','CANONICAL'),
                ('{','INVALID_INPUT_JSON_OR_READ','','UNAVAILABLE')]
        with tempfile.TemporaryDirectory() as temp:
            for raw,code,pointer,digest_status in inputs:
                p=Path(temp)/'input.json';p.write_text(raw)
                process=subprocess.run([sys.executable,'-B','-m',a.__name__,'--input',str(p)],capture_output=True,text=True)
                self.assertEqual(process.returncode,1);self.assertEqual(process.stderr,'')
                body=json.loads(process.stdout);result=body['validation_result']
                self.assertIsNone(body['evidence_envelope'])
                self.assertEqual(result['failure'],{'code':code,'path':str(p),'pointer':pointer})
                self.assertEqual(result['input_digest_status'],digest_status)
                validate_schema(JM_ARCHIVE_RESULT_V2,result)

    def assert_input_refusal(self, result, envelope, code, path, pointer):
        self.assertIsNone(envelope)
        self.assertEqual(result['status'],'REJECTED')
        self.assertEqual(result['failure'],{'code':code,'path':str(path),'pointer':pointer})
        self.assertEqual(result['input_digest_status'],'UNAVAILABLE')
        self.assertIsNone(result['input_digest'])
        validate_schema(JM_ARCHIVE_RESULT_V2,result)
        self.assertEqual(result['record_digest'],a.digest({k:v for k,v in result.items() if k!='record_digest'}))
        a.canonical(result).encode('utf-8')

    def test_surrogate_api_preserves_path_and_safe_pointer(self):
        cases=[(b'{"extra":{"label":"\\ud800"}}','/extra/label'),
               (b'{"extra":{"a/b~c":"\\udfff"}}','/extra/a~1b~0c'),
               (b'{"extra":{"\\ud800":0}}','/extra')]
        for raw,pointer in cases:
            with self.subTest(pointer=pointer):
                result,envelope=a.validate_archive(ROOT,a.strict_load(raw),input_path='unicode-input.json')
                self.assert_input_refusal(result,envelope,'INPUT_INVALID_UNICODE','unicode-input.json',pointer)
        # A real Unicode scalar decoded from a valid surrogate pair is supported.
        valid=a.strict_load(b'{"extra":"\\ud83d\\ude00"}')
        result,envelope=a.validate_archive(ROOT,valid,input_path='unicode-input.json')
        self.assertEqual(result['failure']['code'],'SAVED_SCHEMA_'+JM_ARCHIVE_INPUT)
        self.assertEqual(result['input_digest_status'],'CANONICAL')
        self.assertEqual(result['input_digest'],a.digest(valid));self.assertIsNone(envelope)

    def test_surrogate_cli_preserves_path_and_safe_pointer(self):
        cases=[(b'{"extra":{"label":"\\ud800"}}','/extra/label'),
               (b'{"extra":{"a/b~c":"\\udfff"}}','/extra/a~1b~0c'),
               (b'{"extra":{"\\ud800":0}}','/extra')]
        with tempfile.TemporaryDirectory() as temp:
            path=Path(temp)/'输入.json'
            for raw,pointer in cases:
                with self.subTest(pointer=pointer):
                    path.write_bytes(raw)
                    process=subprocess.run([sys.executable,'-B','-m',a.__name__,'--input',str(path)],capture_output=True,text=True)
                    self.assertEqual(process.returncode,1);self.assertEqual(process.stderr,'')
                    body=json.loads(process.stdout)
                    self.assert_input_refusal(body['validation_result'],body['evidence_envelope'],
                                              'INPUT_INVALID_UNICODE',path,pointer)

    def test_deep_api_returns_root_refusal(self):
        for kind in ('array','object'):
            value=0
            for _ in range(1500):value=[value] if kind=='array' else {'child':value}
            with self.subTest(kind=kind):
                result,envelope=a.validate_archive(ROOT,{'unexpected':value},input_path='deep-input.json')
                self.assert_input_refusal(result,envelope,'INPUT_NESTING_TOO_DEEP','deep-input.json','')

    def test_deep_cli_returns_root_refusal(self):
        cases=[b'{"unexpected":'+b'['*1500+b'0'+b']'*1500+b'}',
               b'{"unexpected":'+b'{"child":'*1500+b'0'+b'}'*1500+b'}']
        with tempfile.TemporaryDirectory() as temp:
            path=Path(temp)/'deep.json'
            for raw in cases:
                path.write_bytes(raw)
                process=subprocess.run([sys.executable,'-B','-m',a.__name__,'--input',str(path)],capture_output=True,text=True)
                self.assertEqual(process.returncode,1);self.assertEqual(process.stderr,'')
                body=json.loads(process.stdout)
                self.assert_input_refusal(body['validation_result'],body['evidence_envelope'],
                                          'INPUT_NESTING_TOO_DEEP',path,'')

    def test_envelope_rejected_by_offline_production_schemas(self):
        # Static schema use ONLY. Never import/call validate_start or capture_start.
        for name in ('jm_v13_start','jm_v13_execution','jm_v13_journal','checkpoint_v13'):
            with self.assertRaises(JevSelectError):
                validate_schema(name,self.envelope)
        # Send permits are manual closed contracts; inspect exact version/required
        # keys statically below without invoking their validation/production code.
        src=(ROOT/'semantic_pallet_planner/src/semantic_pallet_planner/jev_select/packaging_jev_v13.py').read_text()
        tree=ast.parse(src)
        func=next(n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name=='validate_send_permit')
        comparison=next(n for n in ast.walk(func) if isinstance(n,ast.Compare) and isinstance(n.left,ast.Name) and n.left.id=='value')
        declared=comparison.comparators[0]
        keys=[k.value for k in declared.keys]
        declared_version=declared.values[keys.index('version')].value
        permit_schema={'type':'object','properties':{k:{} for k in keys},'required':keys,'additionalProperties':False}
        permit_schema['properties']['version']={'const':declared_version}
        self.assertTrue(list(a.Draft202012Validator(permit_schema).iter_errors(self.envelope)))
        self.assertEqual(declared_version,'jev_jm_v13_send_permit_v1')

    def test_no_forbidden_imports_or_runtime_effects(self):
        banned = ('semantic_pallet_planner.jev_select.episode',
                  'semantic_pallet_planner.jev_select.packaging_runtime',
                  'semantic_pallet_planner.jev_select.packaging_jev_v13',
                  'semantic_pallet_planner.jev_select.stability.monitor',
                  'semantic_pallet_planner.jev_select.stability.exact_adapter',
                  'numpy','scipy')
        self.assertFalse(any(n in sys.modules for n in banned))
        events=[]; active=[True]
        def guard(event,args):
            if active[0] and (event.startswith('socket.') or event.startswith('subprocess.') or event in ('os.system','os.putenv')):
                events.append(event);raise AssertionError('forbidden effect: '+event)
            if active[0] and event == 'open' and isinstance(args[0],(str,bytes)):
                mode=args[1]
                if isinstance(mode,str) and any(x in mode for x in 'wax+'):
                    events.append('write');raise AssertionError('validator wrote a file')
        sys.addaudithook(guard)
        try:
            result, envelope=a.validate_archive(ROOT,self.request)
        finally:
            active[0]=False
        self.assertEqual(result['status'],'VALID');self.assertIsNotNone(envelope)
        self.assertEqual(events,[])

    def test_schema_rejection_never_generates_envelope(self):
        r=copy.deepcopy(self.request);r['extra']='forbidden'
        result,envelope=a.validate_archive(ROOT,r)
        self.assertEqual(result['status'],'REJECTED');self.assertIsNone(envelope)
        self.assertTrue(result['failure']['code'].startswith('SAVED_SCHEMA_'))
        self.assertEqual(result['input_digest_status'],'CANONICAL')

    def test_current_identity_cannot_use_historical_source(self):
        r=copy.deepcopy(self.request)
        r['current_validator_identity']['source_digest']=self.docs[a.R+'/activation.json']['execution']['identity']['source']
        result,envelope=a.validate_archive(ROOT,r)
        self.assertEqual(result['failure']['code'],'CURRENT_VALIDATOR_IDENTITY')
        self.assertIsNone(envelope)

    def test_current_environment_drift_rejected(self):
        r=copy.deepcopy(self.request);r['current_validator_identity']['environment']['python']='historical-only'
        result,envelope=a.validate_archive(ROOT,r)
        self.assertEqual(result['failure']['code'],'CURRENT_VALIDATOR_IDENTITY');self.assertIsNone(envelope)

    def test_byte_missing_and_edited_originals_gate(self):
        for missing in (True,False):
            with tempfile.TemporaryDirectory() as temp:
                for p,raw in self.raws.items():
                    target=Path(temp)/p;target.parent.mkdir(parents=True,exist_ok=True);target.write_bytes(raw)
                path=Path(temp)/a.STAGE(10)
                if missing:
                    path.unlink()
                else:
                    path.write_bytes(path.read_bytes()+b'\n')
                result,envelope=a.validate_archive(temp,self.request)
                self.assertEqual(result['failure']['code'],'MISSING_EVIDENCE' if missing else 'ORIGINAL_BYTES')
                self.assertIsNone(envelope)

    def test_changed_reference_whitelist_rejected(self):
        r=copy.deepcopy(self.request);r['evidence'][0]['path']='../outside.json'
        result,envelope=a.validate_archive(ROOT,r)
        self.assertEqual(result['failure']['code'],'PINNED_WHITELIST');self.assertIsNone(envelope)

    def test_duplicate_and_nonfinite_json(self):
        for text in ('{"a":1,"a":2}', '{"a":NaN}', '{"a":Infinity}'):
            with self.assertRaises(ValueError):a.strict_load(text)

    def semantic_rejection(self, mutate, expected, *, resign=True):
        copied=copies(self.docs,self.raws,mutate,resign=resign)
        with tempfile.TemporaryDirectory() as temp:
            read_docs={};read_raws={}
            # Read from real temporary files with fresh outer byte descriptors.
            for p,raw in copied.items():
                target=Path(temp)/p;target.parent.mkdir(parents=True,exist_ok=True);target.write_bytes(raw)
                ref={'path':p,'sha256':a.sha(raw),'bytes':len(raw)}
                actual=target.read_bytes()
                self.assertEqual(a.sha(actual),ref['sha256']);self.assertEqual(len(actual),ref['bytes'])
                read_raws[p]=actual;read_docs[p]=a.strict_load(actual)
            checks=a.Checks()
            with self.assertRaises(a.ArchiveRejected) as caught:
                a._validate_saved(read_docs,read_raws,checks)
            self.assertEqual(caught.exception.failure['code'],expected)
            if expected != 'D2A_SAVED_SCOPE':
                self.assertTrue(any(row['check']=='HISTORICAL_MANIFEST_BYTES' for row in checks.rows))
            self.assertIn(caught.exception.failure['path'],self.raws)
            return caught.exception.failure


SEMANTIC_CASES = [
 ('duplicate_receive',lambda d:set_value(d[a.STAGE(1)],'checkpoint',copy.deepcopy(cp(d,2))),'FIXED_STAGE_CURSOR'),
 ('skipped_receive',lambda d:set_value(d[a.STAGE(2)],'checkpoint',copy.deepcopy(cp(d,1))),'FIXED_STAGE_CURSOR'),
 ('stage_decision_counter',lambda d:set_value(cp(d,8),'decision',0),'FIXED_STAGE_DECISION'),
 ('stage_event_prefix_length',lambda d:set_value(cp(d,2),'events',cp(d,2)['events'][:1]),'FIXED_STAGE_EVENT_PREFIX_LENGTH'),
 ('ready_has_pending',lambda d:set_value(cp(d,1),'pending_event',copy.deepcopy(pe(d,4))),'FIXED_STAGE_PENDING_RULE'),
 ('decision_missing_pending',lambda d:set_value(cp(d,4),'pending_event',None),'FIXED_STAGE_PENDING_RULE'),
 ('future_load_projection',load_change,'PUBLIC_LOAD_ALIAS_NOT_OBSERVED'),
 ('raw_id_in_load_projection',lambda d:load_change(d,'item_03'),'PUBLIC_LOAD_ALIAS_NOT_OBSERVED'),
 ('pending_id_in_load_projection',lambda d:load_change(d,'B003'),'PUBLIC_LOAD_OBJECT_NOT_PLACED'),
 ('wrong_load_ledger',lambda d:load_change(d,'B001',2),'PUBLIC_LOAD_LEDGER_BINDING'),
 ('unverifiable_load_delta',lambda d:load_change(d,'B001'),'UNVERIFIABLE_SAVED_LOAD_CHANGE'),
 ('unknown_support_alias',lambda d:public_change(d,lambda c:set_value(c['features'],'supported_by',['B999'])),'PUBLIC_SUPPORT_ALIAS_NOT_PLACED'),
 ('unknown_fraction_alias',lambda d:public_change(d,lambda c:set_value(c['features'],'support_fractions',[{'object_id':'B999','fraction':1}])),'PUBLIC_FRACTION_ALIAS_NOT_PLACED'),
 ('unverifiable_support_fraction',lambda d:public_change(d,lambda c:set_value(c['features'],'support_fractions',[{'object_id':'B001','fraction':1}])),'UNVERIFIABLE_SAVED_SUPPORT_FRACTION'),
 ('future_candidate_support',lambda d:public_change(d,lambda c:None,candidate_change=lambda c:set_value(c['support'],'support_item_ids',['item_05'])),'PUBLIC_SUPPORT_OBJECT_NOT_PLACED'),
 ('unverifiable_candidate_support',lambda d:public_change(d,lambda c:set_value(c['features'],'supported_by',['B001']),candidate_change=lambda c:set_value(c['support'],'support_item_ids',['item_03'])),'UNSUPPORTED_SAVED_SUPPORT_REPRESENTATION'),
 ('wrong_archive_scope',lambda d:set_value(d[a.A+'/input_manifest.json'],'stop_stage_inclusive',11),'D2A_SAVED_SCOPE'),
 ('wrong_stage',lambda d:set_value(cp(d),'phase','SELECTED'),'STAGE_ORDER_PHASE'),
 ('wrong_sequence',lambda d:set_value(d[a.STAGE(9)],'sequence',8),'STAGE_ORDER_PHASE'),
 ('wrong_record_seal',lambda d:set_value(d[a.STAGE(10)],'record_digest','0'*64),'RECORD_SEAL',False),
 ('wrong_predecessor',bad_predecessor,'COMPLETE_PREDECESSOR_DIGEST',False),
 ('execution_identity',lambda d:set_value(d[a.STAGE(10)],'execution_digest','0'*64),'STAGE_EXECUTION_IDENTITY'),
 ('wrong_runtime_task',lambda d:set_value(cp(d),'task_digest',a.digest(d[a.TASK])),'CHECKPOINT_TASK_CONFIG_IDENTITY'),
 ('wrong_task_identity',lambda d:set_value(d[a.TASK],'task_id','other'),'RAW_RUNTIME_TASK_IDENTITIES'),
 ('wrong_cursor',lambda d:set_value(cp(d),'cursor',3),'FIXED_STAGE_CURSOR'),
 ('wrong_arrived',lambda d:cp(d)['state']['arrived_ids'].reverse(),'ARRIVAL_PREFIX'),
 ('wrong_slot',lambda d:set_value(cp(d)['state']['pending_items'][1],'slot',2),'BUFFER_SLOTS'),
 ('wrong_arrival_index',lambda d:set_value(cp(d)['state']['pending_items'][2],'arrival_index',2),'BUFFER_ARRIVAL_INDEX'),
 ('wrong_pending_payload',lambda d:set_value(cp(d)['state']['pending_items'][1]['item'],'mass_kg',1),'BUFFER_ITEM_PAYLOAD'),
 ('future_attributes',lambda d:set_value(cp(d)['state']['attributes'],'item_05',{}),'ARRIVED_ATTRIBUTES_ONLY'),
 ('wrong_intermediate_state',reordered_intermediate,'CHECKPOINT_EVENT_STATE_CONTINUITY'),
 ('wrong_before',lambda d:set_value(pe(d)['before'],'event_index',4),'TARGET_STATE_BEFORE'),
 ('wrong_after',lambda d:set_value(pe(d)['after'],'event_index',6),'TARGET_STATE_AFTER'),
 ('wrong_area_ledger',lambda d:set_value(cp(d)['state']['placed_items'][0],'supported_load_kg',1),'SAVED_AREA_LOAD_LEDGER'),
 ('wrong_support_fractions',lambda d:set_value(cp(d)['state']['placed_items'][0],'support_fractions',[{'item_id':'item_01','fraction':1}]),'SAVED_AREA_LOAD_LEDGER'),
 ('target_already_selected',lambda d:set_value(pe(d),'selection',pe(d,6)['selection']),'FIXED_STAGE_PENDING_RULE'),
 ('wrong_pool_member',lambda d:set_value(d[a.C+'/public/baseline_1/D0001/pool.json'][0]['pose'],'x_mm',0),'FULL_POOL_EXACT_OBJECTS'),
 ('wrong_context_copy',lambda d:set_value(d[a.R+'/ledger/contexts/'+a.TARGET['decision_id']+'.json']['local_binding'],'request_id','other'),'SAVED_CONTEXT_EXACT'),
 ('wrong_mapping',lambda d:set_value(pe(d)['context']['display_mapping']['C37'],'candidate_digest','0'*64),'MAPPING_MEMBER'),
 ('wrong_observation',lambda d:set_value(pe(d)['observation']['available_objects'][0],'mass_kg',0),'OBSERVATION_BUFFER_PAYLOAD'),
 ('wrong_public_projection',lambda d:set_value(d[a.C+'/public/baseline_1/D0001/prefix.json']['placed_objects'][0],'area_current_top_load_kg',1),'COMPLETE_PUBLIC_PROJECTION'),
 ('missing_monitor',lambda d:set_value(pe(d,6),'monitor',None),'FIXED_STAGE_PENDING_RULE'),
 ('wrong_monitor_seal',lambda d:set_value(pe(d,6)['monitor'],'result_digest','0'*64),'MONITOR_SEALS'),
 ('wrong_monitor_algorithm',lambda d:monitor_change(d,lambda m:set_value(m['result']['algorithm_identity'],'semantic_revision','unknown')),'RESULT_ALGORITHM_BINDING'),
 ('wrong_monitor_result',lambda d:monitor_change(d,lambda m:set_value(m['result'],'status','UNSTABLE')),'SAVED_RESULT_STATUS'),
 ('unsupported_monitor_version',lambda d:monitor_change(d,lambda m:set_value(m['result'],'version','pct_stability_result_v99')),'SAVED_RESULT_REPRESENTATION'),
 ('monitor_extra_field',lambda d:monitor_change(d,lambda m:set_value(m,'unexpected',True)),'SAVED_SCHEMA_checkpoint_v13'),
 ('monitor_committed_true',lambda d:monitor_change(d,lambda m:set_value(m,'committed',True)),'SAVED_SCHEMA_checkpoint_v13'),
 ('wrong_monitor_outer_binding',lambda d:monitor_change(d,lambda m:set_value(m['binding'],'state_digest','0'*64)),'MONITOR_OUTER_BINDING'),
 ('wrong_result_projection',lambda d:monitor_change(d,lambda m:set_value(m['result'],'candidate_digest','0'*64)),'RESULT_INPUT_PROJECTION_BINDING'),
 ('wrong_evaluated_pose',lambda d:monitor_change(d,lambda m:set_value(m['result']['evaluated_pose']['original_bottom_center_mm'],0,0)),'RESULT_EVALUATED_POSE_BINDING'),
 ('wrong_commit_binding',lambda d:set_value(pe(d,7)['action'],'candidate_id','E2_00986aa3a14df465'),'EXACT_PLACE_COMMIT'),
 ('wrong_committed_geometry',lambda d:set_value(cp(d,7)['state']['placed_items'][0]['pose'],'x_mm',-400),'COMMIT_AFTER_STATE'),
 ('wrong_ready_continuity',lambda d:set_value(cp(d,8)['state']['placed_items'][0]['pose'],'x_mm',-400),'COMMITTED_TO_READY'),
 ('historical_current_mixed',lambda d:set_value(d[a.R+'/activation.json']['execution']['identity'],'source',a.current_identity()['source_digest']),'HISTORICAL_SOURCE_DECLARATION'),
 ('decimal_precision_D1_pair',lambda d:set_value(d[a.D+'/selected_pair.json']['selected_candidates']['A']['pose'],'y_mm','87.50000000000000000000001'),'D1_ACTION_BINDING_A'),
 ('wrong_fixed_D1_pair',lambda d:set_value(d[a.D+'/selected_pair.json']['selected_candidates']['A']['pose'],'y_mm','-12.5'),'D1_ACTION_BINDING_A'),
]


def add_case(name, mutate, expected, resign=True):
    def test(self):
        self.semantic_rejection(mutate,expected,resign=resign)
    test.__name__='test_semantic_'+name
    test.__doc__='Temporary resealed copy must reach '+expected
    setattr(ArchivePrefixTests,test.__name__,test)


for case in SEMANTIC_CASES:
    add_case(*case)


if __name__ == '__main__':
    unittest.main(verbosity=2)

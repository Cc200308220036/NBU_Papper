"""Build fixed-point CLOSED shapes from saved data, without runtime imports.

Shape fixes every object key and array length. Semantic values are independently
checked against pinned originals by packaging_offline_pair.validate_pair.
Only run for initial authoring; later validation uses the delivered schema bytes.
"""
import copy
import json
from pathlib import Path

P = Path('semantic_pallet_planner/src/semantic_pallet_planner/jev_select')
O = Path('semantic_pallet_planner/outputs')
R = O / 'JEV_JM1_B2_FREEZE_CLOSURE_20261112_01/materials/future_runs/baseline_1'
cp = json.loads((R / 'stages/000010.json').read_bytes())['checkpoint']
event = cp['pending_event']
old_input = json.loads((O / 'JEV_JM_DESC_D2B_INPUT_FIX_20261130_01/archive_input.json').read_bytes())
env = {**old_input['current_validator_identity']['environment'], 'numpy_metadata':'x', 'scipy_metadata':'x'}
row = {'path':'x','sha256':'0'*64,'bytes':1}
identity = {'role':'OFFLINE_PAIR_CONSTRUCTOR_ONLY','source_files':[row], 'source_digest':'0'*64,
            'policy_digest':'0'*64, 'validator_identity_digest':'0'*64, 'environment':env,
            'runtime_environment_status':'NOT_FROZEN_FOR_EXECUTION'}
ref = {**row,'pointer':'','value_digest':'0'*64}
ex = json.loads((R / 'activation.json').read_bytes())['execution']
old_envelope = json.loads((O / 'JEV_JM_DESC_D2B_INPUT_FIX_20261130_01/start_evidence.json').read_bytes())
saved = old_envelope['saved_bindings']


def obj(properties):
    return {'type':'object','properties':properties,'required':list(properties),'additionalProperties':False}


def make_schema(sample):
    defs = {}; known = {}
    def shape(value):
        if type(value) is dict:
            body = obj({k:shape(v) for k,v in value.items()})
            if set(value) == set(row):
                body = obj({'path':{'type':'string','minLength':1},
                            'sha256':{'type':'string','pattern':'^[0-9a-f]{64}$'},
                            'bytes':{'type':'integer','minimum':0}})
        elif type(value) is list:
            members = {json.dumps(shape(v),sort_keys=True) for v in value}
            body = {'type':'array','minItems':len(value),'maxItems':len(value)}
            body['items'] = (json.loads(next(iter(members))) if len(members)==1 else
                             {'anyOf':[json.loads(x) for x in sorted(members)]} if members else False)
        elif value is None:
            return {'type':'null'}
        elif type(value) is bool:
            return {'type':'boolean'}
        elif type(value) is str:
            return {'type':'string'}
        else:
            return {'type':'number'}
        signature = json.dumps(body,sort_keys=True)
        if signature not in known:
            name = f'S{len(defs):03d}'
            known[signature] = name; defs[name] = body
        return {'$ref':'#/$defs/'+known[signature]}
    root_ref = shape(sample)
    schema = {'$schema':'https://json-schema.org/draft/2020-12/schema', **copy.deepcopy(defs[root_ref['$ref'].split('/')[-1]]), '$defs':defs}
    # Source inventories are variable length but every entry is closed.
    for definition in defs.values():
        if definition.get('type')=='object' and 'source_files' in definition.get('properties',{}):
            definition['properties']['source_files'] = {'type':'array','minItems':1,
                'items':obj({'path':{'type':'string','minLength':1},
                             'sha256':{'type':'string','pattern':'^[0-9a-f]{64}$'},
                             'bytes':{'type':'integer','minimum':0}})}
    return schema


def deref(schema, value):
    return schema['$defs'][value['$ref'].split('/')[-1]] if '$ref' in value else value


def prop(schema, *keys):
    value = schema
    for key in keys:
        value = deref(schema,value)['properties'][key]
    return deref(schema,value)


def const(schema, value, *keys):
    dest = prop(schema,*keys); dest.clear(); dest['const'] = value


sample = {'version':'jev_jm_offline_pair_input_v1', 'archive_input':old_input,
          'validation_result_digest':'0'*64,'evidence_envelope_digest':'0'*64,'constructor_identity':identity}
inp = make_schema(sample)
const(inp,sample['version'],'version')
prop(inp,'archive_input').clear()
prop(inp,'archive_input').update(json.loads((P/'schemas/jm_archive_prefix_input_v1.schema.json').read_bytes()))
# Imported schema uses no external references.

material = {
 'version':'jev_jm_offline_pair_material_v1','classification':'NON_EXECUTABLE',
 'purpose':'OFFLINE_FORCED_PAIR_MATERIAL_ONLY','execution_admission':'NOT_READY','real_calls_authorized':0,
 'pair_id':'x','role':'A','new_identity':{'job_id':'x','request_id':'x','decision_id':'x'},
 'lineage':{'target':old_envelope['target'],'historical_identity':ex['identity'],
            'historical_dependencies':'SAVED_DECLARATION_ONLY','current_validator_identity':old_input['current_validator_identity'],
            'constructor_identity':identity,'construction_input_digest':'0'*64,
            'validation_result_digest':'0'*64,'evidence_envelope_digest':'0'*64,'saved_bindings':saved},
 'task_bindings':{'raw_task':ref,'runtime_task':ref,'frozen_task_digest':'0'*64,
                  'historical_runtime_identity':cp['runtime_identity'],'historical_config':ref},
 'retained':{'state':cp['state'],'arrival_cursor':4,'historical_decision_index':1,
             **{k:event[k] for k in ('observation','bundle','context')}},
 'inherited_prefix':{'status':'SAVED_STABLE_COMMIT_EVIDENCE','monitor_record':ref,'commit_record':ref,
                     'ready_record':ref,'events':ref,'state_digest':'0'*64,'monitor_result_digest':'0'*64},
 'first_step':{'version':'jm_offline_forced_choice_v1','phase':'FORCED_SELECTED_NOT_MONITORED',
               'source':'FIXED_PAIR_FROM_SAVED_POOL','selected_candidate_id':'x','selected_display_id':'x',
               'candidate':event['bundle']['selectable_candidates'][22], 'candidate_digest':'0'*64,
               'local_binding_digest':'0'*64,'proposed_action':{'request_id':'x','state_hash':'0'*64,
               'observation_digest':'0'*64,'instruction_digest':'0'*64,'candidate_id':'x','candidate_set_digest':'0'*64},
               'monitor':None,'action':None,'committed':False,'model_call_count':0,'network_attempted':False},
 'preservation_audit':{'rebind_paths':['x']*4,'changes':[{'pointer':'x','before':'x','after':'x'}]*4,
                       'unchanged_public_leaf_count':1,'original_public_digest':'0'*64,'rebound_public_digest':'0'*64,
                       'historical_local_binding_digest':'0'*64,'new_local_binding_digest':'0'*64},'record_digest':'0'*64}
mat = make_schema(material)
for key in ('version','classification','purpose','execution_admission','real_calls_authorized'):
    const(mat,material[key],key)
prop(mat,'role').update(enum=['A','B'])
for key in ('version','phase','source','monitor','action','committed','model_call_count','network_attempted'):
    const(mat,material['first_step'][key],'first_step',key)
const(mat,old_envelope['target'],'lineage','target')
const(mat,'SAVED_DECLARATION_ONLY','lineage','historical_dependencies')
const(mat,'SAVED_STABLE_COMMIT_EVIDENCE','inherited_prefix','status')
const(mat,4,'retained','arrival_cursor')
const(mat,1,'retained','historical_decision_index')

result = {'version':'jev_jm_offline_pair_result_v1','classification':'NON_EXECUTABLE','status':'REJECTED',
          'execution_admission':'NOT_READY','real_calls_authorized':0,'input_digest':None,'input_digest_status':'UNAVAILABLE',
          'constructor_identity':identity,'materials_digests':None,'failure':None,'record_digest':'0'*64}
res = make_schema(result)
for key in ('version','classification','execution_admission','real_calls_authorized'):
    const(res,result[key],key)
res['properties']['status'] = {'enum':['VALID','REJECTED']}
res['properties']['input_digest_status'] = {'enum':['CANONICAL','UNAVAILABLE']}
hashed = {'type':'string','pattern':'^[0-9a-f]{64}$'}
res['properties']['input_digest'] = {'anyOf':[hashed,{'type':'null'}]}
res['properties']['materials_digests'] = {'anyOf':[obj({'A':hashed,'B':hashed}),{'type':'null'}]}
res['properties']['failure'] = {'anyOf':[obj({k:{'type':'string'} for k in ('code','path','pointer')}),{'type':'null'}]}
res['allOf'] = [
 {'if':{'properties':{'status':{'const':'VALID'}}},'then':{'properties':{'failure':{'type':'null'},'materials_digests':{'not':{'type':'null'}},'input_digest_status':{'const':'CANONICAL'}}},
  'else':{'properties':{'failure':{'not':{'type':'null'}},'materials_digests':{'type':'null'}}}},
 {'if':{'properties':{'input_digest_status':{'const':'CANONICAL'}}},'then':{'properties':{'input_digest':hashed}},'else':{'properties':{'input_digest':{'type':'null'}}}}
]
for schema in (inp,mat,res):
    # Constructor identity constants apply in both the input and result/material.
    for definition in schema['$defs'].values():
        props = definition.get('properties',{})
        if 'runtime_environment_status' in props:
            props['role'] = {'const':'OFFLINE_PAIR_CONSTRUCTOR_ONLY'}
            props['runtime_environment_status'] = {'const':'NOT_FROZEN_FOR_EXECUTION'}
for name,value in [('input',inp),('material',mat),('result',res)]:
    (P/f'schemas/jm_offline_pair_{name}_v1.schema.json').write_text(json.dumps(value,ensure_ascii=False,indent=2)+'\n')
print('Created three closed, self-contained offline schemas; no runtime evaluation.')

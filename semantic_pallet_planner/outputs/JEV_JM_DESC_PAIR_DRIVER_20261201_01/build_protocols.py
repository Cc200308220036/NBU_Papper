"""Author only the six new closed envelopes; old schemas remain unchanged."""
import json
from pathlib import Path

BASE = Path('semantic_pallet_planner/src/semantic_pallet_planner/jev_select/schemas')
SCOPE = {'const':'CONSTRUCTED_TEST_DOUBLE_ONLY'}
TEXT = {'type':'string','minLength':1}
SHA = {'type':'string','pattern':'^[0-9a-f]{64}$'}
ZERO = {'const':0}
OPAQUE = {'type':'object'}  # Exact contents checked against frozen evidence/identity.


def obj(properties):
    return {'type':'object','properties':properties,'required':list(properties),'additionalProperties':False}


def envelope(kind,properties):
    return obj({'version':{'const':'jev_jm_pair_constructed_'+kind+'_v1'},'scope':SCOPE,
                **properties,'record_digest':SHA})


def main():
    cp = json.loads((BASE/'checkpoint_v13.schema.json').read_bytes())
    ex = envelope('execution',{
        'real_calls_authorized':ZERO,'execution_admission':{'const':'NOT_READY'},'pair_id':SHA,
        'slot':{'enum':['A_R1','B_R1','B_R2','A_R2']},'role':{'enum':['A','B']},
        'repeat_slot':{'enum':['R1','R2']},'allocation_id':SHA,'storage_root':TEXT,'job_id':TEXT,
        'max_sends':{'const':17},'task':OPAQUE,'config':OPAQUE,'runtime_identity':OPAQUE,
        'test_double_spec':OPAQUE,'evidence_digest':SHA,'material':OPAQUE})
    auth = envelope('authorization',{'execution_digest':SHA,'allocation_id':SHA,'slot':TEXT,
        'storage_root':TEXT,'maximum_test_double_sends':{'const':17},'real_calls_authorized':ZERO})
    slot = obj({'slot':TEXT,'allocation_id':SHA,'status':{'enum':['NOT_RUN','RUNNING','TERMINATED','STOP_TECHNICAL']},
        'reason':{'type':['string','null']},'technical_stop':{'type':'boolean'},'proposed_max_sends':{'const':17},
        'test_double_sends':{'type':'integer','minimum':0,'maximum':17},'inherited_commits':{'const':1},
        'new_commits':{'type':'integer','minimum':0},'real_calls':ZERO})
    schemas = {'execution':ex,'authorization':auth,
        'schedule':envelope('schedule',{'real_calls_authorized':ZERO,'storage_root':TEXT,
            'sequence':{'const':['A_R1','B_R1','B_R2','A_R2']},'global_max_sends':{'const':68},
            'executions':{'type':'array','minItems':4,'maxItems':4,'items':ex}}),
        'activation':envelope('activation',{'execution_digest':SHA,'authorization':auth,
            'initial_checkpoint':cp,'inherited_prefix':OPAQUE}),
        'journal':envelope('journal',{'sequence':{'type':'integer','minimum':1},'previous_digest':SHA,
            'execution_digest':SHA,'checkpoint':cp}),
        'batch':envelope('batch',{'schedule_digest':SHA,'status':{'enum':['IN_PROGRESS','COMPLETE','STOP_TECHNICAL']},
            'slots':{'type':'array','minItems':4,'maxItems':4,'items':slot},'planned_slots':{'const':4},
            'proposed_max_sends':{'const':68},'real_calls_authorized':ZERO,'real_calls':ZERO,
            'formal_metrics':{'const':'NOT_RUN'},'research_result':{'const':'NOT_RUN'}})}
    for name,schema in schemas.items():
        schema['$schema'] = 'https://json-schema.org/draft/2020-12/schema'
        (BASE/('jm_pair_constructed_'+name+'_v1.schema.json')).write_text(json.dumps(schema,indent=2)+'\n')
    print('created six new driver envelopes; no legacy schema edits')


if __name__=='__main__':main()

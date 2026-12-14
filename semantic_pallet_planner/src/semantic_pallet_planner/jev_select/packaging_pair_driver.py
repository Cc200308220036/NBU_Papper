"""Fixed P01 four-slot driver, exclusively for explicitly injected local doubles.

Historical receipts stay sealed under their historical identity. Recheck their
pinned bytes, manifests and original evidence before constructing a NEW run.
The shared episode loop owns selection/monitor/commit progression. This module
owns isolation, journal/ledger validation and batch admission, not a simulator.
No credential loader, real transport factory, production permit or CLI sender.
"""
from __future__ import annotations

import copy
from contextvars import ContextVar
from pathlib import Path
import subprocess

from . import packaging_archive_prefix as archive, packaging_offline_pair as pair
from .contracts import CandidateBundle, DecisionContext, JevSelectError, digest, validate_schema
from .ledger import read as read_json, write, exclusive
from .packaging_remote import RequestLedger, PackagingRemoteSelector
from .packaging_versions import JM_PAIR_DRIVER_EXECUTION_V2 as JM_PAIR_DRIVER_EXECUTION

SCOPE = 'CONSTRUCTED_TEST_DOUBLE_ONLY'
SEQUENCE = ('A_R1', 'B_R1', 'B_R2', 'A_R2')
POLICY = Path(__file__).parent/'configs/jm_pair_constructed_evidence_v1.json'
REPO = Path(__file__).resolve().parents[4]
VALID_REASONS = ('ALL_ITEMS_PLACED','STOP_NO_PHYSICAL_CANDIDATE','PREDICTED_STATIC_INSTABILITY')
_CHECKED_CHECKPOINTS = {}
_ACTIVE_EXECUTION = ContextVar('jm_pair_constructed_batch_admission', default=None)


def need(ok, code):
    if not ok:
        raise JevSelectError('pair_' + code)


def read(path):
    try:
        return read_json(path)
    except (OSError, ValueError, RecursionError) as exc:
        raise JevSelectError('pair_saved_read',str(path)) from exc


def seal(value):
    return archive.seal(value)


def sealed(value, kind=None):
    need(type(value) is dict, 'object_required')
    if kind:
        validate_schema('jev_jm_pair_constructed_' + kind + '_v2', value)
    need(value.get('record_digest') == digest({k:v for k,v in value.items() if k != 'record_digest'}), 'seal_changed')


def current_identity():
    # Include this unit's tests as well as the actual broad runtime closure.
    test = Path(__file__).parent/'tests/test_pair_driver.py'
    return {'version':'jm_pair_constructed_identity_v2','scope':SCOPE,
            'source':pair.current_identity(), 'driver_tests_sha256':archive.sha(test.read_bytes()),
            'policy_sha256':archive.sha(POLICY.read_bytes()),
            'execution_environment':'CONSTRUCTED_ONLY_NOT_SERVICE_FROZEN'}


def verify_offline(root):
    """Read-only complete archived chain + fresh D2B original-byte validation.

    Historical source rows are checked against their reviewed Git blob, never
    against a re-signed historical inventory. Every archived payload is pinned.
    Current original-byte and semantic checks run independently afterward.
    """
    root = Path(root).resolve(); policy = read(POLICY)
    need(policy['version'] == 'jm_pair_constructed_evidence_policy_v1'
         and policy['reviewed_commit'] == '14737f78ef6014cd331a645a750885efbfc43cb8'
         and policy['qa_commit'] == '827d8c25d4def584ae10354f16463e0415fc02fe'
         and policy['sequence'] == list(SEQUENCE) and policy['maximum_sends_each'] == 17
         and policy['maximum_sends_total'] == 68 and policy['real_calls_authorized'] == 0, 'policy')
    def load(path):
        return archive.strict_load(archive.path_under(root, str(path)).read_bytes())
    def check(row, historical=False):
        path = row['path']
        if historical and (path.startswith('semantic_pallet_planner/src/') or path == 'docs/03_阶段产出分析/Jev/README.md'):
            raw = (REPO/path).read_bytes()
            if len(raw) != row['bytes'] or archive.sha(raw) != row['sha256']:
                raw = subprocess.check_output(['git','show',policy['reviewed_commit']+':'+path], cwd=REPO)
        else:
            raw = archive.path_under(root,path).read_bytes()
        need(len(raw) == row['bytes'] and archive.sha(raw) == row['sha256'], 'archived_bytes_changed')
    for row in policy['files']:
        check(row)
    dev = Path(policy['delivery']); qa = Path(policy['qa'])
    for folder, historical in ((dev, True), (qa, False)):
        for row in load(folder/'delivery_manifest.json')['files']:
            check(row, historical)
    identity = load(dev/'source_identity.json')
    for key in ('current_constructor_identity','current_validator_identity'):
        for row in identity[key]['source_files']:
            check(row, True)
    admission = load(qa/'next_stage_admission.json')
    need(admission['status'] == 'READY' and admission['execution_admission'] == 'NOT_READY'
         and admission['real_calls_authorized'] == 0, 'offline_admission')
    folder = dev/'api'
    request = load(folder/'construction_input.json')
    result = load(folder/'validation_result.json'); envelope = load(folder/'start_evidence.json')
    receipt = load(folder/'construction_result.json')
    material = {role:load(folder/f'pair_{role}.json') for role in ('A','B')}
    for value in (result,envelope,receipt,*material.values()):
        validate_schema(value['version'],value); sealed(value)
    validate_schema(request['version'],request)
    need(load(folder/'archive_input.json') == request['archive_input'], 'archived_input_binding')
    need(result['input_digest'] == digest(request['archive_input']) and result['status'] == 'VALID'
         and request['validation_result_digest'] == digest(result)
         and envelope['validation_result_digest'] == digest(result)
         and request['evidence_envelope_digest'] == digest(envelope)
         and receipt['input_digest'] == digest(request) and receipt['status'] == 'VALID', 'archived_receipt_binding')
    fresh = archive.prepare_input(root)
    checked, fresh_envelope = archive.validate_archive(root,fresh,input_path=request['validation_input_path'])
    need(fresh_envelope is not None, 'original_recheck_' + str((checked['failure'] or {}).get('code')))
    need(checked['checks'] == result['checks'], 'archived_checks_changed')
    for key in envelope:
        if key not in ('record_digest','current_validator_identity','validation_result_digest'):
            need(envelope[key] == fresh_envelope[key], 'archived_evidence_binding')
    docs, _ = archive.load_originals(root,fresh,archive.Checks())
    expected = pair._build(request,docs,result,envelope)
    need(material == expected and receipt['materials_digests'] == {k:digest(v) for k,v in material.items()}, 'archived_material_binding')
    task = docs[archive.R+'/activation.json']['execution']['task']
    state = material['A']['retained']['state']
    need(len(task['items']) == 19 and state['placed_count'] == 1 and 19-1-1 == 17, 'proposed_budget_basis')
    need(state['arrival_count'] == material['A']['retained']['arrival_cursor'] == 4, 'prefix_cursor')
    return {'evidence_digest':digest(policy), 'task':copy.deepcopy(task), 'materials':material,
            'data_identity':docs[archive.R+'/activation.json']['execution']['config']['runtime_identity']['data_identity'],
            'validation_result':checked,'envelope':fresh_envelope}


def _assemble(root, proof, double_spec):
    from .packaging_jev_v13 import load_config
    root = Path(root).resolve()
    config = load_config(data_identity=proof['data_identity'], task_digest=digest(proof['task']))
    identity = current_identity()
    pair_id = digest({'root':str(root),'evidence':proof['evidence_digest'],'config':config,
                      'identity':identity,'test_double_spec':double_spec})
    executions = []
    for slot in SEQUENCE:
        role, repeat = slot.split('_')
        binding = {'pair_id':pair_id,'slot':slot,'root':str(root/'slots'/slot),
                   'material_digest':digest(proof['materials'][role]),'max_sends':17}
        allocation = digest(binding); job = 'JM_PAIR_FAKE_' + allocation[:24]
        executions.append(seal({'version':JM_PAIR_DRIVER_EXECUTION,'scope':SCOPE,'real_calls_authorized':0,
            'execution_admission':'NOT_READY','pair_id':pair_id,'slot':slot,'role':role,'repeat_slot':repeat,
            'allocation_id':allocation,'storage_root':binding['root'],'job_id':job,'max_sends':17,
            'task':copy.deepcopy(proof['task']),'config':copy.deepcopy(config),'runtime_identity':identity,
            'test_double_spec':copy.deepcopy(double_spec),'evidence_digest':proof['evidence_digest'],
            'material':copy.deepcopy(proof['materials'][role])}))
    return seal({'version':'jev_jm_pair_constructed_schedule_v2','scope':SCOPE,'real_calls_authorized':0,
                 'storage_root':str(root),'sequence':list(SEQUENCE),'global_max_sends':68,'executions':executions})


def freeze_schedule(root, *, evidence_root, test_double_spec):
    """Construct new identities only AFTER all frozen evidence gates; no writes."""
    value = _assemble(root,verify_offline(evidence_root),test_double_spec)
    validate_schema(value['version'],value)
    return value


def validate_schedule(schedule, *, evidence_root):
    sealed(schedule,'schedule')
    need(schedule['sequence'] == list(SEQUENCE) and len(schedule['executions']) == 4, 'four_slot_denominator')
    expected = _assemble(schedule['storage_root'],verify_offline(evidence_root),schedule['executions'][0]['test_double_spec'])
    need(schedule == expected, 'schedule_identity_or_budget_changed')
    return schedule


def authorization(ex):
    # Deliberately incompatible with every real send permit. No authorized=True.
    return seal({'version':'jev_jm_pair_constructed_authorization_v2','scope':SCOPE,
        'execution_digest':digest(ex),'allocation_id':ex['allocation_id'],'slot':ex['slot'],
        'storage_root':ex['storage_root'],'maximum_test_double_sends':17,'real_calls_authorized':0})


def initial_checkpoint(ex):
    return _prefix_checkpoint(ex)


def _prefix_checkpoint(ex, *, observation_request_id=None):
    need(ex['material']['retained']['arrival_cursor'] == 4, 'prefix_cursor')
    return build_saved_prefix_checkpoint(ex, observation_request_id=observation_request_id)


def build_saved_prefix_checkpoint(ex, *, observation_request_id=None, decision=0):
    """Import full saved state; no inherited event is a new submission."""
    m = ex['material']; state = copy.deepcopy(m['retained']['state']); did = f"{ex['job_id']}_D{decision:04d}"
    cursor = m['retained']['arrival_cursor']
    need(type(cursor) is int and 0 <= cursor <= len(ex['task']['arrival_order'])
         and cursor == state['arrival_count']
         and state['arrived_ids'] == ex['task']['arrival_order'][:cursor], 'prefix_cursor')
    public = {key:copy.deepcopy(m['retained'][key]) for key in ('observation','bundle','context')}
    req_id = observation_request_id or f"{ex['job_id']}_Q{decision:04d}"
    public['observation']['request_id'] = req_id
    ctx = public['context']; ctx['local_binding'].update(job_id=ex['job_id'],decision_id=did,
        request_id=req_id,config_digest=digest(ex['config']),runtime_identity=copy.deepcopy(ex['config']['runtime_identity']))
    chosen = copy.deepcopy(m['first_step']['candidate'])
    from .selector import result
    selected = result(DecisionContext.from_dict(ctx),status='selected',source='singleton',label=m['first_step']['selected_display_id']).data
    selected.update(version='jev_jm_forced_selection_v1',source='FORCED_FROM_FROZEN_POOL',
        fork_binding_digest=digest(ex),candidate_digest=digest(chosen),config_digest=digest(ex['config']),
        forced_action_count=1,model_call_count=0)
    from semantic_pallet_planner.o4.extensions.e2.planning import action_for
    action = action_for(public['observation'],public['bundle']['physical_candidates'],chosen)
    event = {'event':'STOP','decision_id':did,'before':state,'after':copy.deepcopy(state),
        'route':ctx['route'],**public,'selection':selected,'proposed_action':action,'action':None,
        'monitor':None,'monitor_result_reuses':0,'reason':None,'error':None,
        'reference_after':None,'business_after':None,'timings':{}}
    return seal({'version':'jev_checkpoint_v13','job_id':ex['job_id'],'method':'jev_no_memory',
        'task_digest':digest(ex['task']),'config_digest':digest(ex['config']),
        'runtime_identity':copy.deepcopy(ex['config']['runtime_identity']),'state':state,'cursor':cursor,
        'decision':decision,'events':[],'reason':None,'phase':'SELECTED','pending_event':event})


def validate_constructed_monitor(row,state,candidate,event,config,*,require_stable=False):
    from .stability.monitor import binding
    need(set(row) == {'version','binding','status','result','attempted','committed','result_digest','credential_digest'}, 'monitor_shape')
    need(row['version'] == 'selected_action_monitor_v1' and row['attempted'] is True and row['committed'] is False, 'monitor_protocol')
    need(row['binding'] == binding(state,candidate,event,config) and row['result_digest'] == digest(row['result'])
         and row['credential_digest'] == digest({k:v for k,v in row.items() if k != 'credential_digest'}), 'monitor_binding_changed')
    need(row['status'] in ('STABLE','UNSTABLE','UNASSESSABLE','ERROR') and row['result'] == {
        'version':'jm_pair_monitor_double_v1','status':row['status'],'scope':SCOPE}, 'monitor_double_required')
    need(not require_stable or row['status'] == 'STABLE', 'commit_not_stable')


class ConstructedRuntime:
    """Explicit local ports at the shared loop's normal decision/monitor/commit sites.

    Subclasses supply fixture decisions and a commit double with the same call
    signature as commit_physical. They do not implement an episode loop. spec
    must describe their immutable fixtures; it is part of every frozen identity.
    """
    scope = SCOPE
    def __init__(self, spec):
        self.spec = copy.deepcopy(spec)

    def decision_inputs(self,*args,**kwargs):
        raise NotImplementedError

    def resolve_display_id(self,*args,**kwargs):
        return resolve_constructed_display_id(*args,**kwargs)

    def monitor_selected_action(self,*args,**kwargs):
        raise NotImplementedError

    def commit_physical(self,*args,**kwargs):
        raise NotImplementedError

    def evaluate_committed_state(self,*args,**kwargs):
        return {'version':'jev_packaging_physical_state_v1','raw':{},'violations':[],'runtime_facts':{}}


def validate_route(ex,task,config,job_id,selector,runtime):
    sealed(ex,'execution')
    # Only run_batch sets this after complete evidence/current-identity admission.
    # A sealed, caller-created wrapper cannot enter the common loop directly.
    need(_ACTIVE_EXECUTION.get() == digest(ex), 'batch_admission_required')
    need(ex['scope'] == SCOPE and ex['real_calls_authorized'] == 0 and config['jm_mode'] == 'CONSTRUCTED_ONLY', 'constructed_scope')
    need(isinstance(runtime,ConstructedRuntime) and runtime.scope == SCOPE and runtime.spec == ex['test_double_spec'], 'runtime_double_identity')
    need(task == ex['task'] and config == ex['config'] and job_id == ex['job_id'], 'episode_identity')
    need(type(selector) is PackagingRemoteSelector and type(selector.ledger) is PairLedger
         and selector.ledger.execution == ex and selector.job_id == job_id and selector.config == config, 'selector_slot_identity')
    validate_transport(selector.transport)


def validate_transport(transport):
    need(transport is not None and transport.origin == 'test_double'
         and getattr(transport,'scope',None) == 'CONSTRUCTED_FAKE_TRANSPORT'
         and callable(getattr(transport,'complete',None)), 'local_transport_required')


def resolve_constructed_display_id(context,label,observation,bundle,config):
    """Validate saved fixture identities; no candidate application/projection."""
    from .context import validate_context
    from .candidates import validate_bundle, decision_route
    from semantic_pallet_planner.o4.extensions.e2.protocol import BINDINGS
    value = validate_context(context,config=config); pool = validate_bundle(observation,bundle)
    binding = value['local_binding']; mapping = value['display_mapping']
    need(all(binding[key] == observation[key] for key in BINDINGS) and
         binding['event_index'] == observation['buffer_context']['event_index'], 'observation_binding')
    need(pool['physical_candidates'] == pool['selectable_candidates'] and value['route'] == decision_route(bundle)
         and binding['physical_digest'] == pool['physical_digest'] and binding['selectable_digest'] == pool['selectable_digest'], 'pool_binding')
    candidates = {candidate['candidate_id']:candidate for candidate in pool['selectable_candidates']}
    need(set(candidates) == {row['candidate_id'] for row in mapping.values()}, 'mapping_members')
    for key,row in mapping.items():
        candidate = candidates[row['candidate_id']]
        need(row['candidate_digest'] == digest(candidate) and row['pick_item_id'] == candidate['pick_item_id']
             and value['criteria'][key]['pose'] == candidate['pose']
             and value['criteria'][key]['oriented_size_mm'] == candidate['oriented_size_mm'], 'mapping_action')
    return candidates[mapping[label]['candidate_id']] if label is not None else None


def validate_checkpoint(cp,ex):
    _validate_checkpoint(cp, ex, initial_checkpoint, resolve_constructed_display_id,
                         validate_constructed_monitor)


def _validate_checkpoint(cp,ex,initial,resolve_choice,validate_monitor,*,remote_source='jev'):
    # Cache only independently hashed, already validated content, not caller
    # supplied digests. All disk chains, heads and ledger links are still read
    # and checked. Original evidence and CURRENT identity are rechecked at each
    # batch admission. Resealed changes get a different key and full validation.
    cache_key = (digest(cp),digest(ex),remote_source)
    if cache_key in _CHECKED_CHECKPOINTS:
        return
    from .packaging_jev_v13 import validate_saved_arrival, validate_saved_place
    from semantic_pallet_planner.o4.buffer.buffer_state import invariant
    from semantic_pallet_planner.o4.extensions.e2.planning import action_for
    from .stability.monitor import TERMINATIONS
    validate_schema('checkpoint_v13',cp); sealed(cp)
    need(cp['job_id'] == ex['job_id'] and cp['task_digest'] == digest(ex['task'])
         and cp['config_digest'] == digest(ex['config']) and cp['runtime_identity'] == ex['config']['runtime_identity']
         and cp['method'] == 'jev_no_memory', 'checkpoint_identity')
    seed = initial(ex)
    first = seed['pending_event']; state = copy.deepcopy(first['before']); decision = seed['decision']
    all_events = cp['events'] + ([cp['pending_event']] if cp['pending_event'] else [])
    for event in all_events:
        need(event['before'] == state, 'state_chain')
        if event.get('context') is None:
            if ex['version'] != JM_PAIR_DRIVER_EXECUTION and event.get('event') == 'DECISION_FAILURE':
                need(event['after'] == state and event['error'] and event['reason'], 'decision_failure')
                decision += 1
            else:
                need(event['event'] in ('WAIT_RECEIVE','EOS'), 'unknown_event')
                validate_saved_arrival(state,event['after'],ex['task'],event['event'])
        else:
            need(event['decision_id'] == f'{ex["job_id"]}_D{decision:04d}', 'decision_identity')
            context = DecisionContext.from_dict(event['context']); bundle = CandidateBundle.from_dict(event['bundle'])
            resolve_choice(context,None,event['observation'],bundle,ex['config'])
            need(context.data['local_binding']['job_id'] == ex['job_id'] and
                 context.data['local_binding']['decision_id'] == event['decision_id'], 'context_slot')
            need(context.data['model_state']['memories'] == [] and
                 (context.data['request_body'] is None or context.data['request_body']['state']['memories'] == []), 'memory_forbidden')
            if decision == seed['decision']:
                for key in ('before','observation','bundle','context','selection','proposed_action'):
                    need(event[key] == first[key], 'exact_first_action_or_pool')
            selected = event['selection']
            if decision != seed['decision'] and selected is not None and ex['version'] != JM_PAIR_DRIVER_EXECUTION:
                need(selected['source'] == ('singleton' if event['route'] == 'SINGLETON_BYPASS' else remote_source),
                     'production_selection_source')
            if selected is not None:
                validate_schema('selection_result',selected)
                need(selected['local_binding_digest'] == digest(context.data['local_binding']), 'selection_binding')
                if selected['status'] in ('selected','singleton'):
                    candidate = resolve_choice(context,selected['selected_display_id'],event['observation'],bundle,ex['config'])
                    need(candidate['candidate_id'] == selected['selected_candidate_id'] and
                         event['proposed_action'] == action_for(event['observation'],event['bundle']['physical_candidates'],candidate), 'exact_action')
                    if event['monitor'] is not None:
                        validate_monitor(event['monitor'],state,candidate,event,ex['config'],require_stable=event['event']=='PLACE')
                        if event is not cp['pending_event'] and event['monitor']['status'] in TERMINATIONS:
                            need(event['reason'] == TERMINATIONS[event['monitor']['status']], 'monitor_stop_reason')
            if event['event'] == 'PLACE':
                need(selected is not None and selected['status'] in ('selected','singleton') and
                     event['monitor'] is not None and event['monitor']['status'] == 'STABLE'
                     and event['action'] == event['proposed_action'], 'place_without_stable_selection')
                validate_saved_place(state,event['after'],candidate)
            else:
                need(event['after'] == state and event['action'] is None, 'failure_mutated_state')
            if event is not cp['pending_event']:
                decision += 1
        state = event['after']; invariant(state)
    need(all_events and state == cp['state'] and decision == cp['decision'], 'checkpoint_progress')
    need(cp['cursor'] == state['arrival_count'] and state['arrived_ids'] ==
         [item['item_id'] for item in ex['task']['items'][:cp['cursor']]], 'arrival_cursor')
    pending = cp['pending_event']; phase = cp['phase']
    need((pending is None) == (phase in ('READY','TERMINATED')), 'pending_phase')
    if pending:
        need((pending['selection'] is None) == (phase == 'DECISION_READY') and
             (pending['monitor'] is not None) == (phase in ('MONITORED','COMMITTED')) and
             (pending['event'] == 'PLACE') == (phase == 'COMMITTED'), 'pending_facts')
    need((cp['reason'] is not None) == (phase == 'TERMINATED' or
         (phase == 'COMMITTED' and cp['reason'] == 'EVALUATION_ERROR')), 'termination_phase')
    _CHECKED_CHECKPOINTS[cache_key] = True
    if len(_CHECKED_CHECKPOINTS) > 512:
        del _CHECKED_CHECKPOINTS[next(iter(_CHECKED_CHECKPOINTS))]


class PairLedger(RequestLedger):
    context_version = 'jev_decision_context_v13'
    ledger_version = 'jev_jm_pair_constructed_requests_v2'

    def __init__(self,root,execution,*,hook=None):
        self.execution = copy.deepcopy(execution)
        need(Path(root).resolve() == Path(execution['storage_root'])/'ledger', 'ledger_root')
        need((Path(root)/'requests.json').is_file(), 'missing_request_ledger')
        need(read(Path(root)/'anchor.json') == authorization(execution), 'ledger_slot_anchor')
        super().__init__(root,max_sends=17,hook=hook)

    def identity(self,context,job_id,decision_id):
        from .context import validate_context
        validate_context(context,config=self.execution['config'])
        need(job_id == self.execution['job_id'] and decision_id.startswith(job_id+'_D')
             and decision_id[len(job_id)+2:].isdigit() and int(decision_id[len(job_id)+2:]) >= 1, 'ledger_decision_slot')
        need(context.data['model_state']['memories'] == [], 'ledger_memory')
        return super().identity(context,job_id,decision_id)

    def _save(self, data):
        # Independent append-only snapshots witness every RequestLedger state.
        # A damaged requests file cannot erase a spent send or become INTENT.
        # An interruption between these two files is refused, never resent.
        data['record_digest'] = digest({k:v for k,v in data.items() if k != 'record_digest'})
        paths = sorted((self.root/'send_stages').glob('*.json'))
        need(bool(paths), 'missing_send_evidence')
        previous = read(paths[-1])
        row = seal({'version':'jev_jm_pair_constructed_send_stage_v1','scope':SCOPE,
            'execution_digest':digest(self.execution),'authorization_digest':digest(authorization(self.execution)),
            'sequence':len(paths),'previous_digest':digest(previous),'requests_snapshot':copy.deepcopy(data)})
        write(self.root/'send_stages'/f'{len(paths):06d}.json',row)
        write(self.path,data)

    def _send_evidence(self, data):
        paths = sorted((self.root/'send_stages').glob('*.json'))
        need(bool(paths), 'missing_send_evidence')
        previous = digest(authorization(self.execution)); last = None
        for i,path in enumerate(paths):
            row = read(path); validate_schema(row['version'],row); sealed(row)
            need(row['version'] == 'jev_jm_pair_constructed_send_stage_v1'
                 and path.name == f'{i:06d}.json' and row['sequence'] == i
                 and row['previous_digest'] == previous and row['execution_digest'] == digest(self.execution)
                 and row['authorization_digest'] == digest(authorization(self.execution)), 'send_evidence_chain')
            snapshot = row['requests_snapshot']; sealed(snapshot)
            if last is None:
                need(snapshot == seal({'version':self.ledger_version,'max_sends':17,'requests':[]}), 'send_evidence_initial')
            else:
                before, after = last['requests'], snapshot['requests']
                need(len(after) in (len(before),len(before)+1), 'send_evidence_progress')
                changed = [j for j in range(len(before)) if before[j] != after[j]]
                need((len(after) == len(before)+1 and not changed and
                      [h['state'] for h in after[-1]['history']] == ['INTENT']) or
                     (len(after) == len(before) and len(changed) == 1), 'send_evidence_progress')
                for j in changed:
                    a,b = before[j],after[j]
                    need(b['history'][:-1] == a['history'] and
                         all(a[k] == b[k] for k in a if k not in
                             ('state','history','send_started','transport','transport_digest','selection','selection_digest')),
                         'send_evidence_rollback')
                    need(not a['send_started'] or b['send_started'], 'send_evidence_rollback')
                    for key in ('transport','transport_digest','selection','selection_digest'):
                        need(a[key] is None or a[key] == b[key], 'send_evidence_overwrite')
            last = snapshot; previous = digest(row)
        need(data == last, 'request_send_evidence_mismatch')

    def _load(self):
        need(read(self.root/'anchor.json') == authorization(self.execution), 'ledger_slot_anchor')
        data = super()._load()
        self._send_evidence(data)
        for row in data['requests']:
            context = DecisionContext.from_dict(read(self.root/'contexts'/(row['decision_id']+'.json')))
            expected = self.identity(context,row['job_id'],row['decision_id'])
            need(row['origin'] == 'test_double' and row['model'] == self.execution['config']['model']
                 and all(row[k] == v for k,v in expected.items()), 'saved_request_identity')
            need(read(self.root/'reservations'/(row['decision_id']+'.json')) == self.reservation(context,row['decision_id']), 'reservation_slot')
            need(row['send_started'] is (row['state'] != 'INTENT') and
                 [h['state'] for h in row['history']][0] == 'INTENT', 'saved_send_state')
            history = [event['state'] for event in row['history']]
            transitions = {'INTENT':('SENDING',),'SENDING':('RESPONSE_SAVED','UNKNOWN_SEND','FAILED'),
                'RESPONSE_SAVED':('SELECTION_SAVED','RESPONSE_SAVED'),'SELECTION_SAVED':(),
                'UNKNOWN_SEND':('UNKNOWN_SEND',),'FAILED':('FAILED',)}
            need(history[-1] == row['state'] and history.count('SENDING') == int(row['send_started'])
                 and all(current in transitions.get(previous,()) for previous,current in zip(history,history[1:])), 'request_history')
            if row['state'] in ('INTENT','SENDING'):
                need(row['transport'] is None and row['selection'] is None, 'unsaved_response_state')
            else:
                expected_status = 'UNKNOWN_IN_FLIGHT' if row['state']=='UNKNOWN_SEND' else 'OK'
                need(row['transport'] is not None and
                     (row['state']=='FAILED' or row['transport']['status']==expected_status), 'transport_state')
            if row['selection'] is not None:
                from .selector import parse_response
                need(parse_response(context,row,self.execution['config']).data == row['selection'], 'saved_selection')
        by_id = {row['decision_id']:row for row in data['requests']}
        receipts = {}
        for path in (self.root/'invocations').glob('*.json'):
            receipt = read(path); validate_schema('jev_jm_pair_constructed_invocation_v1',receipt); sealed(receipt)
            did = path.stem
            need(did in by_id and receipt['decision_id'] == did, 'invocation_orphan')
            row = by_id[did]
            need(receipt['execution_digest'] == digest(self.execution) and
                 receipt['authorization_digest'] == digest(authorization(self.execution)) and
                 receipt['request_identity'] == {k:row[k] for k in self.identity(
                     DecisionContext.from_dict(read(self.root/'contexts'/(did+'.json'))),row['job_id'],did)} and
                 row['send_started'], 'invocation_identity')
            if row['state'] in ('RESPONSE_SAVED','SELECTION_SAVED','FAILED') and row['transport']['status'] != 'UNKNOWN_IN_FLIGHT':
                need(receipt['completion'] == 'RETURNED' and receipt['outcome_digest'] == row['transport_digest'], 'invocation_outcome')
            receipts[did] = receipt
        need(all(row['decision_id'] in receipts for row in data['requests']
                 if row['state'] in ('RESPONSE_SAVED','SELECTION_SAVED','FAILED') and
                 row['transport']['status'] != 'UNKNOWN_IN_FLIGHT'), 'missing_invocation')
        self.invocations = receipts
        return data

    def reservation(self,context,did):
        return {'scope':SCOPE,'authorization_digest':digest(authorization(self.execution)),
                'execution_digest':digest(self.execution),**self.identity(context,self.execution['job_id'],did)}

    def admit_request(self,job_id,decision_id):
        need(not any(row['state'] in ('SENDING','UNKNOWN_SEND','FAILED') or
             (row['selection'] is not None and row['selection']['status'] != 'selected') for row in self.data['requests']), 'ledger_stopped')

    def admit_send(self,row):
        need(self.execution['real_calls_authorized'] == 0 and self.execution['max_sends'] == 17, 'ledger_budget')
        need(row['state'] == 'INTENT' and row['send_started'] is False, 'unsafe_send')
        self.admit_request(row['job_id'],row['decision_id'])

    def request(self,context,job_id,decision_id,transport):
        self.identity(context,job_id,decision_id); validate_transport(transport)
        with exclusive(self.root):
            self._load()
            for folder,value,stage in (('contexts',context.data,'CONTEXT_SAVED'),
                                      ('reservations',self.reservation(context,decision_id),'RESERVATION_SAVED')):
                path = self.root/folder/(decision_id+'.json')
                if path.exists():
                    need(read(path) == value, 'prepared_record_changed')
                else:
                    write(path,value)
                    if self.hook:self.hook(stage,{})
        ledger = self
        class WitnessedTransport:
            origin = transport.origin
            def complete(self,body):
                receipt = {'version':'jev_jm_pair_constructed_invocation_v1','scope':SCOPE,
                    'execution_digest':digest(ledger.execution),
                    'authorization_digest':digest(authorization(ledger.execution)),
                    'decision_id':decision_id,'request_identity':ledger.identity(context,job_id,decision_id)}
                try:
                    value = transport.complete(body)
                except Exception:
                    write(ledger.root/'invocations'/(decision_id+'.json'),seal(dict(receipt,
                        completion='RAISED',outcome_digest=None)))
                    raise
                write(ledger.root/'invocations'/(decision_id+'.json'),seal(dict(receipt,
                    completion='RETURNED',outcome_digest=digest(value))))
                return value
        return super().request(context,job_id,decision_id,WitnessedTransport())


def _transition(before,after):
    allowed = {'SELECTED':('MONITORED','TERMINATED'),'MONITORED':('COMMITTED','TERMINATED'),
               'COMMITTED':('READY','COMMITTED'),'READY':('READY','DECISION_READY','TERMINATED'),
               'DECISION_READY':('DECISION_READY','SELECTED','TERMINATED'),'TERMINATED':('TERMINATED',)}
    need(after['phase'] in allowed[before['phase']], 'stage_transition')
    need(after['events'][:len(before['events'])] == before['events'], 'events_overwritten')
    pending = before['pending_event']
    if pending and before['phase'] in ('SELECTED','MONITORED','COMMITTED'):
        matches = [event for event in after['events'] + ([after['pending_event']] if after['pending_event'] else [])
                   if event.get('decision_id') == pending['decision_id']]
        need(len(matches) == 1, 'lost_selected_event')
        for key in ('before','observation','bundle','context','selection','proposed_action'):
            need(matches[0][key] == pending[key], 'selection_overwritten')
        if pending['monitor'] is not None:
            need(matches[0]['monitor'] == pending['monitor'], 'monitor_overwritten')


def validate_saved(ex):
    """Saved records only; no replay, selection, monitor or commit dispatch."""
    root = Path(ex['storage_root']); activation = read(root/'activation.json'); sealed(activation,'activation')
    initial = initial_checkpoint(ex)
    need(activation['execution_digest'] == digest(ex) and activation['authorization'] == authorization(ex)
         and activation['initial_checkpoint'] == initial
         and activation['inherited_prefix'] == ex['material']['inherited_prefix'], 'activation_identity')
    ledger = PairLedger(root/'ledger',ex); rows = ledger._load()['requests']
    cp = initial; previous = digest(activation); paths = sorted((root/'stages').glob('*.json'))
    heads = [{'sequence':0,'digest':previous}]
    for i,path in enumerate(paths,1):
        row = read(path); sealed(row,'journal')
        need(path.name == f'{i:06d}.json' and row['sequence'] == i and row['previous_digest'] == previous
             and row['execution_digest'] == digest(ex), 'journal_chain')
        nxt = row['checkpoint']; validate_checkpoint(nxt,ex); _transition(cp,nxt)
        cp = nxt; previous = digest(row)
        heads.append({'sequence':i,'digest':previous})
    head = read(root/'checkpoint_head.json')
    # A single durable tail is the only legal split write: the writer advances
    # head after each journal append. Validate the ENTIRE chain before accepting
    # it. Missing, forged, future or more distant heads remain evidence loss.
    need(head == heads[-1] or (len(heads)>1 and head == heads[-2]), 'journal_head')
    events = {event['decision_id']:event for event in cp['events'] + ([cp['pending_event']] if cp['pending_event'] else [])
              if event.get('context') and event['context']['route'] == 'CHOICE_REQUIRED' and
              (not event['selection'] or event['selection']['source'] != 'FORCED_FROM_FROZEN_POOL')}
    contexts = {path.stem:read(path) for path in (root/'ledger/contexts').glob('*.json')}
    reservations = {path.stem:read(path) for path in (root/'ledger/reservations').glob('*.json')}
    need(set(contexts) <= set(events) and set(reservations) <= set(contexts), 'unexplained_ledger_progress')
    for did,context in contexts.items():
        need(context == events[did]['context'], 'saved_context_changed')
        ready = cp['phase'] == 'DECISION_READY' and events[did] is cp['pending_event']
        need(did in reservations or ready, 'missing_reservation')
        if did in reservations:
            need(reservations[did] == ledger.reservation(DecisionContext.from_dict(context),did), 'reservation_slot')
    by_id = {row['decision_id']:row for row in rows}
    need(set(by_id) <= set(events), 'orphan_request')
    for did,event in events.items():
        ready = cp['phase'] == 'DECISION_READY' and event is cp['pending_event']
        if event['selection'] is not None:
            need(did in by_id and by_id[did]['selection'] == event['selection'] and did in contexts, 'missing_selected_request')
        if did in by_id:
            need(ready or by_id[did]['selection'] == event['selection'], 'request_ahead_of_checkpoint')
    started = (root/'started.json').exists()
    if started:
        need(read(root/'started.json') == {'execution_digest':digest(ex),'scope':SCOPE}, 'started_identity')
    else:
        need(not paths and not rows and not contexts, 'unstarted_progress')
    if (root/'episode.json').exists():
        episode = read(root/'episode.json')
        need(episode['checkpoint'] == cp and episode['events'] == cp['events'] and episode['final_state'] == cp['state'], 'episode_changed')
    return {'checkpoint':cp,'sequence':len(paths),'previous_digest':previous,'requests':rows,
            'head_repair':heads[-1] if head != heads[-1] else None,
            'confirmed_test_double_calls':len(ledger.invocations),
            'started':started,'status':'NOT_RUN' if not started else 'TERMINATED' if cp['phase']=='TERMINATED' else 'RUNNING'}


def _initialize(schedule):
    root = Path(schedule['storage_root']); anchor = root/'schedule.json'
    if anchor.exists():
        need(read(anchor) == schedule, 'schedule_anchor')
        # Missing activations after a recorded schedule are evidence loss, never
        # permission to initialize a spent slot again.
        for ex in schedule['executions']:
            need((Path(ex['storage_root'])/'activation.json').exists(), 'missing_slot_activation')
        return
    need(not any(path.name != '.writer.lock' for path in root.iterdir()), 'nonempty_batch_root')
    # Each activation/head/empty ledger is durable before the schedule anchor.
    # Partial initialization is refused on restart; it never silently resets.
    for ex in schedule['executions']:
        location = Path(ex['storage_root'])
        activation = seal({'version':'jev_jm_pair_constructed_activation_v2','scope':SCOPE,
            'execution_digest':digest(ex),'authorization':authorization(ex),'initial_checkpoint':initial_checkpoint(ex),
            'inherited_prefix':copy.deepcopy(ex['material']['inherited_prefix'])})
        write(location/'activation.json',activation)
        write(location/'checkpoint_head.json',{'sequence':0,'digest':digest(activation)})
        write(location/'ledger/anchor.json',authorization(ex))
        empty = seal({'version':PairLedger.ledger_version,'max_sends':17,'requests':[]})
        write(location/'ledger/send_stages/000000.json',seal({
            'version':'jev_jm_pair_constructed_send_stage_v1','scope':SCOPE,
            'execution_digest':digest(ex),'authorization_digest':digest(authorization(ex)),
            'sequence':0,'previous_digest':digest(authorization(ex)),'requests_snapshot':empty}))
        write(location/'ledger/requests.json',empty)
    write(anchor,schedule)


def _run_slot(ex, runtime, transport, *, on_checkpoint=None, ledger_hook=None):
    root = Path(ex['storage_root'])
    with exclusive(root):
        saved = validate_saved(ex)
        ledger = PairLedger(root/'ledger',ex,hook=ledger_hook)
        selector = PackagingRemoteSelector(ex['config'],ledger,ex['job_id'],transport)
        validate_route(ex,ex['task'],ex['config'],ex['job_id'],selector,runtime)
        if saved['status'] == 'NOT_RUN':
            write(root/'started.json',{'execution_digest':digest(ex),'scope':SCOPE})
            if on_checkpoint:on_checkpoint(ex['slot'],copy.deepcopy(saved['checkpoint']))
        def persist(cp):
            validate_checkpoint(cp,ex)
            if cp == saved['checkpoint']:return
            _transition(saved['checkpoint'],cp)
            sequence = saved['sequence']+1
            row = seal({'version':'jev_jm_pair_constructed_journal_v2','scope':SCOPE,'sequence':sequence,
                'previous_digest':saved['previous_digest'],'execution_digest':digest(ex),'checkpoint':cp})
            write(root/'stages'/f'{sequence:06d}.json',row)
            write(root/'checkpoint_head.json',{'sequence':sequence,'digest':digest(row)})
            saved.update(checkpoint=copy.deepcopy(cp),sequence=sequence,previous_digest=digest(row))
            if on_checkpoint:on_checkpoint(ex['slot'],copy.deepcopy(cp))
        from .episode import run_episode
        episode = run_episode(ex['task'],selector,ex['config'],job_id=ex['job_id'],method='jev_no_memory',
            resume=saved['checkpoint'],training_fork=ex,on_checkpoint=persist,constructed_runtime=runtime)
        write(root/'episode.json',episode)
        return episode


def cancellation_points(schedule):
    points = []
    for ex in schedule['executions']:
        saved = validate_saved(ex)
        points.append({'slot':ex['slot'],'allocation_id':ex['allocation_id'],'execution_digest':digest(ex),
            'sequence':saved['sequence'],'journal_digest':saved['previous_digest'],
            'checkpoint_digest':digest(saved['checkpoint']),'phase':saved['checkpoint']['phase'],
            'status':saved['status']})
    return points


def _saved_batch(schedule):
    """Read the durable summary before it can be overwritten or dispatch resumes."""
    path = Path(schedule['storage_root'])/'batch_state.json'
    if not path.exists():return None
    value = read(path); sealed(value,'batch')
    need(value['schedule_digest'] == digest(schedule) and
         [(row['slot'],row['allocation_id']) for row in value['slots']] ==
         [(ex['slot'],ex['allocation_id']) for ex in schedule['executions']], 'batch_summary_identity')
    cancelled = value['status'] == 'CANCELLED'
    need(cancelled == (value['cancellation_digest'] is not None) and
         sum(row['status'] == 'CANCELLED' for row in value['slots']) == int(cancelled),
         'cancellation_summary_state')
    return value


def _cancellation(schedule, *, summary=None):
    if summary is None:summary = _saved_batch(schedule)
    path = Path(schedule['storage_root'])/'cancellation.json'
    if not path.exists():
        need(summary is None or summary['cancellation_digest'] is None, 'missing_cancellation')
        return None
    value = read(path); validate_schema('jev_jm_pair_constructed_cancellation_v1',value); sealed(value)
    points = cancellation_points(schedule)
    need(value['schedule_digest'] == digest(schedule) and value['points'] == points, 'cancellation_identity')
    active = next((point['slot'] for point in points if point['status'] != 'TERMINATED'),None)
    need(active is not None and active == value['slot'], 'cancellation_point')
    if summary is not None:
        if summary['status'] == 'CANCELLED':
            need(summary['cancellation_digest'] == digest(value), 'cancellation_summary_digest')
        else:
            # Marker is written first. A missing or older IN_PROGRESS summary
            # can be recovered ONLY from this fully validated same-point record.
            # COMPLETE / technical results conflict with a saved cancellation.
            need(summary['status'] == 'IN_PROGRESS', 'cancellation_summary_conflict')
    return value


def _not_run_slot(ex):
    return {'slot':ex['slot'],'allocation_id':ex['allocation_id'],
        'status':'NOT_RUN','reason':None,'technical_stop':False,
        'proposed_max_sends':17,'inherited_commits':1,'new_commits':0,'real_calls':0,
        'send_quota_used':0,'confirmed_test_double_calls':0,'test_double_calls':0,
        'unknown_send_count':0,'unconfirmed_send_count':0}


def _matches_saved_prefix(claimed, current, executions):
    if claimed == current:
        return True
    # The driver writes progress summaries at slot boundaries. An older one
    # contains exact finished rows, followed by the untouched slot baselines.
    unstarted = [_not_run_slot(ex) for ex in executions]
    finished = next(i for i, row in enumerate(current) if row['status'] != 'TERMINATED')
    return any(claimed == current[:i] + unstarted[i:] for i in range(finished + 1))


def batch_result(schedule):
    slots = []; stopped = False; unfinished = False
    summary = _saved_batch(schedule)
    cancellation = _cancellation(schedule,summary=summary)
    marker_path = Path(schedule['storage_root'])/'technical_stop.json'
    marker = read(marker_path) if marker_path.exists() else None
    if marker is not None:
        sealed(marker)
        need(set(marker) == {'scope','schedule_digest','slot','reason','exception_type','record_digest'}
             and marker['scope'] == SCOPE and marker['schedule_digest'] == digest(schedule)
             and marker['slot'] in SEQUENCE, 'technical_marker_identity')
    for ex in schedule['executions']:
        saved = validate_saved(ex); cp = saved['checkpoint']; rows = saved['requests']
        reason = cp['reason']; unknown = any(row['state'] in ('SENDING','UNKNOWN_SEND') for row in rows)
        marked = marker is not None and marker['slot'] == ex['slot']
        reason = marker['reason'] if marked else reason
        technical = marked or unknown or (reason is not None and reason not in VALID_REASONS)
        if unfinished:
            need(saved['status'] == 'NOT_RUN', 'out_of_order_progress')
        unfinished = unfinished or saved['status'] != 'TERMINATED'
        if stopped:
            need(saved['status'] == 'NOT_RUN', 'progress_after_technical_stop')
        stopped = stopped or technical
        quota = sum(row['send_started'] for row in rows)
        confirmed = saved['confirmed_test_double_calls']; unconfirmed = quota-confirmed
        slots.append(dict(_not_run_slot(ex),
            status='STOP_TECHNICAL' if technical else saved['status'],
            reason='UNKNOWN_SEND' if unknown else reason,technical_stop=technical,
            send_quota_used=quota,confirmed_test_double_calls=confirmed,
            test_double_calls='UNKNOWN' if unconfirmed else confirmed,
            unknown_send_count=sum(row['state'] in ('SENDING','UNKNOWN_SEND') for row in rows),
            unconfirmed_send_count=unconfirmed,
            new_commits=sum(e['event']=='PLACE' for e in cp['events']) + int(cp['phase']=='COMMITTED')))
    need(sum(row['send_quota_used'] for row in slots) <= 68, 'global_budget')
    if cancellation is not None:
        need(not stopped, 'cancellation_technical_conflict')
        if summary is not None and summary['status'] == 'IN_PROGRESS':
            need(_matches_saved_prefix(summary['slots'],slots,schedule['executions']),
                 'cancellation_summary_conflict')
        slots[SEQUENCE.index(cancellation['slot'])].update(status='CANCELLED',reason='CANCELLED')
    result = seal({'version':'jev_jm_pair_constructed_batch_v2','scope':SCOPE,'schedule_digest':digest(schedule),
        'status':'STOP_TECHNICAL' if stopped else 'CANCELLED' if cancellation else 'COMPLETE' if all(row['status']=='TERMINATED' for row in slots) else 'IN_PROGRESS',
        'cancellation_digest':digest(cancellation) if cancellation else None,
        'slots':slots,'planned_slots':4,'proposed_max_sends':68,'real_calls_authorized':0,'real_calls':0,
        'formal_metrics':'NOT_RUN','research_result':'NOT_RUN'})
    if cancellation is not None and summary is not None and summary['status'] == 'CANCELLED':
        need(result == summary, 'cancellation_summary_changed')
    return result


def run_batch(schedule, *, evidence_root, runtime, transport, on_checkpoint=None, ledger_hook=None,
              cancellation_reason=None):
    """Exactly the registered four slots, in order; local doubles only."""
    validate_schedule(schedule,evidence_root=evidence_root)
    need(isinstance(runtime,ConstructedRuntime) and runtime.spec == schedule['executions'][0]['test_double_spec'], 'runtime_double_identity')
    validate_transport(transport)
    root = Path(schedule['storage_root']); root.mkdir(parents=True,exist_ok=True)
    with exclusive(root):
        _initialize(schedule)
        result = batch_result(schedule)
        # Admission above checks all four slots before any repair or dispatch.
        # Head repair changes the cache pointer only; the durable tail wins.
        for ex in schedule['executions']:
            saved = validate_saved(ex)
            if saved['head_repair'] is not None:
                write(Path(ex['storage_root'])/'checkpoint_head.json',saved['head_repair'])
        if cancellation_reason is not None and result['status'] != 'CANCELLED':
            need(type(cancellation_reason) is str and bool(cancellation_reason.strip()), 'cancellation_reason')
            need(result['status'] == 'IN_PROGRESS', 'cancellation_not_in_progress')
            points = cancellation_points(schedule)
            write(root/'cancellation.json',seal({'version':'jev_jm_pair_constructed_cancellation_v1','scope':SCOPE,
                'schedule_digest':digest(schedule),
                'slot':next(point['slot'] for point in points if point['status'] != 'TERMINATED'),
                'reason':cancellation_reason,'points':points}))
            result = batch_result(schedule)
        if result['status'] == 'CANCELLED':
            write(root/'batch_state.json',result)
            validate_schema(result['version'],result)
            return result
        # Recover SENDING through the existing RequestLedger state machine once
        # before returning the durable UNKNOWN_SEND stop. No transport is called.
        for ex in schedule['executions']:
            saved = validate_saved(ex)
            for row in saved['requests']:
                if row['state'] == 'SENDING':
                    ledger = PairLedger(Path(ex['storage_root'])/'ledger',ex)
                    context = DecisionContext.from_dict(read(ledger.root/'contexts'/(row['decision_id']+'.json')))
                    ledger.request(context,ex['job_id'],row['decision_id'],transport)
        result = batch_result(schedule)
        if result['status'] != 'STOP_TECHNICAL':
            for ex in schedule['executions']:
                saved = validate_saved(ex)
                if saved['status'] != 'TERMINATED':
                    token = _ACTIVE_EXECUTION.set(digest(ex))
                    try:
                        _run_slot(ex,runtime,transport,on_checkpoint=on_checkpoint,ledger_hook=ledger_hook)
                    except Exception as exc:
                        # BaseException interruptions remain recoverable. Normal
                        # technical exceptions stop this batch without resetting
                        # any already durable phase or making another dispatch.
                        write(root/'technical_stop.json',seal({'scope':SCOPE,'schedule_digest':digest(schedule),
                            'slot':ex['slot'],'reason':getattr(exc,'code','CONSTRUCTED_RUNTIME_ERROR'),
                            'exception_type':type(exc).__name__}))
                    finally:
                        _ACTIVE_EXECUTION.reset(token)
                result = batch_result(schedule)
                write(root/'batch_state.json',result)
                if result['status'] == 'STOP_TECHNICAL':break
        write(root/'batch_state.json',result)
        validate_schema(result['version'],result)
        return result

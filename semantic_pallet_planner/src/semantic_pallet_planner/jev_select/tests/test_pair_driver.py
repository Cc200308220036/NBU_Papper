"""P01 driver construction only: explicit fixture ports, no physical/service calls."""
import copy
import json
from pathlib import Path
import shutil
import socket

import pytest

pytestmark = pytest.mark.legacy_archive

from semantic_pallet_planner.jev_select import packaging_pair_driver as d
from semantic_pallet_planner.jev_select.contracts import CandidateBundle, DecisionContext, digest, JevSelectError, validate_schema
from semantic_pallet_planner.jev_select.ledger import read, write
from semantic_pallet_planner.jev_select.transport import outcome

ROOT = Path(__file__).resolve().parents[5]
MATERIAL = ROOT/'semantic_pallet_planner/outputs/JEV_JM_DESC_PAIR_RECEIPT_FIX_20261201_01/api/pair_A.json'


class Crash(BaseException):
    pass


def floor_delta(state,candidate):
    """An explicitly synthetic state delta, never a feasibility determination."""
    after = copy.deepcopy(state)
    item = copy.deepcopy(next(row['item'] for row in state['pending_items'] if row['item']['item_id']==candidate['pick_item_id']))
    item.update(pose=copy.deepcopy(candidate['pose']),oriented_size_mm=list(candidate['oriented_size_mm']),
                supported_load_kg=0.0,support_fractions=[])
    after['placed_items'].append(item)
    after['pending_items'] = [row for row in after['pending_items'] if row['item']['item_id']!=candidate['pick_item_id']]
    after['placed_count'] += 1; after['event_index'] += 1
    return after


class Runtime(d.ConstructedRuntime):
    def __init__(self,mode='EMPTY',statuses=None):
        super().__init__({'version':'jm_pair_fixture_ports_v1','suffix_mode':mode,
                          'monitor_statuses':statuses or {},'policy':'FIXED_FIRST_LABEL_NO_MEMORY'})
        self.monitors=[];self.commits=[];self.inputs=[]

    def decision_inputs(self,state,task,config,job_id,did,**kwargs):
        # Only available boxes are used to make NEW synthetic suffix fixtures;
        # the original 48-candidate pool is loaded solely by the first-step gate.
        from semantic_pallet_planner.o4.extensions.e2.protocol import observation
        from semantic_pallet_planner.jev_select.packaging_runtime import build_context,no_policy
        from semantic_pallet_planner.jev_select.selector import bind_decision
        self.inputs.append(did)
        req = observation(state,task['instruction_text'],[]); policy = no_policy(req)
        candidates=[]
        count = {'EMPTY':0,'ONE_SINGLETON':1,'CHOICE':2,'ONE_CHOICE':2}[self.spec['suffix_mode']]
        if self.spec['suffix_mode'] in ('ONE_CHOICE','ONE_SINGLETON') and state['placed_count']>=3:count=0
        for i in range(count):
            template = copy.deepcopy(read(MATERIAL)['first_step']['candidate'])
            item = state['pending_items'][0]['item']
            fingerprint = digest({'fixture':True,'did':did,'index':i})
            template.update(candidate_id='E2_'+fingerprint[:16],candidate_fingerprint=fingerprint,
                pick_item_id=item['item_id'],oriented_size_mm=[item['dimensions_mm'][k] for k in ('length','width','height')],
                pose={'x_mm':float(i*10),'y_mm':0.0,'z_base_mm':0.0,'yaw_deg':0})
            candidates.append(template)
        bundle = CandidateBundle.from_dict({'version':'jev_candidate_bundle_v13',
            'observation_digest':req['observation_digest'],'candidate_backend':'e2_original_v1',
            'generator_config_digest':digest('CONSTRUCTED_SUFFIX_FIXTURE_NOT_GENERATED'),
            'physical_candidates':candidates,'selectable_candidates':candidates,
            'physical_digest':digest(candidates),'selectable_digest':digest(candidates),'generation_counts':[],
            'selectable_pool':'physical_feasible','policy_digest':digest(policy.data),
            'experiment_protocol':config['experiment_protocol'],'business_mode':config['business_mode']})
        context = bind_decision(build_context(config,req,bundle,policy),job_id,did,config=config)
        return req,policy,bundle,context

    def monitor_selected_action(self,state,candidate,event,config):
        from semantic_pallet_planner.jev_select.stability.monitor import binding
        self.monitors.append(event['decision_id'])
        status = next((status for slot,status in self.spec['monitor_statuses'].items()
                       if self.slots.get(event['context']['local_binding']['job_id']) == slot), 'STABLE')
        result = {'version':'jm_pair_monitor_double_v1','status':status,'scope':d.SCOPE}
        row = {'version':'selected_action_monitor_v1','binding':binding(state,candidate,event,config),
               'status':status,'result':result,'attempted':True,'committed':False,'result_digest':digest(result)}
        row['credential_digest'] = digest(row)
        d.validate_constructed_monitor(row,state,candidate,event,config)
        return row

    def commit_physical(self,state,regions,req,bundle,context,selection,config,*,monitor,monitor_event):
        candidate = d.resolve_constructed_display_id(context,selection.data['selected_display_id'],req,bundle,config)
        d.validate_constructed_monitor(monitor,state,candidate,monitor_event,config,require_stable=True)
        self.commits.append(monitor_event['decision_id'])
        return floor_delta(state,candidate)


class Transport:
    origin='test_double'
    scope='CONSTRUCTED_FAKE_TRANSPORT'
    def __init__(self,mode='OK'):
        self.mode=mode;self.calls=[]
    def complete(self,body):
        assert body['state']['memories']==[]
        self.calls.append(copy.deepcopy(body))
        if self.mode=='UNKNOWN':raise TimeoutError('LOCAL_DOUBLE_UNKNOWN_SEND')
        if self.mode=='ERROR':return outcome('PROVIDER_FAILURE',error='LOCAL_DOUBLE_FAILURE')
        if self.mode=='BAD':return outcome('OK',b'{}',http_status=200)
        labels=list(body['questions']['next_action']['criteria'])
        payload={'model':body['model'],'answers':{'next_action':{'type':'choice','choice':labels[0],
            'probabilities':{key:float(i==0) for i,key in enumerate(labels)},'confidence':1.0}}}
        return outcome('OK',json.dumps(payload).encode(),http_status=200,network_attempted=False)


@pytest.fixture(autouse=True)
def guards(monkeypatch):
    def forbidden(*args,**kwargs):pytest.fail('forbidden real generator/credential/solver/commit/replay')
    from semantic_pallet_planner.jev_select import transport,execution,episode,packaging_jev_v13
    from semantic_pallet_planner.jev_select.candidates import CandidateProvider
    from semantic_pallet_planner.jev_select.stability import exact_adapter,balance_adapter,monitor
    from semantic_pallet_planner.evaluation import state as evaluation_state
    monkeypatch.setattr(socket.socket,'connect',forbidden)
    monkeypatch.setattr(transport,'credential',forbidden)
    monkeypatch.setattr(CandidateProvider,'build',forbidden)
    monkeypatch.setattr(exact_adapter,'assess_candidate',forbidden)
    monkeypatch.setattr(balance_adapter,'assess_candidate',forbidden)
    monkeypatch.setattr(execution,'commit_physical',forbidden)
    monkeypatch.setattr(monitor,'monitor_selected_action',forbidden)
    monkeypatch.setattr(episode,'decision_inputs',forbidden)
    monkeypatch.setattr(packaging_jev_v13,'capture_start',forbidden)
    # Public suffix fixture serialization also uses an explicit floor-only
    # projection double, rather than applying a physical candidate.
    def shadow(state,candidate):
        item=copy.deepcopy(next(item for item in state['available_items'] if item['item_id']==candidate['pick_item_id']))
        item.update(pose=copy.deepcopy(candidate['pose']),oriented_size_mm=list(candidate['oriented_size_mm']),
                    supported_load_kg=0.0,support_fractions=[])
        return copy.deepcopy(state['placed_items'])+[item]
    monkeypatch.setattr(evaluation_state,'apply_candidate',shadow)


def prepare(tmp_path,runtime):
    schedule = d.freeze_schedule(tmp_path/'batch',evidence_root=ROOT,test_double_spec=runtime.spec)
    runtime.slots = {ex['job_id']:ex['slot'] for ex in schedule['executions']}
    return schedule


def run(schedule,runtime,transport=None,**kwargs):
    return d.run_batch(schedule,evidence_root=ROOT,runtime=runtime,transport=transport or Transport(),**kwargs)


def test_four_slots_exact_first_action_and_inherited_split(tmp_path):
    runtime=Runtime();s=prepare(tmp_path,runtime);transport=Transport()
    result=run(s,runtime,transport)
    assert result['status']=='COMPLETE' and result['planned_slots']==4
    assert [row['slot'] for row in result['slots']]==list(d.SEQUENCE)
    assert len({ex['allocation_id'] for ex in s['executions']})==4
    assert len({ex['storage_root'] for ex in s['executions']})==4
    assert len({ex['job_id'] for ex in s['executions']})==4
    assert len(runtime.monitors)==len(runtime.commits)==4 and transport.calls==[]
    for row,ex in zip(result['slots'],s['executions']):
        assert row['new_commits']==1 and row['inherited_commits']==1 and row['send_quota_used']==0
        cp=d.validate_saved(ex)['checkpoint'];first=cp['events'][0]
        assert first['selection']['model_call_count']==0 and first['selection']['attempt_ids']==[]
        assert first['proposed_action']['candidate_id']==d.archive.PAIR[ex['role']][0]
        assert len(first['bundle']['selectable_candidates'])==48
        activation=read(Path(ex['storage_root'])/'activation.json')
        assert activation['inherited_prefix']==ex['material']['inherited_prefix']
        assert activation['initial_checkpoint']['events']==[]
        assert first['context']['request_body']==ex['material']['retained']['context']['request_body']
        assert first['context']['model_state']['memories']==[]
    counts=len(runtime.monitors),len(runtime.commits),len(transport.calls)
    assert run(s,runtime,transport)==result
    assert counts==(len(runtime.monitors),len(runtime.commits),len(transport.calls))


@pytest.mark.parametrize('status,expected,later',[('UNSTABLE','PREDICTED_STATIC_INSTABILITY',3),
    ('UNASSESSABLE','STABILITY_UNASSESSABLE',0),('ERROR','STABILITY_MONITOR_ERROR',0)])
def test_failure_split_and_full_denominator(tmp_path,status,expected,later):
    runtime=Runtime(statuses={'A_R1':status});s=prepare(tmp_path,runtime)
    result=run(s,runtime)
    assert len(result['slots'])==4 and result['slots'][0]['reason']==expected
    assert result['slots'][0]['new_commits']==0
    assert sum(row['status']=='NOT_RUN' for row in result['slots'])==3-later
    assert len(runtime.commits)==later and len(runtime.monitors)==1+later
    cp=d.validate_saved(s['executions'][0])['checkpoint']
    assert cp['state']==s['executions'][0]['material']['retained']['state']


@pytest.mark.parametrize('phase',['SELECTED','MONITORED','COMMITTED','READY','DECISION_READY','TERMINATED'])
def test_saved_stage_recovery_never_reselect_monitor_overwrite_or_recommit(tmp_path,phase):
    runtime=Runtime();s=prepare(tmp_path,runtime);transport=Transport();hit=[]
    def checkpoint(slot,cp):
        if slot=='A_R1' and cp['phase']==phase and not hit:
            hit.append(phase);raise Crash()
    with pytest.raises(Crash):run(s,runtime,transport,on_checkpoint=checkpoint)
    assert hit
    saved=d.validate_saved(s['executions'][0]);frozen=copy.deepcopy(saved['checkpoint'])
    result=run(s,runtime,transport)
    assert result['status']=='COMPLETE' and not transport.calls
    assert len(runtime.commits)==len(runtime.monitors)==4
    final=d.validate_saved(s['executions'][0])['checkpoint']
    if frozen['pending_event'] and frozen['pending_event']['monitor']:
        assert final['events'][0]['monitor']==frozen['pending_event']['monitor']


@pytest.mark.parametrize('phase',['CONTEXT_SAVED','RESERVATION_SAVED','INTENT','SENDING','RESPONSE_SAVED','SELECTION_SAVED'])
def test_request_stage_recovery_and_unknown_send_stop(tmp_path,phase):
    runtime=Runtime(mode='ONE_CHOICE');s=prepare(tmp_path,runtime);transport=Transport();hit=[]
    def ledger(stage,row):
        if stage==phase and not hit:hit.append(stage);raise Crash()
    with pytest.raises(Crash):run(s,runtime,transport,ledger_hook=ledger)
    assert hit
    result=run(s,runtime,transport)
    if phase=='SENDING':
        assert result['status']=='STOP_TECHNICAL' and result['slots'][0]['reason']=='UNKNOWN_SEND'
        assert [row['status'] for row in result['slots'][1:]]==['NOT_RUN']*3
        assert transport.calls==[]
        rows=read(Path(s['executions'][0]['storage_root'])/'ledger/requests.json')['requests']
        assert rows[0]['state']=='UNKNOWN_SEND' and rows[0]['send_started'] is True
        assert rows[0]['selection'] is None
    else:
        assert result['status']=='COMPLETE'
        assert [row['send_quota_used'] for row in result['slots']]==[1]*4
        assert len(transport.calls)==4
        assert len(runtime.commits)==len(runtime.monitors)==8
    counts=len(transport.calls),len(runtime.monitors),len(runtime.commits)
    run(s,runtime,transport)
    assert counts==(len(transport.calls),len(runtime.monitors),len(runtime.commits))


@pytest.mark.parametrize('mode',['UNKNOWN','ERROR','BAD'])
def test_transport_technical_failure_stops_remaining_slots(tmp_path,mode):
    runtime=Runtime(mode='CHOICE');s=prepare(tmp_path,runtime);transport=Transport(mode)
    result=run(s,runtime,transport)
    assert result['status']=='STOP_TECHNICAL' and len(transport.calls)==1
    assert [row['status'] for row in result['slots'][1:]]==['NOT_RUN']*3
    assert len(runtime.commits)==1
    run(s,runtime,transport);assert len(transport.calls)==1


def test_singletons_use_no_send_but_monitor_each_action(tmp_path):
    runtime=Runtime(mode='ONE_SINGLETON');s=prepare(tmp_path,runtime);transport=Transport()
    result=run(s,runtime,transport)
    assert result['status']=='COMPLETE' and transport.calls==[]
    assert len(runtime.monitors)==len(runtime.commits)==8


def test_proposed_17_each_68_total_with_local_doubles(tmp_path):
    runtime=Runtime(mode='CHOICE');s=prepare(tmp_path,runtime);transport=Transport()
    result=run(s,runtime,transport)
    assert result['status']=='COMPLETE' and result['proposed_max_sends']==68
    assert [row['send_quota_used'] for row in result['slots']]==[17]*4
    assert len(transport.calls)==68 and len(runtime.commits)==len(runtime.monitors)==72
    for ex in s['executions']:
        cp=d.validate_saved(ex)['checkpoint']
        assert cp['state']['placed_count']==19 and cp['cursor']==19


@pytest.mark.parametrize('field',['runtime_identity','config','material','allocation_id','max_sends','storage_root','slot'])
def test_resealed_wrong_run_identity_action_root_and_budget_refused_before_writes(tmp_path,field):
    runtime=Runtime();s=prepare(tmp_path,runtime);ex=s['executions'][0]
    if field=='runtime_identity':ex[field]['policy_sha256']='0'*64
    elif field=='config':ex[field]['display_order_seed']+=1
    elif field=='material':ex[field]['first_step']['candidate']['pose']['x_mm']+=1
    elif field=='max_sends':ex[field]=18
    else:ex[field]='changed'
    d.seal(ex);d.seal(s)
    with pytest.raises(JevSelectError):run(s,runtime)
    assert not (tmp_path/'batch').exists() and runtime.monitors==[] and runtime.commits==[]


def test_budget_cannot_move_between_slots_or_total(tmp_path):
    runtime=Runtime();s=prepare(tmp_path,runtime)
    s['executions'][0]['max_sends']=16;s['executions'][1]['max_sends']=18
    for ex in s['executions']:d.seal(ex)
    d.seal(s)
    with pytest.raises(JevSelectError):run(s,runtime)
    assert not (tmp_path/'batch').exists()


@pytest.mark.parametrize('target',['activation','ledger','checkpoint','monitor','first_action','authorization','head','missing_journal_and_head','missing_ledger','missing_activation'])
def test_saved_cross_slot_resealed_tamper_and_missing_progress_rejected(tmp_path,target):
    runtime=Runtime();s=prepare(tmp_path,runtime)
    run(s,runtime)
    first=Path(s['executions'][0]['storage_root']);other=Path(s['executions'][1]['storage_root'])
    if target=='activation':shutil.copyfile(other/'activation.json',first/'activation.json')
    elif target=='ledger':shutil.copytree(other/'ledger',first/'ledger',dirs_exist_ok=True)
    elif target in ('checkpoint','monitor','first_action'):
        path=first/'stages/000001.json';row=read(path)
        if target=='checkpoint':row['checkpoint']['job_id']=s['executions'][1]['job_id']
        elif target=='monitor':row['checkpoint']['pending_event']['monitor']['status']='UNSTABLE'
        else:row['checkpoint']['pending_event']['proposed_action']['candidate_id']=d.archive.PAIR['B'][0]
        d.seal(row['checkpoint']);d.seal(row);write(path,row)
    elif target=='authorization':
        path=first/'ledger/anchor.json';row=read(path);row['maximum_test_double_sends']=18;d.seal(row);write(path,row)
    elif target=='head':(first/'checkpoint_head.json').unlink()
    elif target=='missing_journal_and_head':
        shutil.rmtree(first/'stages');(first/'checkpoint_head.json').unlink()
    elif target=='missing_ledger':(first/'ledger/requests.json').unlink()
    elif target=='missing_activation':(first/'activation.json').unlink()
    before={str(path):path.read_bytes() for path in (tmp_path/'batch').rglob('*') if path.is_file()}
    with pytest.raises(JevSelectError):run(s,runtime)
    assert before=={str(path):path.read_bytes() for path in (tmp_path/'batch').rglob('*') if path.is_file()}


def test_local_authorization_rejects_real_permit_and_transport(tmp_path):
    runtime=Runtime();s=prepare(tmp_path,runtime);ex=s['executions'][0];auth=d.authorization(ex)
    validate_schema(auth['version'],auth)
    assert auth['real_calls_authorized']==0 and 'authorized' not in auth
    with pytest.raises(JevSelectError):validate_schema('jm_v13_execution',ex)
    for kind in ('jm_v13_start','jm_v13_journal','checkpoint_v13'):
        with pytest.raises(JevSelectError):validate_schema(kind,auth)
    real=Transport();real.origin='jev'
    with pytest.raises(JevSelectError):run(s,runtime,real)
    assert not (tmp_path/'batch').exists()


def test_old_production_guards_unchanged():
    base=Path('semantic_pallet_planner/src/semantic_pallet_planner/jev_select')
    for name in ('packaging_jev_v13.py','packaging_offline_pair.py','packaging_archive_prefix.py','stability/monitor.py','execution.py'):
        assert (ROOT/base/name).read_bytes()==d.subprocess.check_output(['git','show','827d8c25d:'+str(base/name)],cwd=ROOT)


def test_archive_original_change_refused_without_creating_run(tmp_path):
    # Entire root need not be copied: the first pinned missing payload is enough
    # to prove the driver never initializes a run on incomplete evidence.
    runtime=Runtime()
    with pytest.raises((OSError,JevSelectError)):
        d.freeze_schedule(tmp_path/'batch',evidence_root=tmp_path/'absent',test_double_spec=runtime.spec)
    assert not (tmp_path/'batch').exists()


def test_commit_then_evaluation_error_stops_without_duplicate_commit(tmp_path):
    class EvaluationError(Runtime):
        def evaluate_committed_state(self,*args,**kwargs):raise ValueError('LOCAL_EVALUATION_ERROR')
    runtime=EvaluationError();s=prepare(tmp_path,runtime)
    result=run(s,runtime)
    assert result['status']=='STOP_TECHNICAL' and result['slots'][0]['reason']=='EVALUATION_ERROR'
    assert result['slots'][0]['new_commits']==1 and len(runtime.commits)==1
    assert [row['status'] for row in result['slots'][1:]]==['NOT_RUN']*3
    cp=d.validate_saved(s['executions'][0])['checkpoint']
    assert cp['phase']=='COMMITTED' and cp['pending_event']['monitor']['status']=='STABLE'
    run(s,runtime);assert len(runtime.commits)==len(runtime.monitors)==1


def test_normal_runtime_exception_preserves_selected_and_stops_batch(tmp_path):
    class MonitorError(Runtime):
        def monitor_selected_action(self,*args,**kwargs):raise RuntimeError('LOCAL_RUNTIME_ERROR')
    runtime=MonitorError();s=prepare(tmp_path,runtime)
    result=run(s,runtime)
    assert result['status']=='STOP_TECHNICAL' and result['slots'][0]['reason']=='CONSTRUCTED_RUNTIME_ERROR'
    assert [row['status'] for row in result['slots'][1:]]==['NOT_RUN']*3
    assert d.validate_saved(s['executions'][0])['checkpoint']['phase']=='SELECTED'
    assert runtime.commits==[] and run(s,runtime)==result


def test_explicit_new_route_rejects_missing_or_foreign_ports(tmp_path):
    from semantic_pallet_planner.jev_select.episode import run_episode
    runtime=Runtime();s=prepare(tmp_path,runtime);ex=s['executions'][0]
    with pytest.raises(JevSelectError):
        run_episode(ex['task'],None,ex['config'],job_id=ex['job_id'],method='jev_no_memory',
                    training_fork=ex,resume=d.initial_checkpoint(ex))
    with pytest.raises(JevSelectError):
        run_episode(ex['task'],None,ex['config'],job_id=ex['job_id'],method='jev_no_memory',
                    constructed_runtime=runtime)
    assert not (tmp_path/'batch').exists()


def test_common_loop_cannot_bypass_complete_batch_admission(tmp_path):
    from semantic_pallet_planner.jev_select.episode import run_episode
    from semantic_pallet_planner.jev_select.packaging_remote import PackagingRemoteSelector
    runtime=Runtime();s=prepare(tmp_path,runtime)
    run(s,runtime);ex=s['executions'][0];transport=Transport()
    ledger=d.PairLedger(Path(ex['storage_root'])/'ledger',ex)
    selector=PackagingRemoteSelector(ex['config'],ledger,ex['job_id'],transport)
    counts=len(runtime.monitors),len(runtime.commits)
    with pytest.raises(JevSelectError,match='batch_admission_required'):
        run_episode(ex['task'],selector,ex['config'],job_id=ex['job_id'],method='jev_no_memory',
            training_fork=ex,resume=d.initial_checkpoint(ex),on_checkpoint=lambda cp:None,constructed_runtime=runtime)
    assert counts==(len(runtime.monitors),len(runtime.commits)) and transport.calls==[]


@pytest.mark.parametrize('mode',['reservation','credit','send_history_reset'])
def test_request_and_reservation_cannot_be_borrowed_or_reset(tmp_path,mode):
    runtime=Runtime('ONE_CHOICE');s=prepare(tmp_path,runtime);transport=Transport()
    assert run(s,runtime,transport)['status']=='COMPLETE'
    first=Path(s['executions'][0]['storage_root'])/'ledger'
    other=Path(s['executions'][1]['storage_root'])/'ledger'
    if mode=='reservation':
        path=next((first/'reservations').glob('*.json'))
        write(path,read(next((other/'reservations').glob('*.json'))))
    else:
        path=first/'requests.json';data=read(path)
        if mode=='credit':data['max_sends']=18
        else:
            row=data['requests'][0]
            row.update(state='INTENT',send_started=False,transport=None,transport_digest=None,selection=None,selection_digest=None)
        d.seal(data);write(path,data)
    before=len(transport.calls)
    with pytest.raises(JevSelectError):run(s,runtime,transport)
    assert len(transport.calls)==before


@pytest.mark.parametrize('phase',['MONITORED','COMMITTED'])
def test_qa01_journal_durable_before_head_recovers_without_repeating_effects(tmp_path,monkeypatch,phase):
    runtime=Runtime();s=prepare(tmp_path,runtime);fake=Transport()
    ex=s['executions'][0];root=Path(ex['storage_root']);original=d.write;hit=[]
    def split(path,value):
        if Path(path)==root/'checkpoint_head.json' and value['sequence']>0 and not hit:
            tail=read(root/'stages'/f'{value["sequence"]:06d}.json')
            if tail['checkpoint']['phase']==phase:
                hit.append(copy.deepcopy(tail));raise Crash()
        original(path,value)
    with monkeypatch.context() as patcher:
        patcher.setattr(d,'write',split)
        with pytest.raises(Crash):run(s,runtime,fake)
    assert hit and d.validate_saved(ex)['head_repair'] is not None
    frozen=hit[0]['checkpoint']['pending_event']
    result=run(s,runtime,fake)
    assert result['status']=='COMPLETE' and fake.calls==[]
    assert len(runtime.monitors)==len(runtime.commits)==4
    final=d.validate_saved(ex)
    assert final['head_repair'] is None
    assert final['checkpoint']['events'][0]['selection']==frozen['selection']
    assert final['checkpoint']['events'][0]['monitor']==frozen['monitor']


@pytest.mark.parametrize('damage',['missing_tail','broken_chain','wrong_execution','two_record_lag'])
def test_qa01_invalid_journal_is_still_refused(tmp_path,damage):
    runtime=Runtime();s=prepare(tmp_path,runtime);fake=Transport()
    def stop(slot,cp):
        if slot=='A_R1' and cp['phase']=='COMMITTED':raise Crash()
    with pytest.raises(Crash):run(s,runtime,fake,on_checkpoint=stop)
    root=Path(s['executions'][0]['storage_root']);path=root/'stages/000002.json'
    if damage=='missing_tail':path.unlink()
    elif damage=='two_record_lag':
        write(root/'checkpoint_head.json',{'sequence':0,'digest':digest(read(root/'activation.json'))})
    else:
        row=read(path)
        row['previous_digest' if damage=='broken_chain' else 'execution_digest']='0'*64
        d.seal(row);write(path,row)
    counts=len(runtime.monitors),len(runtime.commits),len(fake.calls)
    with pytest.raises(JevSelectError):run(s,runtime,fake)
    assert counts==(len(runtime.monitors),len(runtime.commits),len(fake.calls))


@pytest.mark.parametrize('damage',['delete_request','reset_intent','missing_evidence','broken_evidence','wrong_evidence_slot','missing_invocation'])
def test_qa02_response_saved_cannot_disappear_or_roll_back(tmp_path,damage):
    runtime=Runtime('ONE_CHOICE');s=prepare(tmp_path,runtime);fake=Transport()
    def stop(stage,row):
        if stage=='RESPONSE_SAVED':raise Crash()
    with pytest.raises(Crash):run(s,runtime,fake,ledger_hook=stop)
    root=Path(s['executions'][0]['storage_root'])/'ledger'
    if damage in ('delete_request','reset_intent'):
        path=root/'requests.json';data=read(path)
        if damage=='delete_request':data['requests']=[]
        else:
            row=data['requests'][0]
            row.update(state='INTENT',send_started=False,transport=None,transport_digest=None,
                selection=None,selection_digest=None,history=row['history'][:1])
        d.seal(data);write(path,data)
    elif damage=='missing_invocation':next((root/'invocations').glob('*.json')).unlink()
    else:
        path=sorted((root/'send_stages').glob('*.json'))[-1]
        if damage=='missing_evidence':path.unlink()
        else:
            row=read(path);row['previous_digest' if damage=='broken_evidence' else 'execution_digest']='0'*64
            d.seal(row);write(path,row)
    counts=len(fake.calls),len(runtime.monitors),len(runtime.commits)
    with pytest.raises(JevSelectError):run(s,runtime,fake)
    assert counts==(len(fake.calls),len(runtime.monitors),len(runtime.commits)) and len(fake.calls)==1


@pytest.mark.parametrize('point',['BEFORE_START','MONITORED','COMMITTED','NEXT_SLOT'])
def test_qa03_cancellation_retains_four_slots_and_never_resumes(tmp_path,point):
    runtime=Runtime();s=prepare(tmp_path,runtime);fake=Transport()
    if point!='BEFORE_START':
        def stop(slot,cp):
            target='B_R1' if point=='NEXT_SLOT' else 'A_R1'
            phase='MONITORED' if point=='NEXT_SLOT' else point
            if slot==target and cp['phase']==phase:raise Crash()
        with pytest.raises(Crash):run(s,runtime,fake,on_checkpoint=stop)
    counts=len(runtime.monitors),len(runtime.commits),len(fake.calls)
    result=run(s,runtime,fake,cancellation_reason='构造安全保存点取消')
    assert result['status']=='CANCELLED' and result['planned_slots']==len(result['slots'])==4
    index=1 if point=='NEXT_SLOT' else 0
    assert result['slots'][index]['status']=='CANCELLED'
    assert [r['status'] for r in result['slots'][index+1:]]==['NOT_RUN']*(3-index)
    if index:assert result['slots'][0]['status']=='TERMINATED' and result['slots'][0]['new_commits']==1
    marker=read(Path(s['storage_root'])/'cancellation.json')
    validate_schema(marker['version'],marker)
    assert marker['schedule_digest']==digest(s) and marker['slot']==d.SEQUENCE[index]
    assert marker['points']==d.cancellation_points(s)
    assert result==d.batch_result(s)==run(s,runtime,fake)
    assert counts==(len(runtime.monitors),len(runtime.commits),len(fake.calls))


@pytest.mark.parametrize('field',['schedule_digest','slot','points'])
def test_qa03_wrong_cancellation_binding_refused(tmp_path,field):
    runtime=Runtime();s=prepare(tmp_path,runtime);fake=Transport()
    run(s,runtime,fake,cancellation_reason='取消')
    path=Path(s['storage_root'])/'cancellation.json';marker=read(path)
    if field=='points':marker[field][0]['checkpoint_digest']='0'*64
    else:marker[field]='B_R1' if field=='slot' else '0'*64
    d.seal(marker);write(path,marker)
    with pytest.raises(JevSelectError):run(s,runtime,fake)
    assert not runtime.monitors and not runtime.commits and not fake.calls


def test_qa04_sending_before_entry_is_quota_occupied_actual_unknown(tmp_path):
    runtime=Runtime('ONE_CHOICE');s=prepare(tmp_path,runtime);fake=Transport()
    def stop(stage,row):
        if stage=='SENDING':raise Crash()
    with pytest.raises(Crash):run(s,runtime,fake,ledger_hook=stop)
    result=run(s,runtime,fake);row=result['slots'][0]
    assert row['send_quota_used']==1 and row['confirmed_test_double_calls']==0
    assert row['test_double_calls']=='UNKNOWN' and row['unknown_send_count']==row['unconfirmed_send_count']==1
    assert fake.calls==[] and result['status']=='STOP_TECHNICAL'
    assert [r['proposed_max_sends'] for r in result['slots']]==[17]*4 and result['proposed_max_sends']==68
    assert result['real_calls_authorized']==result['real_calls']==0
    assert run(s,runtime,fake)==result and fake.calls==[]
    with pytest.raises(JevSelectError):validate_schema('jm_pair_constructed_batch_v1',result)


def cancel_case(tmp_path,point,monkeypatch,*,cut=None):
    """Only local fixtures; optional interruption at the two-file cancel boundary."""
    runtime=Runtime('ONE_CHOICE');schedule=prepare(tmp_path,runtime);fake=Transport()
    root=Path(schedule['storage_root'])
    if point=='B_MONITORED':
        def stop(slot,cp):
            if slot=='B_R1' and cp['phase']=='MONITORED':raise Crash()
        with pytest.raises(Crash):run(schedule,runtime,fake,on_checkpoint=stop)
    original=d.write;prior=[]
    def persist(path,value):
        path=Path(path)
        if path==root/'cancellation.json':prior.append(d.batch_result(schedule))
        if cut=='before_summary' and path==root/'batch_state.json' and value['status']=='CANCELLED':raise Crash()
        original(path,value)
        if ((cut=='after_fact' and path==root/'cancellation.json') or
            (cut=='after_summary' and path==root/'batch_state.json' and value['status']=='CANCELLED')):raise Crash()
    with monkeypatch.context() as patcher:
        patcher.setattr(d,'write',persist)
        if cut:
            with pytest.raises(Crash):run(schedule,runtime,fake,cancellation_reason='PERSISTED_CANCEL_FACT')
        else:run(schedule,runtime,fake,cancellation_reason='PERSISTED_CANCEL_FACT')
    result=d.batch_result(schedule)
    assert result['status']=='CANCELLED' and result['planned_slots']==4
    expected=['CANCELLED','NOT_RUN','NOT_RUN','NOT_RUN'] if point=='BEFORE_START' else ['TERMINATED','CANCELLED','NOT_RUN','NOT_RUN']
    assert [row['status'] for row in result['slots']]==expected
    return runtime,schedule,fake,result,prior[0]


def cancel_counters(runtime,fake):
    return len(runtime.inputs),len(runtime.monitors),len(runtime.commits),len(fake.calls)


def watch_selections(monkeypatch):
    from semantic_pallet_planner.jev_select.packaging_remote import PackagingRemoteSelector
    original=PackagingRemoteSelector.select;calls=[]
    def select(self,*args,**kwargs):
        calls.append(kwargs['decision_id'])
        return original(self,*args,**kwargs)
    monkeypatch.setattr(PackagingRemoteSelector,'select',select)
    return calls


def disk_bytes(root):
    return {str(path.relative_to(root)):path.read_bytes() for path in Path(root).rglob('*') if path.is_file()}


@pytest.mark.parametrize('point',['BEFORE_START','B_MONITORED'])
@pytest.mark.parametrize('damage',['missing_fact','digest','summary_slot','summary_allocation','summary_count',
                                  'marker_reason','summary_seal','summary_schedule','cancel_state','complete_rollback'])
def test_cancel_admission_rejects_missing_or_conflicting_evidence_before_any_write(tmp_path,monkeypatch,point,damage):
    runtime,s,fake,result,prior=cancel_case(tmp_path,point,monkeypatch)
    root=Path(s['storage_root']);path=root/'batch_state.json';value=read(path)
    if damage=='missing_fact':(root/'cancellation.json').unlink()
    elif damage=='marker_reason':
        path=root/'cancellation.json';value=read(path);value['reason']='DIFFERENT_CANCEL_FACT';d.seal(value);write(path,value)
    else:
        if damage=='digest':value['cancellation_digest']='0'*64
        elif damage=='summary_slot':value['slots'][0]['slot']='B_R1'
        elif damage=='summary_allocation':value['slots'][0]['allocation_id']='0'*64
        elif damage=='summary_count':value['slots'][0]['new_commits']+=1
        elif damage=='summary_schedule':value['schedule_digest']='0'*64
        elif damage=='cancel_state':value['status']='IN_PROGRESS'
        elif damage=='complete_rollback':
            value=copy.deepcopy(prior);value['status']='COMPLETE'
            for row in value['slots']:row['status']='TERMINATED'
        if damage!='summary_seal':d.seal(value)
        else:value['record_digest']='0'*64
        write(path,value)
    counts=cancel_counters(runtime,fake);selected=watch_selections(monkeypatch);scene=disk_bytes(root)
    for _ in range(2):
        with pytest.raises(JevSelectError):d.batch_result(s)
        with pytest.raises(JevSelectError):run(s,runtime,fake)
        assert disk_bytes(root)==scene
        assert cancel_counters(runtime,fake)==counts and selected==[]


@pytest.mark.parametrize(('point','damage'),[
    ('BEFORE_START','all_terminated'),
    ('B_MONITORED','future_termination'),
    ('B_MONITORED','future_commit'),
    ('B_MONITORED','future_requests'),
    ('B_MONITORED','wrong_finished_reason'),
    ('B_MONITORED','rolled_back_finished_counts'),
])
def test_cancel_rejects_in_progress_summary_outside_saved_prefix(tmp_path,monkeypatch,point,damage):
    runtime,s,fake,_,prior=cancel_case(tmp_path,point,monkeypatch)
    root=Path(s['storage_root'])
    if damage=='all_terminated':
        for row in prior['slots']:
            row.update(status='TERMINATED',reason='ALL_ITEMS_PLACED')
    else:
        active=prior['slots'][1]
        assert active['status']=='RUNNING'
        if damage=='future_termination':
            active.update(status='TERMINATED',reason='STOP_NO_PHYSICAL_CANDIDATE',new_commits=1)
        elif damage=='future_commit':
            active['new_commits']+=1
        elif damage=='future_requests':
            active.update(send_quota_used=1,confirmed_test_double_calls=1,test_double_calls=1)
        elif damage=='wrong_finished_reason':
            prior['slots'][0]['reason']='ALL_ITEMS_PLACED'
        else:
            prior['slots'][0].update(send_quota_used=0,confirmed_test_double_calls=0,test_double_calls=0)
        # Leave a legal journal tail ahead of its head. Refusal must precede repair.
        location=root/'slots/B_R1'
        write(location/'checkpoint_head.json',{'sequence':0,'digest':digest(read(location/'activation.json'))})
        assert d.validate_saved(s['executions'][1])['head_repair'] is not None

    write(root/'batch_state.json',d.seal(prior))
    scene=disk_bytes(root)
    counts=cancel_counters(runtime,fake)
    selected=watch_selections(monkeypatch)
    for _ in range(2):
        with pytest.raises(JevSelectError,match='pair_cancellation_summary_conflict'):
            d.batch_result(s)
        with pytest.raises(JevSelectError,match='pair_cancellation_summary_conflict'):
            run(s,runtime,fake)
        assert disk_bytes(root)==scene
        assert cancel_counters(runtime,fake)==counts and selected==[]


@pytest.mark.parametrize('point',['BEFORE_START','B_MONITORED'])
@pytest.mark.parametrize('summary',['missing','in_progress_rollback'])
def test_cancel_authoritative_fact_recovers_same_point_and_never_dispatches(tmp_path,monkeypatch,point,summary):
    runtime,s,fake,expected,prior=cancel_case(tmp_path,point,monkeypatch)
    root=Path(s['storage_root']);fact=(root/'cancellation.json').read_bytes()
    if summary=='missing':(root/'batch_state.json').unlink()
    else:write(root/'batch_state.json',prior)
    counts=cancel_counters(runtime,fake);selected=watch_selections(monkeypatch)
    for _ in range(2):
        assert d.batch_result(s)==expected
        assert run(s,runtime,fake)==expected
        assert (root/'cancellation.json').read_bytes()==fact
        assert cancel_counters(runtime,fake)==counts and selected==[]
    assert read(root/'batch_state.json')==expected


@pytest.mark.parametrize('point',['BEFORE_START','B_MONITORED'])
@pytest.mark.parametrize('cut',['after_fact','before_summary','after_summary'])
def test_cancel_fact_summary_write_interruption_recovers_without_dispatch(tmp_path,monkeypatch,point,cut):
    runtime,s,fake,expected,prior=cancel_case(tmp_path,point,monkeypatch,cut=cut)
    root=Path(s['storage_root']);fact=(root/'cancellation.json').read_bytes()
    counts=cancel_counters(runtime,fake);selected=watch_selections(monkeypatch)
    for _ in range(2):
        assert run(s,runtime,fake)==d.batch_result(s)==expected
        assert (root/'cancellation.json').read_bytes()==fact
        assert cancel_counters(runtime,fake)==counts and selected==[]

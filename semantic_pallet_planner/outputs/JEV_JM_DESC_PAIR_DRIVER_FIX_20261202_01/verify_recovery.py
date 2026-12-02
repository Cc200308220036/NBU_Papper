"""Local-double evidence only; two distinct processes across each journal/head gap.

Imports the frozen QA probe for its local ports and forbidden-operation guards.
Never executes the historical QA probe's main(), builders or production paths.
"""
import copy
from contextlib import ExitStack
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
OUT = Path(__file__).resolve().parent
QA = OUT.with_name('JEV_JM_DESC_PAIR_DRIVER_QA_20261202_01') / 'recheck.py'
spec = importlib.util.spec_from_file_location('frozen_qa_local_ports', QA)
probe = importlib.util.module_from_spec(spec)
spec.loader.exec_module(probe)
d = probe.driver
read, write, digest = probe.read, probe.write, probe.digest


def emit(event, **values):
    print(json.dumps({'check':event, **values}, ensure_ascii=False, sort_keys=True), flush=True)


def sha_files(root):
    return {p.relative_to(ROOT).as_posix():hashlib.sha256(p.read_bytes()).hexdigest()
            for p in root.rglob('*') if p.is_file()}


def child(mode, phase, location):
    choice = mode.endswith('-choice')
    mode = mode.removesuffix('-choice')
    with ExitStack() as stack:
        probe.guards(stack)
        if mode == 'seed':
            schedule, ports, fake = probe.prepare(location, choices=int(choice))
            original = d.write
            def split(path, value):
                first = Path(schedule['executions'][0]['storage_root'])
                if Path(path) == first/'checkpoint_head.json' and value['sequence'] > 0:
                    row = read(first/'stages'/f'{value["sequence"]:06d}.json')
                    if row['checkpoint']['phase'] == phase and (not choice or row['checkpoint']['pending_event']['decision_id'].endswith('_D0001')):
                        event = row['checkpoint']['pending_event']
                        facts = {'pid':os.getpid(),'phase':phase,'counts':probe.counts(ports, fake),
                            'decision_id':event['decision_id'],'choice_recovery':choice,
                            'selection':digest(event['selection']),'monitor':digest(event['monitor']),
                            'tail_sequence':value['sequence'],'head':read(path),
                            'journal_digest':digest(row)}
                        write(location/'interruption_observation.json',facts)
                        emit('durable_tail_before_head', **facts)
                        os._exit(23)
                original(path, value)
            stack.enter_context(patch.object(d, 'write', split))
            probe.run(schedule, ports, fake)
            raise AssertionError('intended gap was not reached')
        schedule, ports, fake = probe.resume(location)
        first = schedule['executions'][0]
        before = read(location/'interruption_observation.json')
        saved = d.validate_saved(first)
        assert saved['head_repair'] is not None and saved['checkpoint']['phase'] == phase
        result = probe.run(schedule, ports, fake)
        event = next(event for event in d.validate_saved(first)['checkpoint']['events'] if event.get('decision_id') == before['decision_id'])
        counts = probe.counts(ports, fake)
        expected = ([6,7,3] if phase == 'MONITORED' else [6,6,3]) if choice else ([3,4,0] if phase == 'MONITORED' else [3,3,0])
        assert counts == expected and result['status'] == 'COMPLETE'
        assert digest(event['selection']) == before['selection'] and digest(event['monitor']) == before['monitor']
        assert d.validate_saved(first)['head_repair'] is None
        facts = {'pid':os.getpid(),'seed_pid':before['pid'],'phase':phase,'additional_counts':counts,
                 'selection':digest(event['selection']),'monitor':digest(event['monitor']),
                 'status':result['status'],'choice_recovery':choice,'decision_id':before['decision_id'],
                 'real_calls_authorized':result['real_calls_authorized'],
                 'real_calls':result['real_calls']}
        assert facts['pid'] != facts['seed_pid']
        write(location/'result.json',result)
        write(location/'recovery_observation.json',facts)
        emit('independent_process_recovery', **facts)


def integrated():
    with ExitStack() as stack:
        probe.guards(stack)
        # Each damaged run is new. Never alter or re-sign historical evidence.
        for damage in ('delete_request','reset_intent'):
            location=OUT/'cases'/damage
            schedule, ports, fake=probe.prepare(location, choices=1)
            def stop(stage,row):
                if stage=='RESPONSE_SAVED':raise probe.Interrupted()
            probe.interrupt(lambda:probe.run(schedule,ports,fake,ledger_hook=stop))
            path=Path(schedule['executions'][0]['storage_root'])/'ledger/requests.json'
            value=read(path)
            if damage=='delete_request':value['requests']=[]
            else:
                row=value['requests'][0]
                row.update(state='INTENT',send_started=False,transport=None,transport_digest=None,
                    selection=None,selection_digest=None,history=row['history'][:1])
            d.seal(value);write(path,value)
            before=probe.counts(ports,fake)
            code=probe.refusal(lambda:probe.run(schedule,ports,fake))
            after=probe.counts(ports,fake)
            assert before==after==[1,1,1] and code=='pair_request_send_evidence_mismatch'
            facts={'case':damage,'rejection':code,'before':before,'after':after,'additional_calls':0}
            write(location/'rejection_observation.json',facts);emit('bidirectional_send_evidence',**facts)
        for timing in ('before_start','safe_point'):
            location=OUT/'cases'/('cancel_'+timing)
            schedule,ports,fake=probe.prepare(location)
            if timing=='safe_point':
                def checkpoint(slot,cp):
                    if slot=='B_R1' and cp['phase']=='MONITORED':raise probe.Interrupted()
                probe.interrupt(lambda:probe.run(schedule,ports,fake,on_checkpoint=checkpoint))
            before=probe.counts(ports,fake)
            result=probe.run(schedule,ports,fake,cancellation_reason='本地构造取消')
            assert result==probe.run(schedule,ports,fake)==d.batch_result(schedule)
            assert before==probe.counts(ports,fake) and result['planned_slots']==4
            write(location/'result.json',result)
            emit('cancellation',timing=timing,counts=before,statuses=[r['status'] for r in result['slots']],
                 denominator=result['planned_slots'],marker_digest=result['cancellation_digest'])
        location=OUT/'cases'/'sending_before_entry'
        schedule,ports,fake=probe.prepare(location,choices=1)
        def sending(stage,row):
            if stage=='SENDING':raise probe.Interrupted()
        probe.interrupt(lambda:probe.run(schedule,ports,fake,ledger_hook=sending))
        result=probe.run(schedule,ports,fake);first=result['slots'][0]
        assert first['send_quota_used']==1 and first['confirmed_test_double_calls']==0
        assert first['test_double_calls']=='UNKNOWN' and fake.calls==0
        assert first['unknown_send_count']==1 and result['real_calls_authorized']==result['real_calls']==0
        assert result==probe.run(schedule,ports,fake)
        write(location/'result.json',result)
        emit('sending_before_double_entry',quota=first['send_quota_used'],
             confirmed=first['confirmed_test_double_calls'],persisted_actual=first['test_double_calls'],
             observed_double_calls=fake.calls,unknown_send_count=first['unknown_send_count'],
             per_slot_max=[r['proposed_max_sends'] for r in result['slots']],total_max=result['proposed_max_sends'],
             real_calls_authorized=0,real_calls=0)


def main():
    mode=sys.argv[1] if len(sys.argv)>1 else 'process'
    if mode in ('seed','resume','seed-choice','resume-choice'):
        child(mode,sys.argv[2],Path(sys.argv[3]));return
    if mode=='cases':integrated();return
    assert mode in ('process','process-choice')
    choice=mode=='process-choice'
    for phase in ('MONITORED','COMMITTED'):
        location=OUT/'cases'/('process_'+('choice_' if choice else '')+phase.lower())
        assert not location.exists(), 'use a new evidence root; never overwrite an existing run'
        for action,expected in (('seed',23),('resume',0)):
            cmd=[sys.executable,str(Path(__file__).resolve()),action+('-choice' if choice else ''),phase,str(location)]
            result=subprocess.run(cmd,cwd=ROOT,env=os.environ.copy(),check=False)
            emit('child_exit',phase=phase,mode=action,exit=result.returncode,expected=expected)
            assert result.returncode==expected


if __name__=='__main__':main()

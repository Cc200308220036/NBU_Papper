"""Local-double persisted cancellation probes. Historical QA helpers are read-only."""
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys

ROOT=Path(__file__).resolve().parents[3]
OUT=Path(__file__).resolve().parent
QA=OUT.with_name('JEV_JM_DESC_PAIR_DRIVER_QA_20261202_01')/'recheck.py'
f=runpy.run_path(str(QA))
d=f['driver']
read,write,digest=f['read'],f['write'],f['digest']


def emit(check,**data):
    print(json.dumps({'check':check,**data},ensure_ascii=False,sort_keys=True),flush=True)


def fingerprint(root):
    return {p.relative_to(root).as_posix():hashlib.sha256(p.read_bytes()).hexdigest()
            for p in root.rglob('*') if p.is_file()}


def observe(stack,ports,fake):
    from semantic_pallet_planner.jev_select.packaging_remote import PackagingRemoteSelector
    counts={'selection':0,'decision_inputs':0}
    baseline=(len(ports.monitored),len(ports.committed),fake.calls)
    original_select=PackagingRemoteSelector.select;original_inputs=ports.decision_inputs
    def selected(self,*args,**kwargs):
        counts['selection']+=1
        return original_select(self,*args,**kwargs)
    def inputs(*args,**kwargs):
        counts['decision_inputs']+=1
        return original_inputs(*args,**kwargs)
    stack.enter_context(f['patch'].object(PackagingRemoteSelector,'select',selected))
    stack.enter_context(f['patch'].object(ports,'decision_inputs',inputs))
    def snapshot():
        return dict(counts,monitor=len(ports.monitored)-baseline[0],commit=len(ports.committed)-baseline[1],test_double=fake.calls-baseline[2])
    return snapshot


def stop_at_b(slot,cp):
    if slot=='B_R1' and cp['phase']=='MONITORED':raise f['Interrupted']()


def prepare(location,point):
    assert not location.exists(), 'use a new output directory, never overwrite evidence'
    schedule,ports,fake=f['prepare'](location,choices=1)
    if point=='b_monitored':f['interrupt'](lambda:f['run'](schedule,ports,fake,on_checkpoint=stop_at_b))
    return schedule,ports,fake


def child(mode,point,location):
    with ExitStack() as stack:
        f['guards'](stack)
        if mode=='seed':
            s,ports,fake=prepare(location,point)
            counts=observe(stack,ports,fake);original=d.write
            def split(path,value):
                if Path(path)==location/'batch_state.json' and value['status']=='CANCELLED':
                    marker=(location/'cancellation.json').read_bytes()
                    prior=location/'batch_state.json'
                    prior_raw=prior.read_bytes() if prior.exists() else None
                    if prior_raw is not None:(location/'summary_before_recovery.json').write_bytes(prior_raw)
                    record={'pid':os.getpid(),'point':point,'counts':counts(),
                        'cancellation_sha256':hashlib.sha256(marker).hexdigest(),
                        'summary_present':prior_raw is not None,'expected_result':value}
                    write(location/'interruption.json',record)
                    emit('cancel_fact_durable_before_summary',point=point,pid=os.getpid(),
                        statuses=[row['status'] for row in value['slots']],counts=counts(),summary_present=prior_raw is not None)
                    os._exit(23)
                original(path,value)
            stack.enter_context(f['patch'].object(d,'write',split))
            f['run'](s,ports,fake,cancellation_reason='CANCEL_PERSISTENCE_GAP')
            raise AssertionError('split not reached')
        s,ports,fake=f['resume'](location);counts=observe(stack,ports,fake)
        before=read(location/'interruption.json');expected=before['expected_result']
        marker=(location/'cancellation.json').read_bytes()
        assert hashlib.sha256(marker).hexdigest()==before['cancellation_sha256']
        assert os.getpid()!=before['pid']
        for _ in range(2):
            assert d.batch_result(s)==f['run'](s,ports,fake)==expected
            assert (location/'cancellation.json').read_bytes()==marker
            assert all(value==0 for value in counts().values())
        record={'seed_pid':before['pid'],'resume_pid':os.getpid(),'point':point,'additional':counts(),
                'status':expected['status'],'statuses':[row['status'] for row in expected['slots']],
                'planned_slots':expected['planned_slots'],'cancellation_digest':expected['cancellation_digest'],
                'real_calls_authorized':expected['real_calls_authorized'],'real_calls':expected['real_calls']}
        write(location/'recovery.json',record);emit('independent_cancel_recovery',**record)


def missing_fact_cases():
    for point in ('before_start','b_monitored'):
        with ExitStack() as stack:
            f['guards'](stack)
            location=OUT/'cases'/('missing_fact_'+point)
            s,ports,fake=prepare(location,point)
            result=f['run'](s,ports,fake,cancellation_reason='CANCEL_FACT_REQUIRED')
            counts=observe(stack,ports,fake)
            marker=(location/'cancellation.json').read_bytes()
            (location/'original_cancellation.json').write_bytes(marker)
            summary=(location/'batch_state.json').read_bytes()
            (location/'cancellation.json').unlink()
            scene=fingerprint(location)
            for _ in range(2):
                code=f['refusal'](lambda:f['run'](s,ports,fake))
                assert code=='pair_missing_cancellation'
                assert fingerprint(location)==scene
                assert all(value==0 for value in counts().values())
                assert (location/'batch_state.json').read_bytes()==summary
            record={'point':point,'code':code,'additional':counts(),'scene_unchanged':True,
                    'statuses':[row['status'] for row in result['slots']],'planned_slots':4,
                    'original_cancellation_sha256':hashlib.sha256(marker).hexdigest(),
                    'preserved_batch_sha256':hashlib.sha256(summary).hexdigest()}
            write(location/'refusal_observation.json',record);emit('missing_cancel_fact_refused',**record)


def main():
    mode=sys.argv[1] if len(sys.argv)>1 else 'process'
    if mode in ('seed','resume'):
        child(mode,sys.argv[2],Path(sys.argv[3]));return
    if mode=='missing':missing_fact_cases();return
    assert mode in ('process','process-final')
    for point in ('before_start','b_monitored'):
        location=OUT/'cases'/(('process_final_' if mode=='process-final' else 'process_')+point)
        for action,expected in (('seed',23),('resume',0)):
            args=[sys.executable,str(Path(__file__).resolve()),action,point,str(location)]
            completed=subprocess.run(args,cwd=ROOT,env=os.environ.copy(),check=False)
            emit('child_exit',point=point,action=action,exit=completed.returncode,expected=expected)
            assert completed.returncode==expected


if __name__=='__main__':main()

"""Save a few registered construction examples, with the SAME test guards.

Only local fixture ports and fake transport are invoked. No historical builder,
production start, real order/fork, generator, physical commit or kernel call.
Run at NBU_Papper root with planner src on PYTHONPATH.
"""
import copy
import json
from pathlib import Path

from pytest import MonkeyPatch
from semantic_pallet_planner.jev_select import packaging_pair_driver as d
from semantic_pallet_planner.jev_select.tests import test_pair_driver as t
from semantic_pallet_planner.jev_select.ledger import read,write

ROOT=Path.cwd()
OUT=Path(__file__).resolve().parent.relative_to(ROOT)


def main():
    for row in read(OUT/'protected_before.json')['files']:
        raw=Path(row['path']).read_bytes()
        assert len(raw)==row['bytes'] and d.archive.sha(raw)==row['sha256'],row['path']
    results=[]
    with MonkeyPatch.context() as patcher:
        t.guards.__wrapped__(patcher)
        proof=d.verify_offline(ROOT)
        write(OUT/'source_identity.json',d.current_identity())
        write(OUT/'current_archive_input.json',d.archive.prepare_input(ROOT))
        write(OUT/'current_validation_result.json',proof['validation_result'])
        write(OUT/'current_start_evidence.json',proof['envelope'])
        for label,mode,statuses,interrupt in (
            ('stable','EMPTY',{},None),
            ('unstable','EMPTY',{'A_R1':'UNSTABLE'},None),
            ('monitor_error','EMPTY',{'A_R1':'ERROR'},None),
            ('unknown_send','ONE_CHOICE',{},'SENDING')):
            runtime=t.Runtime(mode,statuses);transport=t.Transport()
            folder=OUT/'constructed_cases'/label
            assert not folder.exists(),'Construction evidence is immutable; use a NEW output name.'
            schedule=d.freeze_schedule(folder,evidence_root=ROOT,test_double_spec=runtime.spec)
            runtime.slots={ex['job_id']:ex['slot'] for ex in schedule['executions']}
            hit=[]
            def hook(stage,row):
                if stage==interrupt and not hit:
                    hit.append(stage);raise t.Crash()
            if interrupt:
                try:t.run(schedule,runtime,transport,ledger_hook=hook)
                except t.Crash:pass
                assert hit==[interrupt]
            result=t.run(schedule,runtime,transport)
            count=(len(runtime.monitors),len(runtime.commits),len(transport.calls))
            assert t.run(schedule,runtime,transport)==result
            assert count==(len(runtime.monitors),len(runtime.commits),len(transport.calls))
            write(folder/'result.json',result)
            results.append({'case':label,'result':str(folder/'result.json'),'schedule':str(folder/'schedule.json'),
                'status':result['status'],'slots':copy.deepcopy(result['slots']),
                'test_monitor_calls':count[0],'test_commit_calls':count[1],'test_transport_calls':count[2],
                'recovery_added_calls':0,'real_calls':0,'actual_solver_calls':0})
        # A representative wrong action is resealed, then rejected before roots
        # or any business dispatch. Keep the actual refusal code.
        invalid=copy.deepcopy(schedule)
        invalid['executions'][0]['material']['first_step']['candidate']['pose']['x_mm']+=1
        d.seal(invalid['executions'][0]);d.seal(invalid)
        try:t.run(invalid,runtime,transport)
        except d.JevSelectError as exc:
            refusal={'status':'REJECTED','code':exc.code,'monitor_delta':0,'commit_delta':0,'transport_delta':0}
        else:raise AssertionError('wrong action accepted')
        write(OUT/'rejection_example.json',refusal)
    for row in read(OUT/'protected_before.json')['files']:
        raw=Path(row['path']).read_bytes()
        assert len(raw)==row['bytes'] and d.archive.sha(raw)==row['sha256'],row['path']
    write(OUT/'original_integrity.json',{'version':'jm_pair_driver_integrity_v1',
        'protected_count':len(read(OUT/'protected_before.json')['files']),'originals':50,'all_bytes_unchanged':True,
        'files':read(OUT/'protected_before.json')['files']})
    summary={'version':'jm_pair_driver_constructed_evidence_v1','cases':results,
        'original_archive_checks':len(proof['validation_result']['checks']),
        'evidence_digest':proof['evidence_digest'],'scope':d.SCOPE,'denominator_each_case':4,
        'proposed_each':17,'proposed_total':68,'real_calls_authorized':0,'real_calls':0,
        'production_start_calls':0,'candidate_generation_calls':0,'actual_solver_calls':0,
        'formal_metrics':'NOT_RUN','research_result':'NOT_RUN','independent_QA':'PENDING'}
    write(OUT/'constructed_summary.json',summary)
    print(json.dumps({'cases':len(results),'protected':len(read(OUT/'protected_before.json')['files']),
                      'real_calls':0,'actual_solver_calls':0},ensure_ascii=False))


if __name__=='__main__':main()

"""Record actual completed logs; never execute a model or regenerate evidence."""
import hashlib
import json
from pathlib import Path
import re

OUT=Path(__file__).resolve().parent.relative_to(Path.cwd())
REPORT=Path('docs/03_阶段产出分析/Jev/Jev_JM配对驱动四槽隔离与恢复构造验收_20261201_01.md')
HEAD='827d8c25d4def584ae10354f16463e0415fc02fe'


def read(path):return json.loads(path.read_bytes())
def write(name,value):(OUT/name).write_text(json.dumps(value,ensure_ascii=False,indent=2)+'\n')


def completed_pytest(name):
    text=(OUT/name).read_text()
    match=re.search(r'(\d+) passed(?:, [\d]+ deselected)? in ([\d.]+)s',text)
    assert match and 'FAILED' not in text and 'ERROR ' not in text,name
    return {'passed':int(match[1]),'seconds':float(match[2]),'log':name}


def main():
    parts=[completed_pytest('driver_core.log'),completed_pytest('driver_budget.log')]
    driver={'passed':sum(part['passed'] for part in parts),'parts':parts,'parallel':True,'wall_time':'NOT_AGGREGATED'}
    guards=completed_pytest('legacy_guards.log')
    offline=(OUT/'offline_regression.log').read_text()
    match=re.search(r'Ran (\d+) tests in ([\d.]+)s',offline)
    assert match and offline.rstrip().endswith('OK')
    offline={'passed':int(match[1]),'seconds':float(match[2]),'log':'offline_regression.log'}
    assert (driver['passed'],guards['passed'],offline['passed'])==(49,9,122)
    tests={'version':'jm_pair_driver_test_results_v1','driver':driver,'legacy_guards':guards,
        'offline':offline,'total_passed':180,'failures':0,'errors':0,
        'counting':'final disjoint core+budget commands, legacy guards, offline regressions only; probes not added; parallel durations not summed as wall time',
        'process_logs':['tests_first.log','tests_iter02.log','tests_iter03.log','request_probe.log','tests_before_route_admission.log'],
        'actual_solver_calls':0,'real_calls_authorized':0,'real_calls':0}
    write('test_results.json',tests)
    summary=read(OUT/'constructed_summary.json');identity=read(OUT/'source_identity.json')
    payload=json.dumps(identity,ensure_ascii=False,sort_keys=True,separators=(',',':')).encode()
    checks={f'DRV-{i:02d}':'LOCALLY_PASS_PENDING_INDEPENDENT_QA' for i in range(1,9)}
    handoff={'version':'jm_pair_driver_handoff_v1','date':'2026-12-01','timezone':'Asia/Shanghai',
        'repository':'NBU_Papper','branch':'dev/jev-select','upstream':'origin/dev/jev-select',
        'synced_head':HEAD,'reviewed_development_commit':'14737f78ef6014cd331a645a750885efbfc43cb8',
        'entry_workspace':'CLEAN','entry_index':'CLEAN','final_index':'CLEAN',
        'parent_handoff':'semantic_pallet_planner/outputs/JEV_JM_DESC_PAIR_START_QA_20261201_02/handoff.json',
        'parent_admission':'semantic_pallet_planner/outputs/JEV_JM_DESC_PAIR_START_QA_20261201_02/next_stage_admission.json',
        'scope':'D1 §7–8 local-double driver wiring, isolation, journal/ledger recovery only',
        'engineering_status':'SCOPED_CONSTRUCTION_LOCALLY_VERIFIED_PENDING_INDEPENDENT_QA',
        'independent_QA':'PENDING','execution_admission':'NOT_READY','next_stage_admission':'NOT_ASSESSED',
        'research_result':'NOT_RUN','formal_metrics':'NOT_RUN','acceptance':checks,
        'real_calls_authorized':0,'real_calls':0,'GP6':'PAUSED','PLAN-01':'BLOCKED',
        'sequence':['A_R1','B_R1','B_R2','A_R2'],'proposed_max_sends_each':17,'proposed_max_sends_total':68,
        'authorization':'CONSTRUCTED_TEST_DOUBLE_ONLY; no real permit',
        'runtime_identity_digest':hashlib.sha256(payload).hexdigest(),
        'source_identity':'source_identity.json','runtime_source_files':len(identity['source']['source_files']),
        'source_environment':identity['source']['environment'],
        'protected_files_unchanged':read(OUT/'original_integrity.json')['protected_count'],
        'originals_unchanged':50,'tests':tests,'report':str(REPORT),'summary':'constructed_summary.json',
        'current_archive_input':'current_archive_input.json','current_validation_result':'current_validation_result.json',
        'current_start_evidence':'current_start_evidence.json','commands':'commands.json','manifest':'delivery_manifest.json',
        'evidence_cases':summary['cases'],
        'recovery':'same frozen run/root/authorization/ledger; saved phases preserved; SENDING becomes UNKNOWN_SEND and stops batch',
        'initialization_limit':'partially initialized roots without schedule anchor are preserved and refused; not reset or repaired',
        'checkpoint_contract':'v13 payload inside new versioned activation/journal; static audit only, no replay',
        'operations':{'model_credentials_read':0,'model_calls':0,'real_order_runs':0,'real_forks':0,
            'prefix_replays':0,'original_pool_rebuilds':0,'production_start_calls':0,'actual_solver_calls':0,
            'real_send_permits_created':0,'dependency_installs':0,'subagents':0,'git_commits':0,'git_pushes':0},
        'not_run':['正式指标独立审查','真实服务/许可/执行配置冻结','真实订单及分叉','GP6 文本指令测试',
            '历史二进制环境复现','505 件更早历史源码全量重核','旧业务全量回归','服务时延费用及研究收益'],
        'next_prompt_issued':False,'return_to':'INDEPENDENT_QA','stop':True}
    write('handoff.json',handoff)
    pre='PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=semantic_pallet_planner/src python '
    test=pre+'-m pytest semantic_pallet_planner/src/semantic_pallet_planner/jev_select/tests/test_pair_driver.py '
    commands=[
        {'command':'git pull --ff-only','initial_exit':1,'initial_reason':'sandbox FETCH_HEAD read-only',
         'authorized_escalated_retry_exit':0,'result':'FAST_FORWARD','head':HEAD},
        {'command':pre+'semantic_pallet_planner/outputs/JEV_JM_DESC_PAIR_START_QA_20261201_02/recheck.py > '+str(OUT/'baseline_recheck.json'),'exit':0,'timing':'BEFORE_CODE_CHANGES'},
        {'command':'PYTHONDONTWRITEBYTECODE=1 python '+str(OUT/'build_protocols.py'),'exit':0,'scope':'six new schemas only; rerun after adding STOP_TECHNICAL slot state'},
        {'command':test+'-x -q > '+str(OUT/'tests_first.log')+' 2>&1','exit':1,'result':'1 setup error: wrong module for public projection double'},
        {'command':test+'-x -q > '+str(OUT/'tests_iter02.log')+' 2>&1','exit':1,'result':'10 passed, 1 failed: parent class identity used context v6; fixed via subclass dispatch'},
        {'command':test+"-x -q -k 'request_stage or evaluation_error or normal_runtime or proposed_17' > "+str(OUT/'tests_iter03.log')+' 2>&1',
         'exit':130,'result':'INTERRUPTED; checkpoint-content cache and stricter request history added before final run'},
        {'command':test+"-x -q -k 'request_stage and CONTEXT_SAVED' > "+str(OUT/'request_probe.log')+' 2>&1','exit':0,'result':'1 passed, 47 deselected; before added route-admission test; not added to final total'},
        {'command':pre+"-m pytest semantic_pallet_planner/jev_select/tests/test_pair_driver.py -x -v --durations=5 -k 'proposed_17' > /tmp/nbu_pair_invalid_path_probe.log 2>&1",'exit':4,'preserved_log':'command_path_error.log','result':'test path typo; no tests collected; corrected immediately'},
        {'command':test+"-x -v --durations=5 -k 'not proposed_17' > "+str(OUT/'driver_core.log')+' 2>&1','exit':0,'result':parts[0]},
        {'command':test+"-x -v --durations=5 -k 'proposed_17' > "+str(OUT/'driver_budget.log')+' 2>&1','exit':0,'result':parts[1]},
        {'command':test+"-x -v --durations=5 -k 'not proposed_17' > "+str(OUT/'driver_core.log')+' 2>&1','exit':130,'preserved_log':'iterations/before_cache_key_fix/driver_core.log','result':'interrupted to fix a shadowed checkpoint-cache key'},
        {'command':test+"-x -v --durations=5 -k 'proposed_17' > "+str(OUT/'driver_budget.log')+' 2>&1','exit':0,'preserved_log':'iterations/before_cache_key_fix/driver_budget.log','result':'1 passed before cache-key source change; not added to final total'},
        {'command':test+'-x -v --durations=5 > '+str(OUT/'tests_before_route_admission.log')+' 2>&1','exit':130,'result':'INTERRUPTED to add explicit batch admission before direct public-loop route; prior examples retained in iterations/before_route_admission'},
        {'command':pre+'-m unittest semantic_pallet_planner.jev_select.tests.test_offline_pair semantic_pallet_planner.jev_select.tests.test_archive_prefix -v > '+str(OUT/'offline_regression.log')+' 2>&1','exit':0,'result':offline},
        {'command':"PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=semantic_pallet_planner/src:semantic_pallet_planner/tests/unit python -m pytest semantic_pallet_planner/tests/unit/test_packaging_jev_v13.py -k 'identity_and_root_tamper or native_mode_registered_but_no_permit or unbound_episode_route or native_transport_configuration_binding' -v > "+str(OUT/'legacy_guards.log')+' 2>&1','exit':0,'result':guards},
        {'command':pre+str(OUT/'build_evidence.py')+' > '+str(OUT/'build_evidence.log')+' 2>&1','exit':0,'result':'4 construction cases, 230 protected files unchanged; no actual solver/service'},
        {'command':'PYTHONDONTWRITEBYTECODE=1 python '+str(OUT/'finalize_records.py'),'exit':0},
        {'command':'PYTHONDONTWRITEBYTECODE=1 python '+str(OUT/'seal_delivery.py'),'verification':'delivery_check.json'},
        {'command':'git diff --check','exit':0}]
    write('commands.json',{'version':'jm_pair_driver_commands_v1','cwd':'NBU_Papper/',
        'environment':'existing Python; no installs','commands':commands,'historical_builders_run':False})
    block='''本机最终 **49 项驱动构造测试、9 项旧身份/许可/入口保护、122 项离线构造与 D2B 回归通过**，合计 180 项，失败/错误均 0。仅汇总最终四条命令（驱动分两组并行），不重复累加过程性探针。驱动测试的参数化子例按 pytest 实际条目数登记；不构成研究样本数。

| 验收 | 开发端本机状态 | 证据 |
|---|---|---|
| DRV-01 完整证据/新身份 | LOCALLY_PASS_PENDING_QA | 固定清单与历史身份核对，当前 D2B 1231 项保存检查，新身份另冻；旧材料不改签。 |
| DRV-02 四槽/预算 | LOCALLY_PASS_PENDING_QA | 固定顺序、独立分配/根/授权/账本；17×4=68 次本地假调用上限实例通过，余额不能跨槽。 |
| DRV-03 首步/继承 | LOCALLY_PASS_PENDING_QA | 48 原池、精确 A/B、首步发送 0；继承提交 1 与新提交分别记录。 |
| DRV-04 失败切分 | LOCALLY_PASS_PENDING_QA | STABLE 才提交；UNSTABLE 停槽，UNASSESSABLE/ERROR、普通异常、提交后评价错误均停批；四槽分母不丢。 |
| DRV-05 保存恢复 | LOCALLY_PASS_PENDING_QA | SELECTED/MONITORED/COMMITTED/READY/DECISION_READY/TERMINATED 及请求保存阶段恢复；无重选、覆盖监测或重复提交。 |
| DRV-06 不明发送 | LOCALLY_PASS_PENDING_QA | SENDING 中断保存 UNKNOWN_SEND，未调用本地 transport，后续三槽 NOT_RUN，重复恢复仍不发送。 |
| DRV-07 拒绝 | LOCALLY_PASS_PENDING_QA | 错身份/配置/动作/根/槽、重封印监测/首步、跨槽授权/预约/账本、额度挪用、发送历史重置、缺 head/journal/ledger/activation 均拒绝。 |
| DRV-08 隔离与保护 | LOCALLY_PASS_PENDING_QA | 旧生产保护 9 项定向检查及原文件 Git 字节比较通过；50 件原件、230 件保护文件一致。真实调用/内核求解 0。 |

四个归档构造实例分别覆盖稳定、失稳、监测错误和 SENDING 中断；每例保留四槽，重复恢复新增调用为 0。完整日志、原始实例和身份见交付。独立质检 PENDING；真实执行 NOT_READY，正式指标与研究收益 NOT_RUN。'''
    text=REPORT.read_text()
    assert 'FINAL_TEST_STATUS_PENDING' in text
    REPORT.write_text(text.replace('FINAL_TEST_STATUS_PENDING',block))
    print(json.dumps({'passed':180,'driver':driver['passed'],'protected':230,'independent_QA':'PENDING'},ensure_ascii=False))


if __name__=='__main__':main()

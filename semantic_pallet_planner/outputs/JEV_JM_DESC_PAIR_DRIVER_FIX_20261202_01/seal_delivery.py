"""Seal this new development package only; do not sign historical evidence."""
import hashlib
import json
from pathlib import Path
import subprocess

ROOT=Path(__file__).resolve().parents[3]
OUT=Path(__file__).resolve().parent
BASE=Path('semantic_pallet_planner/src/semantic_pallet_planner/jev_select')
REPORT=Path('docs/03_阶段产出分析/Jev/Jev_JM配对驱动四项构造整改与恢复验收_20261202_02.md')
INDEX=REPORT.parent/'README.md'
HEAD='6186862c08f201e64469da86c5195301e846f6ef'


def put(name,value):
    (OUT/name).write_text(json.dumps(value,ensure_ascii=False,indent=2)+'\n')


def main():
    for filename, expected in (('qa_tests_iter01.log','20 passed'),('driver_regression.log','49 passed'),('legacy_guards.log','9 passed')):
        assert expected in (OUT/filename).read_text(), filename+' incomplete'
    assert (OUT/'process_choice.log').read_text().count('independent_process_recovery')==2
    def read(name):return json.loads((OUT/name).read_text())
    identity=read('cases/process_committed/schedule.json')['executions'][0]['runtime_identity']
    put('source_identity.json',identity)
    put('sync.json',{'version':'jm_pair_driver_fix_sync_v1','date':'2026-12-02','repository':'NBU_Papper',
        'branch':'dev/jev-select','upstream':'origin/dev/jev-select',
        'entry_head':'1992bdfd9094801e7daafb5f8ad29333a2d10d05','entry_worktree':'CLEAN','entry_index':'CLEAN',
        'pull_command':'git pull --ff-only','sandbox_first_exit':1,'sandbox_first_reason':'.git/FETCH_HEAD read-only',
        'approved_pull_exit':0,'pull_mode':'FAST_FORWARD','actual_head_after_pull':HEAD,
        'head_at_delivery':subprocess.check_output(['git','rev-parse','HEAD'],cwd=ROOT,text=True).strip(),
        'conflicts':False,'stash_reset_used':False,'commit':'NOT_AUTHORIZED_NOT_RUN','push':'NOT_AUTHORIZED_NOT_RUN'})
    items=[{'id':'DRV-QA-01','development_status':'PASS','independent_status':'PENDING',
        'evidence':['qa_tests_iter01.log','process.log','process_choice.log','cases/process_monitored','cases/process_committed','cases/process_choice_monitored','cases/process_choice_committed'],
        'result':'MONITORED/COMMITTED 持久尾记录领先 head 一条可恢复；完整链校验后推进 head，选择与监测不改写，无重复提交。'},
        {'id':'DRV-QA-02','development_status':'PASS','independent_status':'PENDING',
        'evidence':['qa_tests_iter01.log','driver_regression.log','cases.log','cases/delete_request','cases/reset_intent'],
        'result':'独立发送阶段见证与 requests 严格双向一致；已响应请求行丢失/回退在替身前拒绝；保留 INTENT 首发与 UNKNOWN_SEND 零重发。'},
        {'id':'DRV-QA-03','development_status':'PASS','independent_status':'PENDING',
        'evidence':['qa_tests_iter01.log','cases.log','cases/cancel_before_start','cases/cancel_safe_point'],
        'result':'启动前及安全保存点取消绑定 schedule、slot 和四槽保存事实；完整四槽，重复读取及恢复无派发。'},
        {'id':'DRV-QA-04','development_status':'PASS','independent_status':'PENDING',
        'evidence':['qa_tests_iter01.log','driver_regression.log','cases.log','cases/sending_before_entry'],
        'result':'额度1、可证替身0、未知发送1、持久化实际次数 UNKNOWN；探针观测替身入口0。逐槽17、总68，真实授权及发送0。'}]
    put('rectification_results.json',{'version':'jm_pair_driver_rectification_results_v1','date':'2026-12-02',
        'baseline_head':HEAD,'items':items,'engineering_status':'DEVELOPMENT_VERIFIED_PENDING_INDEPENDENT_QA',
        'real_calls_authorized':0,'real_calls':0,'formal_metrics':'NOT_RUN','research_result':'NOT_RUN'})
    put('next_stage_admission.json',{'version':'jm_pair_driver_fix_admission_v1','date':'2026-12-02',
        'allowed':['独立质检本轮四项构造整改'],
        'status':'NOT_READY','reason':'PENDING_INDEPENDENT_QA','execution_admission':'NOT_READY','real_calls_authorized':0,
        'release_conditions':[i['id']+' 独立关闭' for i in items],
        'GP6':'PAUSED','formal_metrics':'NOT_RUN','old_PLAN-01':'BLOCKED','stop':True})
    put('handoff.json',{'version':'jm_pair_driver_fix_handoff_v1','date':'2026-12-02','repository':'NBU_Papper',
        'branch':'dev/jev-select','upstream':'origin/dev/jev-select','baseline_head':HEAD,
        'reviewed_development_commit':'1992bdfd9094801e7daafb5f8ad29333a2d10d05',
        'qa_handoff':OUT.with_name('JEV_JM_DESC_PAIR_DRIVER_QA_20261202_01').relative_to(ROOT).as_posix()+'/handoff.json',
        'report':REPORT.as_posix(),'rectification_results':'rectification_results.json','manifest':'delivery_manifest.json',
        'source_identity':'source_identity.json','protocol':'jev_jm_pair_constructed_execution_v2',
        'new_protocols':['send_stage_v1','invocation_v1','cancellation_v1'],
        'tests':{'new_directed':20,'driver_regression':49,'legacy_guards':9,'total_distinct_pytest':78},
        'evidence':['process.log','process_choice.log','cases.log','integrity.log','qa_tests_iter01.log','driver_regression.log','legacy_guards.log'],
        'development_status':'FOUR_ITEMS_VERIFIED','independent_qa':'PENDING','next_stage_admission':'NOT_READY',
        'execution_admission':'NOT_READY','real_calls_authorized':0,'real_calls':0,
        'not_run':['凭证、模型、真实许可、生产、真实订单及分叉','实际监测、LP、历史前缀重放、原候选池重建',
            '正式指标、GP6、研究收益','全量历史与旧业务回归','commit、push（本会话未授权）'],
        'limitations':['发送见证与 requests 分步写入若中断，按不一致拒绝，不隐式续发。',
            'head 仅允许落后完整有效尾记录一条；更多落后、缺失、断链及错身份拒绝。',
            '可证调用凭据仅在替身返回或抛出 Exception 后落盘；缺失凭据时实际次数 UNKNOWN。',
            '安全点取消在上次进程已停止且 batch 锁可取得时通过 cancellation_reason 保存，不能打断正在运行的物理/发送操作。',
            '构造批次根含绝对存储身份，复制目录后不得改签原 schedule；复验须新建根与身份。'],
        'stop':True})
    paths=[ROOT/REPORT,ROOT/INDEX]
    paths.extend(ROOT/BASE/name for name in ('episode.py','packaging_pair_driver.py','packaging_versions.py','tests/test_pair_driver.py'))
    paths.extend((ROOT/BASE/'schemas').glob('jm_pair_constructed_*_v2.schema.json'))
    paths.extend(ROOT/BASE/'schemas'/('jm_pair_constructed_'+kind+'_v1.schema.json') for kind in ('send_stage','invocation','cancellation'))
    paths.extend(p for p in OUT.rglob('*') if p.is_file() and p.name not in ('delivery_manifest.json','delivery_check.json'))
    rows=[]
    for path in sorted(set(paths)):
        raw=path.read_bytes();rows.append({'path':path.relative_to(ROOT).as_posix(),'bytes':len(raw),'sha256':hashlib.sha256(raw).hexdigest()})
    put('delivery_manifest.json',{'version':'jm_pair_driver_fix_manifest_v1','date':'2026-12-02','baseline_head':HEAD,
        'self_hash_excluded':True,'scope':'本单元新代码、Schema、定向本机证据及报告','files':rows,
        'historical_evidence_modified':False,'excludes':['delivery_manifest.json','delivery_check.json (post-seal verification result)','historical package contents (verified separately)']})
    print(json.dumps({'files':len(rows),'total_bytes':sum(r['bytes'] for r in rows),'status':'SEALED_NEW_DELIVERY_ONLY'}))


if __name__=='__main__':main()

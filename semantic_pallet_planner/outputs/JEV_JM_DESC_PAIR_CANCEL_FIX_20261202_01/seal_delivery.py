"""Seal this development delivery only. Historical receipts are never written."""
import importlib.metadata
import json
import hashlib
from pathlib import Path
import subprocess
import sys

from semantic_pallet_planner.jev_select import packaging_pair_driver as d
from semantic_pallet_planner.jev_select.contracts import digest

ROOT=Path(__file__).resolve().parents[3]
OUT=Path(__file__).resolve().parent
HEAD='e7f2902b62fc8ae068f09673d6b7198cbbb4929a'
DEV='ede137ea70986fe8417c1eb76240ffab9afc0780'
REPORT=Path('docs/03_阶段产出分析/Jev/Jev_JM配对取消证据双向校验与停点整改验收_20261202_04.md')
SRC=Path('semantic_pallet_planner/src/semantic_pallet_planner/jev_select')


def put(name,value):(OUT/name).write_text(json.dumps(value,ensure_ascii=False,indent=2)+'\n')


def main():
    for log,expected in (('cancellation_tests.log','37 passed'),('closed_regression.log','20 passed'),('legacy_guards.log','9 passed')):
        assert expected in (OUT/log).read_text(),log
    assert (OUT/'process.log').read_text().count('independent_cancel_recovery')==2
    identity=d.current_identity();put('source_identity.json',identity)
    put('sync.json',{'version':'jm_pair_cancel_fix_sync_v1','date':'2026-12-02','repository':'NBU_Papper',
        'branch':'dev/jev-select','upstream':'origin/dev/jev-select','entry_head':DEV,
        'entry_worktree':'CLEAN','entry_index':'CLEAN','pull_command':'git pull --ff-only',
        'first_exit':1,'first_error':'.git/FETCH_HEAD read-only','escalated_exit':0,'pull_mode':'FAST_FORWARD',
        'actual_head':subprocess.check_output(['git','rev-parse','HEAD'],cwd=ROOT,text=True).strip(),
        'required_qa_commit':HEAD,'required_qa_ancestor_check_exit':0,'conflict':False,
        'stash_reset_overwrite':False,'commit':'NOT_AUTHORIZED_NOT_RUN','push':'NOT_AUTHORIZED_NOT_RUN'})
    put('rectification_result.json',{'version':'jm_pair_cancel_fix_result_v1','date':'2026-12-02','issue':'DRV-QA-03',
        'development_status':'PASS','independent_status':'PENDING','baseline_head':HEAD,
        'closed_from_independent_qa':['DRV-QA-01','DRV-QA-02','DRV-QA-04'],
        'tests':{'cancel_new':30,'cancel_total':37,'closed_regression':20,'legacy_guards':9,'total_distinct':66},
        'process_recoveries':2,'additional_operations':{'selection':0,'decision_inputs':0,'monitor':0,'commit':0,'test_double':0},
        'behavior':{'missing_fact_with_cancelled_summary':'REFUSE_PRESERVE_SCENE',
            'contradictory_or_damaged_summary':'REFUSE_PRESERVE_SCENE',
            'valid_fact_missing_or_old_in_progress_summary':'RESTORE_SAME_CANCEL_POINT'},
        'full_denominator':4,'real_calls_authorized':0,'real_calls':0,'actual_solver_calls':0,
        'formal_metrics':'NOT_RUN','GP6':'PAUSED'})
    put('next_stage_admission.json',{'version':'jm_pair_cancel_fix_admission_v1','date':'2026-12-02',
        'status':'NOT_READY','reason':'DRV-QA-03_PENDING_INDEPENDENT_QA',
        'allowed':['本轮 DRV-QA-03 独立质检'],'execution_admission':'NOT_READY','real_calls_authorized':0,
        'preserved_closed':['DRV-QA-01','DRV-QA-02','DRV-QA-04'],
        'release_conditions':['DRV-QA-03 独立关闭'],'formal_metrics':'NOT_RUN','GP6':'PAUSED',
        'old_PLAN-01':'BLOCKED','stop':True})
    put('handoff.json',{'version':'jm_pair_cancel_fix_handoff_v1','date':'2026-12-02','repository':'NBU_Papper',
        'branch':'dev/jev-select','upstream':'origin/dev/jev-select','baseline_head':HEAD,'reviewed_development_commit':DEV,
        'parent_handoff':OUT.with_name('JEV_JM_DESC_PAIR_DRIVER_FIX_QA_20261202_01').relative_to(ROOT).as_posix()+'/handoff.json',
        'report':REPORT.as_posix(),'issue':'DRV-QA-03','development_status':'VERIFIED','independent_status':'PENDING',
        'preserved_closed':['DRV-QA-01','DRV-QA-02','DRV-QA-04'],'result':'rectification_result.json',
        'manifest':'delivery_manifest.json','source_identity':'source_identity.json','source_identity_digest':digest(identity),
        'schemas':'UNCHANGED_cancellation_v1_batch_v2','tests':{'cancel_new':30,'cancel_total':37,'closed_regression':20,'legacy_guards':9,'total_distinct':66},
        'evidence':['cancellation_before.log','cancellation_after.log','cancellation_tests.log','closed_regression.log',
                    'legacy_guards.log','process.log','missing_fact.log','frozen_integrity.log','commands.json'],
        'next_stage_admission':'NOT_READY','execution_admission':'NOT_READY','real_calls_authorized':0,'real_calls':0,
        'not_run':['模型凭证、真实许可、真实发送、生产、真实订单和分叉','实际监测、LP、历史前缀重放、原池重建',
                   '正式指标、GP6、满额及全量历史回归','commit/push（本会话未授权）'],
        'limits':['只处理已持久化取消事实；缺失/旧 IN_PROGRESS 汇总只能从同一有效取消记录恢复。',
                  '摘要、身份或已取消汇总内容矛盾均拒绝，不改写现场。',
                  '安全点取消在批次锁可取得时接入，不打断正在执行的操作。',
                  '替身根绑定绝对存储身份；复验须新建根，不改签旧 schedule。'],
        'stop':True})
    env={'python':sys.version.split()[0],**{k:importlib.metadata.version(k) for k in ('pytest','jsonschema','numpy','scipy')}}
    test='semantic_pallet_planner/src/semantic_pallet_planner/jev_select/tests/test_pair_driver.py'
    prefix='PYTHONDONTWRITEBYTECODE=1 PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 PYTHONPATH=semantic_pallet_planner/src python -m pytest '+test
    qa=OUT.with_name('JEV_JM_DESC_PAIR_DRIVER_FIX_QA_20261202_01').relative_to(ROOT).as_posix()
    op=OUT.relative_to(ROOT).as_posix()
    runs=[{'command':'git pull --ff-only','exit':1,'result':'SANDBOX_FETCH_HEAD_READ_ONLY'},
          {'command':'git pull --ff-only','sandbox_permissions':'require_escalated','exit':0,'result':'FAST_FORWARD_TO_'+HEAD},
          {'command':'git merge-base --is-ancestor '+HEAD+' HEAD','exit':0},
          {'command':'PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=semantic_pallet_planner/src python '+qa+'/recheck.py archive > '+op+'/archive_before.log 2>&1','exit':0,'result':'PASS'},
          {'command':'PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=semantic_pallet_planner/src python '+qa+'/recheck.py cancellation > '+op+'/cancellation_before.log 2>&1','exit':0,'result':'COUNTEREXAMPLES_CONFIRMED_BEFORE_CHANGE'},
          {'command':'PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=semantic_pallet_planner/src python '+qa+'/recheck.py cancellation > '+op+'/cancellation_after.log 2>&1','exit':0,'result':'BOTH_MISSING_FACT_CASES_REFUSED_ZERO_EXTRA'},
          {'command':prefix+" -k 'cancel_admission or cancel_authoritative or cancel_fact_summary or qa03' -x -v --durations=5 > "+op+'/cancellation_tests.log 2>&1','exit':0,'result':'37_PASSED_62_DESELECTED'},
          {'command':prefix+" -k 'qa01 or qa02 or qa04 or four_slots_exact or request_stage' -x -v --durations=5 > "+op+'/closed_regression.log 2>&1','exit':0,'result':'20_PASSED_79_DESELECTED'},
          {'command':"PYTHONDONTWRITEBYTECODE=1 PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 PYTHONPATH=semantic_pallet_planner/src:semantic_pallet_planner/tests/unit python -m pytest semantic_pallet_planner/tests/unit/test_packaging_jev_v13.py -k 'identity_and_root_tamper or native_mode_registered_but_no_permit or unbound_episode_route or native_transport_configuration_binding' -v > "+op+'/legacy_guards.log 2>&1','exit':0,'result':'9_PASSED_30_DESELECTED'}]
    for mode,log,result in [('process','process_initial.log','INITIAL_OBSERVATION_CUMULATIVE_PHYSICAL_COUNTS'),
                             ('process-final','process.log','SAME_CANCEL_POINT_ZERO_EXTRA_ALL_COUNTERS'),
                             ('missing','missing_fact.log','MISSING_FACT_REFUSED_SCENE_UNCHANGED')]:
        runs.append({'command':'PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=semantic_pallet_planner/src python '+op+'/verify_cancel.py '+mode+' > '+op+'/'+('process.log' if mode=='process' else log)+' 2>&1',
                     'exit':0,'result':result,'evidence':log,'child_exits':[23,0,23,0] if mode.startswith('process') else []})
    runs.extend([{'command':'PYTHONDONTWRITEBYTECODE=1 python '+op+'/verify_frozen.py > '+op+'/frozen_integrity.log 2>&1','exit':0,'result':'PASS'},
        {'command':'git diff --check','exit':0,'result':'PASS'},
        {'command':'PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=semantic_pallet_planner/src python '+op+'/seal_delivery.py','result_evidence':'delivery_manifest.json'},
        {'command':'PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=semantic_pallet_planner/src python '+op+'/check_delivery.py','result_evidence':'delivery_check.json'}])
    put('commands.json',{'version':'jm_pair_cancel_fix_commands_v1','date':'2026-12-02','environment':env,'runs':runs,
        'expected_refusals':'JevSelectError asserted in tests and probes; not pytest failures',
        'not_run':['full_budget','full_historical_regression','real_transport_or_solver','formal_metrics','GP6','commit','push']})
    files=[ROOT/REPORT,ROOT/REPORT.parent/'README.md',ROOT/SRC/'packaging_pair_driver.py',ROOT/SRC/'tests/test_pair_driver.py']
    files.extend(p for p in OUT.rglob('*') if p.is_file() and p.name not in ('delivery_manifest.json','delivery_check.json'))
    rows=[]
    for path in sorted(set(files)):
        raw=path.read_bytes();rows.append({'path':path.relative_to(ROOT).as_posix(),'bytes':len(raw),'sha256':hashlib.sha256(raw).hexdigest()})
    put('delivery_manifest.json',{'version':'jm_pair_cancel_fix_manifest_v1','date':'2026-12-02','baseline_head':HEAD,
        'self_hash_excluded':True,'scope':'仅本单元取消整改源码、定向证据、报告与导航','files':rows,
        'historical_evidence_modified':False,'excludes':['delivery_manifest.json','delivery_check.json (post-seal verification result)','historical package contents (verified with original manifests)']})
    print(json.dumps({'status':'SEALED_NEW_DELIVERY_ONLY','files':len(rows),'bytes':sum(r['bytes'] for r in rows)}))


if __name__=='__main__':main()

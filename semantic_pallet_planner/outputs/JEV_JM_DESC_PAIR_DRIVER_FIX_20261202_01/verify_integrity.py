"""Read-only inventory checks; historical source identity stays historical."""
import hashlib
import json
from pathlib import Path
import subprocess

ROOT=Path(__file__).resolve().parents[3]
OUT=Path(__file__).resolve().parent
DEV=OUT.with_name('JEV_JM_DESC_PAIR_DRIVER_20261201_01')
QA=OUT.with_name('JEV_JM_DESC_PAIR_DRIVER_QA_20261202_01')
START_QA=OUT.with_name('JEV_JM_DESC_PAIR_START_QA_20261201_02')
HEAD='6186862c08f201e64469da86c5195301e846f6ef'
BASE='semantic_pallet_planner/src/semantic_pallet_planner/jev_select/'


def read(path):return json.loads(path.read_text())


def blob(path,ref):return subprocess.check_output(['git','show',ref+':'+path],cwd=ROOT)


def rows_check(rows, historical_source=None, navigation_ref=None):
    for row in rows:
        path=row['path']
        if historical_source and path.startswith('semantic_pallet_planner/src/'):
            raw=blob(path,historical_source)
        elif navigation_ref and path=='docs/03_阶段产出分析/Jev/README.md':
            raw=blob(path,navigation_ref)
        else:raw=(ROOT/path).read_bytes()
        assert len(raw)==row['bytes'] and hashlib.sha256(raw).hexdigest()==row['sha256'],path
    return len(rows)


def main():
    identity=read(DEV/'source_identity.json')
    facts={'entry_head':HEAD,'current_head':subprocess.check_output(['git','rev-parse','HEAD'],cwd=ROOT,text=True).strip(),
        'developer_manifest':rows_check(read(DEV/'delivery_manifest.json')['files'],historical_source='1992bdfd9',navigation_ref='1992bdfd9'),
        'developer_historical_runtime_source':rows_check(identity['source']['source_files'],historical_source='1992bdfd9'),
        'original_protected_files':rows_check(read(DEV/'original_integrity.json')['files']),
        'parent_qa_manifest':rows_check(read(START_QA/'delivery_manifest.json')['files']),
        'driver_qa_manifest':rows_check(read(QA/'delivery_manifest.json')['files'],navigation_ref=HEAD)}
    protected=['packaging_jev_v13.py','packaging_remote.py','packaging_offline_pair.py',
        'packaging_archive_prefix.py','execution.py','stability/monitor.py','stability/exact_adapter.py',
        'stability/balance_adapter.py']
    protected.extend('schemas/jm_pair_constructed_'+kind+'_v1.schema.json' for kind in
        ('execution','schedule','authorization','activation','journal','batch'))
    for name in protected:assert (ROOT/BASE/name).read_bytes()==blob(BASE+name,HEAD),name
    facts['unchanged_production_and_legacy_files']=protected
    facts['historical_evidence_re_signed']=False
    facts['status']='PASS'
    (OUT/'integrity_result.json').write_text(json.dumps(facts,ensure_ascii=False,indent=2)+'\n')
    print(json.dumps(facts,ensure_ascii=False,sort_keys=True))


if __name__=='__main__':main()

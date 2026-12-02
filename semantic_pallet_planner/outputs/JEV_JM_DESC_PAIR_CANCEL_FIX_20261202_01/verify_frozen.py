"""Read-only old manifests and unchanged code checks; no historical re-signing."""
import ast
import hashlib
import json
from pathlib import Path
import subprocess

ROOT=Path(__file__).resolve().parents[3]
OUT=Path(__file__).resolve().parent
HEAD='e7f2902b62fc8ae068f09673d6b7198cbbb4929a'
DEV='ede137ea70986fe8417c1eb76240ffab9afc0780'
SRC='semantic_pallet_planner/src/semantic_pallet_planner/jev_select/'
NAV='docs/03_阶段产出分析/Jev/README.md'
FIX=OUT.with_name('JEV_JM_DESC_PAIR_DRIVER_FIX_20261202_01')
QA=OUT.with_name('JEV_JM_DESC_PAIR_DRIVER_FIX_QA_20261202_01')


def read(path):return json.loads(path.read_bytes())


def blob(rev,path):return subprocess.check_output(['git','show',rev+':'+path],cwd=ROOT)


def rows_check(rows,revision):
    for row in rows:
        path=row['path']
        raw=blob(revision,path) if path.startswith(SRC) or path==NAV else (ROOT/path).read_bytes()
        assert len(raw)==row['bytes'] and hashlib.sha256(raw).hexdigest()==row['sha256'],path
    return len(rows)


def main():
    identity=read(FIX/'source_identity.json')
    facts={'qa_manifest':rows_check(read(QA/'delivery_manifest.json')['files'],HEAD),
           'reviewed_manifest':rows_check(read(FIX/'delivery_manifest.json')['files'],DEV),
           'reviewed_historical_source':rows_check(identity['source']['source_files'],DEV)}
    protected=['episode.py','packaging_versions.py','contracts.py','packaging_remote.py','packaging_jev_v13.py',
               'execution.py','packaging_archive_prefix.py','packaging_offline_pair.py',
               'stability/monitor.py','stability/exact_adapter.py','stability/balance_adapter.py']
    protected.extend(p.relative_to(ROOT/SRC).as_posix() for p in (ROOT/SRC/'schemas').glob('jm_pair_constructed_*.schema.json'))
    for name in protected:assert (ROOT/SRC/name).read_bytes()==blob(HEAD,SRC+name),name
    old=ast.parse(blob(DEV,SRC+'packaging_pair_driver.py'))
    new=ast.parse((ROOT/SRC/'packaging_pair_driver.py').read_text())
    def definitions(tree):return {node.name:ast.dump(node,include_attributes=False) for node in tree.body if isinstance(node,(ast.FunctionDef,ast.ClassDef))}
    old,new=definitions(old),definitions(new)
    changed={name for name in old if old[name]!=new[name]}
    added=set(new)-set(old)
    assert changed=={'_cancellation','batch_result'} and added=={'_saved_batch'},(changed,added)
    facts.update(status='PASS',unchanged_production_schema_files=protected,changed_definitions=sorted(changed),
                 added_definitions=sorted(added),historical_evidence_re_signed=False)
    (OUT/'frozen_integrity.json').write_text(json.dumps(facts,ensure_ascii=False,indent=2)+'\n')
    print(json.dumps(facts,ensure_ascii=False,sort_keys=True))


if __name__=='__main__':main()

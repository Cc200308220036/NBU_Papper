"""Seal the completed construction delivery; do not regenerate its examples."""
import hashlib
import json
from pathlib import Path
import re
import subprocess

OUT=Path(__file__).resolve().parent.relative_to(Path.cwd())
REPORT=Path('docs/03_阶段产出分析/Jev/Jev_JM配对驱动四槽隔离与恢复构造验收_20261201_01.md')
NAV=Path('docs/03_阶段产出分析/Jev/README.md')
BASE=Path('semantic_pallet_planner/src/semantic_pallet_planner/jev_select')
HEAD='827d8c25d4def584ae10354f16463e0415fc02fe'


def load(path):return json.loads(Path(path).read_bytes())
def write(name,value):(OUT/name).write_text(json.dumps(value,ensure_ascii=False,indent=2)+'\n')


def main():
    assert subprocess.check_output(['git','rev-parse','HEAD'],text=True).strip()==HEAD
    assert subprocess.check_output(['git','rev-parse','origin/dev/jev-select'],text=True).strip()==HEAD
    subprocess.run(['git','diff','--cached','--quiet'],check=True)
    subprocess.run(['git','diff','--check'],check=True)
    protected=load(OUT/'protected_before.json')['files']
    identity=load(OUT/'source_identity.json')
    for row in protected+identity['source']['source_files']:
        raw=Path(row['path']).read_bytes()
        assert len(raw)==row['bytes'] and hashlib.sha256(raw).hexdigest()==row['sha256'],row['path']
    assert hashlib.sha256((BASE/'tests/test_pair_driver.py').read_bytes()).hexdigest()==identity['driver_tests_sha256']
    visual=Path('report/visualization/GP6_EMS_原指令与靠角指令对比_20261123/index.html')
    assert visual.read_bytes()==subprocess.check_output(['git','show',HEAD+':'+str(visual)])
    tests=load(OUT/'test_results.json')
    assert tests['driver']['passed']==49 and tests['offline']['passed']==122 and tests['legacy_guards']['passed']==9
    assert tests['total_passed']==180
    assert 'FINAL_TEST_STATUS_PENDING' not in REPORT.read_text()
    links=[]
    nav_row=next(line for line in NAV.read_text().splitlines() if REPORT.name in line)
    for doc,text in ((REPORT,REPORT.read_text()),(NAV,nav_row)):
        for target in re.findall(r'\[[^\]]*\]\(([^)]+)\)',text):
            resolved=(doc.parent/target.split('#')[0]).resolve()
            assert resolved.exists() or resolved==(OUT/'delivery_manifest.json').resolve(),(doc,target)
            links.append({'document':str(doc),'target':target})
    code=[BASE/name for name in ('contracts.py','episode.py','packaging_versions.py','packaging_pair_driver.py',
        'tests/test_pair_driver.py','configs/jm_pair_constructed_evidence_v1.json')]
    code+=list(BASE.glob('schemas/jm_pair_constructed_*_v1.schema.json'))
    files={str(path) for path in code+[REPORT,NAV]}
    files.update(str(path) for path in OUT.rglob('*') if path.is_file() and path.name not in ('delivery_manifest.json','delivery_check.json'))
    files.add(str(OUT/'delivery_check.json'))
    changed=subprocess.check_output(['git','diff','--name-only','-z'],text=True).split('\0')
    untracked=subprocess.check_output(['git','ls-files','--others','--exclude-standard','-z'],text=True).split('\0')
    assert {p for p in changed+untracked if p} <= files|{str(OUT/'delivery_manifest.json')}
    write('delivery_check.json',{'version':'jm_pair_driver_delivery_check_v1','manifest_files':len(files),
        'source_files_checked':len(identity['source']['source_files']),'protected_files_checked':len(protected),
        'scope':'VERIFIED','index':'CLEAN','diff_check':'PASS','links':links,'GP6_visualization':'UNCHANGED',
        'independent_QA':'PENDING','execution_admission':'NOT_READY','real_calls_authorized':0})
    rows=[]
    for name in sorted(files):
        raw=Path(name).read_bytes();rows.append({'path':name,'bytes':len(raw),'sha256':hashlib.sha256(raw).hexdigest()})
    write('delivery_manifest.json',{'version':'jm_pair_driver_delivery_manifest_v1','date':'2026-12-01',
        'timezone':'Asia/Shanghai','synced_head':HEAD,'reviewed_development_commit':'14737f78ef6014cd331a645a750885efbfc43cb8',
        'self_hash_excluded':True,'files':rows,'independent_QA':'PENDING','real_calls_authorized':0,
        'execution_admission':'NOT_READY','historical_originals':'UNCHANGED; bound via original_integrity.json'})
    for row in rows:
        raw=Path(row['path']).read_bytes()
        assert len(raw)==row['bytes'] and hashlib.sha256(raw).hexdigest()==row['sha256']
    for link in links:assert (Path(link['document']).parent/link['target'].split('#')[0]).exists()
    print(json.dumps({'files':len(rows),'links':len(links),'source':'MATCH','protected':'UNCHANGED','index':'CLEAN'},ensure_ascii=False))


if __name__=='__main__':main()

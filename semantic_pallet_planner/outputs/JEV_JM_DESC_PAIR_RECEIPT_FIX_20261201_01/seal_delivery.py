"""Check new report links, scope and artifact bytes; seal only this delivery."""
import hashlib
import json
from pathlib import Path
import re
import subprocess
from urllib.parse import unquote

ROOT = Path.cwd()
OUT = Path(__file__).resolve().parent.relative_to(ROOT)
REPORT = Path('docs/03_阶段产出分析/Jev/Jev_JM新配对起点收据交接两项整改验收_20261201_01.md')
NAV = Path('docs/03_阶段产出分析/Jev/README.md')
BASE = Path('semantic_pallet_planner/src/semantic_pallet_planner/jev_select')
CODE = [BASE/name for name in ('packaging_offline_pair.py', 'packaging_versions.py',
                              'tests/test_offline_pair.py', 'schemas/jm_offline_pair_input_v2.schema.json')]


def write(name, value):
    (OUT/name).write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n')


def main():
    # Validate links authored this round; do not silently rewrite old navigation.
    nav_row = next(line for line in NAV.read_text().splitlines() if REPORT.name in line)
    links = []
    for document, text in ((REPORT, REPORT.read_text()), (NAV, nav_row)):
        for link in re.findall(r'\[[^\]]*\]\(([^)]+)\)', text):
            target = unquote(link.split('#')[0])
            assert target and '://' not in target
            resolved = document.parent / target
            # The manifest is the output of this check; verify that one link
            # after writing it, without creating a placeholder sealed record.
            assert resolved.exists() or resolved.resolve() == (OUT/'delivery_manifest.json').resolve(), (document, target)
            links.append({'document':str(document),'target':target})
    subprocess.run(['git','diff','--check'],check=True)
    subprocess.run(['git','diff','--cached','--quiet'],check=True)
    files = {str(path) for path in CODE + [REPORT,NAV]}
    files.update(str(path) for path in OUT.rglob('*') if path.is_file()
                 and path.name not in ('delivery_manifest.json','delivery_check.json'))
    files.add(str(OUT/'delivery_check.json'))
    changed = subprocess.check_output(['git','diff','--name-only','-z'],text=True).strip('\0').split('\0')
    untracked = subprocess.check_output(['git','ls-files','--others','--exclude-standard','-z'],text=True).strip('\0').split('\0')
    changed = [path for path in changed if path]
    untracked = [path for path in untracked if path]
    assert set(changed + untracked) <= files | {str(OUT/'delivery_manifest.json')}, set(changed + untracked) - files
    write('delivery_check.json',{'version':'jm_pair_receipt_fix_delivery_check_v1',
          'status':'LOCALLY_VERIFIED_PENDING_INDEPENDENT_QA','manifest_file_count':len(files),
          'links_checked':len(links),'links':links,'changed_scope_exact':True,
          'index':'CLEAN','diff_check':'PASS','manifest_self_excluded':True})
    rows=[]
    for name in sorted(files):
        raw=Path(name).read_bytes()
        rows.append({'path':name,'bytes':len(raw),'sha256':hashlib.sha256(raw).hexdigest()})
    write('delivery_manifest.json',{'version':'jm_pair_receipt_fix_delivery_manifest_v1',
          'date':'2026-12-01','timezone':'Asia/Shanghai',
          'synced_head':'f90cdd2411056b71cb098fba34c57dc2a27acbb8',
          'reviewed_development_commit':'f6dab280bfff6f752da3ef135b623c817155b9a0',
          'scope':['PAIR-QA-01','PAIR-QA-02'],'self_hash_excluded':True,'files':rows,
          'historical_artifacts':'UNCHANGED; bound by protected_before.json/original_integrity.json',
          'independent_QA':'PENDING','execution_admission':'NOT_READY','real_calls_authorized':0})
    for row in rows:
        raw=Path(row['path']).read_bytes()
        assert len(raw)==row['bytes'] and hashlib.sha256(raw).hexdigest()==row['sha256']
    for link in links:
        assert (Path(link['document']).parent/link['target']).exists()
    print(json.dumps({'manifest_files':len(rows),'links_checked':len(links),'scope':'VERIFIED',
                      'bytes':'VERIFIED','index':'CLEAN'},ensure_ascii=False))


if __name__ == '__main__':
    main()

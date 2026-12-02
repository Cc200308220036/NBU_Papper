"""Read-only final checks for this new package, source identity and report links."""
import hashlib
import json
from pathlib import Path
import re
import sys
from urllib.parse import unquote

from semantic_pallet_planner.jev_select import packaging_pair_driver as d
from semantic_pallet_planner.jev_select.contracts import digest
from semantic_pallet_planner.jev_select.packaging_versions import JM_PAIR_DRIVER_SCHEMAS
from jsonschema import Draft202012Validator

ROOT=Path(__file__).resolve().parents[3]
OUT=Path(__file__).resolve().parent
REPORT=ROOT/'docs/03_阶段产出分析/Jev/Jev_JM配对驱动四项构造整改与恢复验收_20261202_02.md'


def main():
    manifest=json.loads((OUT/'delivery_manifest.json').read_text())
    for row in manifest['files']:
        raw=(ROOT/row['path']).read_bytes()
        assert len(raw)==row['bytes'] and hashlib.sha256(raw).hexdigest()==row['sha256'],row['path']
    identity=json.loads((OUT/'source_identity.json').read_text())
    assert identity==d.current_identity(), 'new construction source identity drift'
    for name in JM_PAIR_DRIVER_SCHEMAS.values():
        value=json.loads((ROOT/'semantic_pallet_planner/src/semantic_pallet_planner/jev_select/schemas'/(name+'.schema.json')).read_text())
        Draft202012Validator.check_schema(value)
    assert REPORT.name in (REPORT.parent/'README.md').read_text()
    links=[]
    for target in re.findall(r'\]\(([^)]+)\)',REPORT.read_text()):
        if re.match(r'^[a-zA-Z]+:',target):continue
        local=target.split('#',1)[0]
        resolved=(REPORT.parent/unquote(local)).resolve()
        assert resolved==(OUT/'delivery_check.json') or resolved.exists(),target
        links.append(target)
    for name in ('cases/process_monitored','cases/process_committed','cases/process_choice_monitored','cases/process_choice_committed'):
        before=json.loads((OUT/name/'interruption_observation.json').read_text())
        after=json.loads((OUT/name/'recovery_observation.json').read_text())
        assert before['selection']==after['selection'] and before['monitor']==after['monitor']
        assert before['pid']!=after['pid'] and after['status']=='COMPLETE'
    result={'status':'PASS','manifest_files':len(manifest['files']),
        'schemas':len(JM_PAIR_DRIVER_SCHEMAS),'report_links':len(links),'source_identity_digest':digest(identity),
        'independent_process_recoveries':4}
    (OUT/'delivery_check.json').write_text(json.dumps(result,ensure_ascii=False,indent=2)+'\n')
    print(json.dumps(result,ensure_ascii=False,sort_keys=True))


if __name__=='__main__':main()

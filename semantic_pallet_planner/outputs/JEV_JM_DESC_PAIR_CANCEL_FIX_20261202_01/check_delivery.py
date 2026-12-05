"""Read-only final byte, identity, link and cancellation checks with local guards."""
from contextlib import ExitStack
import hashlib
import json
from pathlib import Path
import re
import runpy
from urllib.parse import unquote

ROOT=Path(__file__).resolve().parents[3]
OUT=Path(__file__).resolve().parent
REPORT=ROOT/'docs/03_阶段产出分析/Jev/Jev_JM配对取消证据双向校验与停点整改验收_20261202_04.md'


def read(path):return json.loads(path.read_bytes())


def main():
    rows=read(OUT/'delivery_manifest.json')['files']
    for row in rows:
        raw=(ROOT/row['path']).read_bytes()
        assert len(raw)==row['bytes'] and hashlib.sha256(raw).hexdigest()==row['sha256'],row['path']
    probe=runpy.run_path(str(OUT/'verify_cancel.py'));f=probe['f'];d=probe['d']
    identity=read(OUT/'source_identity.json')
    assert identity==d.current_identity()
    links=[]
    for target in re.findall(r'\]\(([^)]+)\)',REPORT.read_text()):
        if re.match(r'^[a-zA-Z]+:',target):continue
        path=(REPORT.parent/unquote(target.split('#',1)[0])).resolve()
        assert path==(OUT/'delivery_check.json') or path.exists(),target
        links.append(target)
    assert REPORT.name in (REPORT.parent/'README.md').read_text()
    with ExitStack() as stack:
        f['guards'](stack)
        for point in ('before_start','b_monitored'):
            location=OUT/'cases'/('process_final_'+point)
            s=read(location/'schedule.json');before=read(location/'interruption.json');after=read(location/'recovery.json')
            assert s['executions'][0]['runtime_identity']==identity
            assert before['pid']!=after['resume_pid'] and after['seed_pid']==before['pid']
            assert all(v==0 for v in after['additional'].values()) and after['planned_slots']==4
            assert d.batch_result(s)==before['expected_result']==read(location/'batch_state.json')
            assert hashlib.sha256((location/'cancellation.json').read_bytes()).hexdigest()==before['cancellation_sha256']
            location=OUT/'cases'/('missing_fact_'+point);s=read(location/'schedule.json')
            record=read(location/'refusal_observation.json')
            assert record['scene_unchanged'] and all(v==0 for v in record['additional'].values())
            assert f['digest'](read(location/'original_cancellation.json'))==read(location/'batch_state.json')['cancellation_digest']
            try:d.batch_result(s)
            except f['JevSelectError'] as exc:assert exc.code=='pair_missing_cancellation'
            else:raise AssertionError('missing cancellation accepted')
    result={'status':'PASS','manifest_files':len(rows),'report_links':len(links),
            'source_identity_digest':f['digest'](identity),'independent_process_recoveries':2,
            'persisted_missing_fact_refusals':2,'real_calls_authorized':0,'real_calls':0}
    (OUT/'delivery_check.json').write_text(json.dumps(result,ensure_ascii=False,indent=2)+'\n')
    print(json.dumps(result,ensure_ascii=False,sort_keys=True))


if __name__=='__main__':main()

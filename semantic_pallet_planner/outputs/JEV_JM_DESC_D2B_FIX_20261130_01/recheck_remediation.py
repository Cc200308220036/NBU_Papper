"""Only offline saved evidence/QA mutations, temporary copies and CLI probes.

The historical QA script is imported unchanged, without running its main. Its
main intentionally binds the reviewed source bytes and a different machine's
identity; those assertions must not be resigned to fit this repair.
"""
import argparse
import copy
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile

from semantic_pallet_planner.jev_select import packaging_archive_prefix as v

ROOT = Path.cwd()
QA = Path('semantic_pallet_planner/outputs/JEV_JM_DESC_D2B_QA_20261130_01')
DEV = Path('semantic_pallet_planner/outputs/JEV_JM_DESC_D2B_20261130_01')
HERE = Path(__file__).parent


def load_qa():
    spec = importlib.util.spec_from_file_location('frozen_d2b_qa_probes', QA/'recheck.py')
    qa = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(qa)
    return qa


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--baseline', action='store_true')
    args = parser.parse_args()
    qa = load_qa()
    # All archived QA payloads stay pinned. Do not update historical manifests.
    for ref in json.loads((QA/'delivery_manifest.json').read_text())['files']:
        raw = Path(ref['path']).read_bytes()
        assert len(raw) == ref['bytes'] and v.sha(raw) == ref['sha256']
    request = v.prepare_input(ROOT)
    docs, before = v.load_originals(ROOT, request, v.Checks())
    protected = dict(before)
    for directory in (DEV, QA):
        for p in directory.iterdir():
            if p.is_file(): protected[str(p)] = p.read_bytes()
    for p in (Path('report/visualization/gp6-instruction-comparison/index.html'),
              Path('report/visualization/GP6_EMS_原指令与靠角指令对比_20261123/index.html')):
        if p.exists(): protected[str(p)] = p.read_bytes()
    result, envelope = v.validate_archive(ROOT, request)
    assert result['status'] == 'VALID' and envelope['classification'] == 'NON_EXECUTABLE'
    archived = json.loads((DEV/'start_evidence.json').read_text())
    for field in ('evidence','target','fixed_pair','observed_prefix','saved_bindings','historical_identity'):
        assert envelope[field] == archived[field], field
    probes = {}
    for name, mutation, code in [
        ('stage_1_duplicate_stage_2_receive', qa.duplicated_receive, 'FIXED_STAGE_CURSOR'),
        ('future_item_id_in_public_candidate_load_change', qa.future_load_projection, 'PUBLIC_LOAD_ALIAS_NOT_OBSERVED'),
        ('wrong_monitor_candidate_digest_with_updated_outer_seals', qa.monitor_outer_mismatch, 'MONITOR_OUTER_BINDING'),
    ]:
        probe = qa.with_resealed_copy(docs, before, mutation, request)
        if not args.baseline:
            assert probe['semantic']['status'] == 'REJECTED', probe
            assert probe['semantic']['failure']['code'] == code, probe
            assert probe['public_envelope'] is None
            assert probe['public_unchanged_byte_anchor']['code'] == 'ORIGINAL_BYTES'
        probes[name] = probe
    overflow_raw = v.canonical(request).encode()[:-1] + b',"unexpected":1e400}'
    try:
        bad_result, bad_envelope = v.validate_archive(ROOT, v.strict_load(overflow_raw))
    except Exception as exc:
        overflow = {'status':'RAISED','type':type(exc).__name__,'code':getattr(exc,'code',None)}
        assert args.baseline
    else:
        overflow = {'validation_result':bad_result,'evidence_envelope':bad_envelope}
        assert bad_result['status'] == 'REJECTED' and bad_envelope is None
        assert bad_result['failure'] == {'code':'INPUT_NOT_CANONICAL','path':'<input>','pointer':'/unexpected'}
        assert bad_result['input_digest'] is None and bad_result['input_digest_status'] == 'UNAVAILABLE'
        v.validate_schema(bad_result['version'], bad_result)
    with tempfile.TemporaryDirectory() as temp:
        p = Path(temp)/'overflow.json'; p.write_bytes(overflow_raw)
        cli = subprocess.run([sys.executable,'-B','-m',v.__name__,'--input',str(p)],capture_output=True,text=True)
        overflow['cli'] = {'returncode':cli.returncode,'stdout_empty':not cli.stdout,
                           'stderr_contains_traceback':'Traceback' in cli.stderr}
        assert cli.returncode == 1
        if not args.baseline:
            body = json.loads(cli.stdout)
            assert cli.stderr == '' and body['evidence_envelope'] is None
            assert body['validation_result']['failure'] == {'code':'INPUT_NOT_CANONICAL','path':str(p),'pointer':'/unexpected'}
            assert body['validation_result']['input_digest'] is None
            v.validate_schema(body['validation_result']['version'], body['validation_result'])
            overflow['cli']['failure'] = body['validation_result']['failure']
            overflow['cli']['input_digest_status'] = body['validation_result']['input_digest_status']
    integrity = []
    for p, raw in protected.items():
        after = Path(p).read_bytes(); assert after == raw
        integrity.append({'path':p,'bytes':len(raw),'before_sha256':v.sha(raw),'after_sha256':v.sha(after)})
    print(json.dumps({'mode':'BASELINE' if args.baseline else 'REPAIRED',
        'historical_QA_script_sha256':v.sha((QA/'recheck.py').read_bytes()),
        'legitimate':{'input':request,'validation_result':result,'evidence_envelope':envelope},
        'saved_facts':qa.saved_facts(docs),'independent_resealed_copy_probes':probes,
        'overflow_input_probe':overflow,'original_count':len(before),'protected_integrity':integrity,
        'scope':'saved evidence only; no production start, replay, candidate rebuild, monitor or solver'},
        ensure_ascii=False,indent=2))


if __name__ == '__main__':
    main()

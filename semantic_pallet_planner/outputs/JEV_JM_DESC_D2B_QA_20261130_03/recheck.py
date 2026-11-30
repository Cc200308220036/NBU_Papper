"""Independently recheck the JM-D2B input boundary repair. Run from repo root."""
import hashlib
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile

from semantic_pallet_planner.jev_select import packaging_archive_prefix as validator
from semantic_pallet_planner.jev_select.contracts import validate_schema

ROOT = Path.cwd()
OUT = Path("semantic_pallet_planner/outputs")
DEV = OUT / "JEV_JM_DESC_D2B_INPUT_FIX_20261130_01"
QA01 = OUT / "JEV_JM_DESC_D2B_QA_20261130_01"
QA02 = OUT / "JEV_JM_DESC_D2B_QA_20261130_02"
REVIEWED = "356fa0911396a2231bd597be9a36eeea349a0428"
NAV = "docs/03_阶段产出分析/Jev/README.md"
SAVED_BINDINGS = ("target", "fixed_pair", "observed_prefix", "historical_identity", "saved_bindings", "evidence")


def read(path):
    return json.loads(path.read_bytes())


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def check_rows(rows, nav_commit=None):
    saved = {}
    for row in rows:
        path = row["path"]
        assert path not in saved
        if path == NAV and nav_commit:
            raw = subprocess.check_output(["git", "show", f"{nav_commit}:{path}"])
        else:
            raw = Path(path).read_bytes()
        assert len(raw) == row["bytes"] and sha(raw) == row["sha256"], path
        saved[path] = raw
    return saved


def verify_seal(result, digest):
    validate_schema(result["version"], result)
    assert result["record_digest"] == digest({k: v for k, v in result.items() if k != "record_digest"})


def refusal(result, envelope, *, code, path, pointer, digest_status, digest):
    verify_seal(result, digest)
    assert result["status"] == "REJECTED" and result["version"] == "jev_jm_archive_prefix_result_v2"
    assert result["failure"] == {"code": code, "path": str(path), "pointer": pointer}
    assert result["input_digest_status"] == digest_status
    assert (result["input_digest"] is None) == (digest_status == "UNAVAILABLE")
    assert envelope is None
    return {"failure": result["failure"], "input_digest_status": digest_status, "input_digest": result["input_digest"],
            "result_seal": result["record_digest"], "has_envelope": False}


def main():
    manifests = {"development": len(check_rows(read(DEV / "delivery_manifest.json")["files"], nav_commit=REVIEWED))}
    for qa in (QA01, QA02):
        manifests[qa.name] = len(check_rows(read(qa / "delivery_manifest.json")["files"]))
    archive_identity = read(DEV / "source_identity.json")["current_validator_identity"]
    source_rows = check_rows(archive_identity["source_files"])
    integrity = read(DEV / "protected_before.json")["files"]
    protected = check_rows(integrity)
    after_rows = {row["path"]: row for row in read(DEV / "original_integrity.json")["files"]}
    assert set(protected) == set(after_rows)
    assert all(sha(raw) == after_rows[path]["after_sha256"] for path, raw in protected.items())

    spec = importlib.util.spec_from_file_location("frozen_jm_independent_probes", QA01 / "recheck.py")
    prior = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(prior)
    digest = prior.digest
    request = validator.prepare_input(ROOT)
    docs, originals = validator.load_originals(ROOT, request, validator.Checks())
    assert len(originals) == 50 and all(protected[path] == raw for path, raw in originals.items())
    facts = prior.saved_facts(docs)
    result, envelope = validator.validate_archive(ROOT, request)
    assert result["status"] == "VALID" and envelope["classification"] == "NON_EXECUTABLE"
    archived_request = read(DEV / "archive_input.json")
    archived_result = read(DEV / "validation_result.json")
    archived_envelope = read(DEV / "start_evidence.json")
    for entry in (result, envelope, archived_result, archived_envelope):
        verify_seal(entry, digest)
    validate_schema(archived_request["version"], archived_request)
    assert result["input_digest"] == digest(request)
    assert archived_result["input_digest"] == digest(archived_request)
    assert envelope["validation_result_digest"] == digest(result)
    assert archived_envelope["validation_result_digest"] == digest(archived_result)
    assert request["current_validator_identity"]["source_digest"] == archive_identity["source_digest"]
    assert archive_identity["source_digest"] == digest(archive_identity["source_files"])
    assert archived_request["current_validator_identity"] == archived_result["current_validator_identity"] == archive_identity
    old = read(OUT / "JEV_JM_DESC_D2B_20261130_01" / "start_evidence.json")
    assert all(envelope[key] == archived_envelope[key] == old[key] for key in SAVED_BINDINGS)

    semantic = {}
    for name, mutation, code in [
        ("D2B-QA-01", prior.duplicated_receive, "FIXED_STAGE_CURSOR"),
        ("D2B-QA-02", prior.future_load_projection, "PUBLIC_LOAD_ALIAS_NOT_OBSERVED"),
        ("monitor_binding", prior.monitor_outer_mismatch, "MONITOR_OUTER_BINDING"),
    ]:
        probe = prior.with_resealed_copy(docs, originals, mutation, request)
        assert probe["semantic"]["status"] == "REJECTED" and probe["semantic"]["failure"]["code"] == code
        assert probe["public_unchanged_byte_anchor"]["code"] == "ORIGINAL_BYTES" and probe["public_envelope"] is None
        semantic[name] = probe

    excessive = b'{"unexpected":' + b'[' * 1500 + b'0' + b']' * 1500 + b'}'
    deep = 0
    for _ in range(1500):
        deep = [deep]
    schema_refusal = "SAVED_SCHEMA_jev_jm_archive_prefix_input_v1"
    cases = [
        ("surrogate_value", b'{"extra":{"label":"\\ud800"}}', "INPUT_INVALID_UNICODE", "/extra/label", "UNAVAILABLE"),
        ("surrogate_key", b'{"extra":{"\\ud800":0}}', "INPUT_INVALID_UNICODE", "/extra", "UNAVAILABLE"),
        ("surrogate_pointer_escape", b'{"a/b~c":[{"label":"\\udfff"}]}', "INPUT_INVALID_UNICODE", "/a~1b~0c/0/label", "UNAVAILABLE"),
        ("excessive_nesting", excessive, "INPUT_NESTING_TOO_DEEP", "", "UNAVAILABLE"),
        ("overflow", b'{"extra":{"a/b~c":[-1e400]}}', "INPUT_NOT_CANONICAL", "/extra/a~1b~0c/0", "UNAVAILABLE"),
        ("ordinary_extra", prior.canonical({**request, "unexpected": 1}), schema_refusal, "", "CANONICAL"),
        ("valid_unicode_scalar", b'{"extra":"\\ud83d\\ude00"}', schema_refusal, "", "CANONICAL"),
    ]
    probes = {}
    with tempfile.TemporaryDirectory() as temp:
        for index, (name, raw, code, pointer, digest_status) in enumerate(cases):
            path = Path(temp) / f"输入-{index}.json"
            path.write_bytes(raw)
            value = {"unexpected": deep} if name == "excessive_nesting" else validator.strict_load(raw)
            api, api_envelope = validator.validate_archive(ROOT, value, input_path=path)
            expected = dict(code=code, path=path, pointer=pointer, digest_status=digest_status, digest=digest)
            proc = subprocess.run([sys.executable, "-B", "-m", validator.__name__, "--input", str(path)],
                                  capture_output=True, text=True, check=False)
            assert proc.returncode == 1 and proc.stderr == ""
            body = json.loads(proc.stdout)
            probes[name] = {
                "api": refusal(api, api_envelope, **expected),
                "cli": {**refusal(body["validation_result"], body["evidence_envelope"], **expected),
                        "exit": proc.returncode, "stderr_empty": True},
            }
    assert all(Path(path).read_bytes() == raw for path, raw in protected.items())
    print(json.dumps({
        "reviewed_head": REVIEWED, "manifest_rows_verified": manifests, "source_files_verified": len(source_rows),
        "protected_bytes_unchanged": len(protected), "original_bytes_unchanged": len(originals),
        "positive": {"status": result["status"], "classification": envelope["classification"],
                     "saved_check_count": len(result["checks"]), "historical_bindings_equal": True,
                     "result_seal": result["record_digest"], "envelope_seal": envelope["record_digest"],
                     "local_validator_identity": request["current_validator_identity"], "saved_facts": facts},
        "semantic_probes": semantic, "input_probes": probes,
    }, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()

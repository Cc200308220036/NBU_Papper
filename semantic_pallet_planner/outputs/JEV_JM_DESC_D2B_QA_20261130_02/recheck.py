"""Independently verify JM-D2B remediation from the repository root, offline."""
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
ORIGINAL = OUT / "JEV_JM_DESC_D2B_20261130_01"
FIX = OUT / "JEV_JM_DESC_D2B_FIX_20261130_01"
PARENT = OUT / "JEV_JM_DESC_D2B_QA_20261130_01"
REVIEWED = "1147d58aec993c2e13605832e8ff6c34be6be437"
OLD_DEV = "f8726f1a8659ce606fe20eb4e384a73796415386"
NAV = "docs/03_阶段产出分析/Jev/README.md"


def load(path):
    return json.loads(path.read_bytes())


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def blob(commit, path):
    return subprocess.check_output(["git", "show", f"{commit}:{path}"])


def check_rows(rows, commit=None, nav_commit=None):
    assert len(rows) == len({entry["path"] for entry in rows})
    for entry in rows:
        path = entry["path"]
        if commit:
            raw = blob(commit, path)
        elif path == NAV and nav_commit:
            raw = blob(nav_commit, path)
        else:
            raw = Path(path).read_bytes()
        assert len(raw) == entry["bytes"] and sha(raw) == entry["sha256"], path
    return len(rows)


def api_outcome(read_input, source):
    try:
        result, envelope = validator.validate_archive(ROOT, read_input(), input_path=source)
    except (RecursionError, ValueError) as exc:
        return {"exception": type(exc).__name__, "message": str(exc)}
    validate_schema(result["version"], result)
    assert validator.digest({k: v for k, v in result.items() if k != "record_digest"}) == result["record_digest"]
    return {"version": result["version"], "status": result["status"], "failure": result["failure"],
            "input_digest_status": result["input_digest_status"], "input_digest": result["input_digest"],
            "has_envelope": envelope is not None}


def cli_outcome(raw):
    with tempfile.TemporaryDirectory() as temp:
        path = Path(temp) / "input.json"
        path.write_bytes(raw)
        process = subprocess.run([sys.executable, "-B", "-m", validator.__name__, "--input", str(path)],
                                 capture_output=True, text=True, check=False)
        details = {"returncode": process.returncode, "stdout_empty": not process.stdout,
                   "traceback": "Traceback" in process.stderr}
        if process.stdout:
            payload = json.loads(process.stdout)
            result = payload["validation_result"]
            validate_schema(result["version"], result)
            details.update(failure=result["failure"], input_path_matches=result["failure"]["path"] == str(path),
                           input_digest_status=result["input_digest_status"],
                           has_envelope=payload["evidence_envelope"] is not None)
        if process.stderr:
            details["stderr_last_line"] = process.stderr.strip().splitlines()[-1]
        return details


def deep_api():
    value = 0
    for _ in range(1500):
        value = [value]
    return {"unexpected": value}


def main():
    manifest_counts = {
        "remediation": check_rows(load(FIX / "delivery_manifest.json")["files"], nav_commit=REVIEWED),
        "previous_QA": check_rows(load(PARENT / "delivery_manifest.json")["files"]),
        "original_development_git_blobs": check_rows(load(ORIGINAL / "delivery_manifest.json")["files"], commit=OLD_DEV),
    }
    identities = {
        "original_source_git_blobs": check_rows(load(ORIGINAL / "source_identity.json")["current_validator_identity"]["source_files"], commit=OLD_DEV),
        "remediation_source": check_rows(load(FIX / "source_identity.json")["current_validator_identity"]["source_files"]),
    }
    protected = load(FIX / "original_integrity.json")["files"]
    before = {row["path"]: Path(row["path"]).read_bytes() for row in protected}
    for row in protected:
        raw = before[row["path"]]
        assert len(raw) == row["bytes"] and sha(raw) == row["before_sha256"] == row["after_sha256"]
    spec = importlib.util.spec_from_file_location("original_independent_qa", PARENT / "recheck.py")
    parent_qa = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(parent_qa)
    request = validator.prepare_input(ROOT)
    docs, raws = validator.load_originals(ROOT, request, validator.Checks())
    assert len(raws) == 50 and all(before[p] == raw for p, raw in raws.items())
    facts = parent_qa.saved_facts(docs)

    result, envelope = validator.validate_archive(ROOT, request)
    assert result["status"] == "VALID" and result["input_digest_status"] == "CANONICAL"
    assert result["input_digest"] == parent_qa.digest(request)
    assert envelope["classification"] == "NON_EXECUTABLE" and envelope["execution_admission"] == "NOT_READY"
    assert envelope["validation_result_digest"] == parent_qa.digest(result)
    archived_input = load(FIX / "archive_input.json")
    archived_result = load(FIX / "validation_result.json")
    archived_envelope = load(FIX / "start_evidence.json")
    for obj in (archived_input, archived_result, archived_envelope, load(ORIGINAL / "validation_result.json")):
        validate_schema(obj["version"], obj)
    assert archived_result["input_digest"] == parent_qa.digest(archived_input)
    assert archived_envelope["validation_result_digest"] == parent_qa.digest(archived_result)
    for obj in (result, envelope, archived_result, archived_envelope):
        assert obj["record_digest"] == parent_qa.digest(parent_qa.unsigned(obj))
    assert result["current_validator_identity"]["source_digest"] == archived_result["current_validator_identity"]["source_digest"]
    original_envelope = load(ORIGINAL / "start_evidence.json")
    fields = ("target", "fixed_pair", "observed_prefix", "historical_identity", "saved_bindings", "evidence")
    for key in fields:
        assert envelope[key] == archived_envelope[key] == original_envelope[key]

    semantic = {}
    for issue, fn, code in [
        ("D2B-QA-01", parent_qa.duplicated_receive, "FIXED_STAGE_CURSOR"),
        ("D2B-QA-02", parent_qa.future_load_projection, "PUBLIC_LOAD_ALIAS_NOT_OBSERVED"),
        ("monitor_regression", parent_qa.monitor_outer_mismatch, "MONITOR_OUTER_BINDING"),
    ]:
        data = parent_qa.with_resealed_copy(docs, raws, fn, request)
        assert data["semantic"]["status"] == "REJECTED"
        assert data["semantic"]["failure"]["code"] == code
        assert data["public_unchanged_byte_anchor"]["code"] == "ORIGINAL_BYTES" and data["public_envelope"] is None
        semantic[issue] = data

    overflow = b'{"extra":{"a/b~c":[-1e400]}}'
    ordinary = parent_qa.canonical({**request, "unexpected": 1})
    surrogate = b'{"extra":{"label":"\\ud800"}}'
    deep = b'{"unexpected":' + b'[' * 1500 + b'0' + b']' * 1500 + b'}'
    probes = {}
    for name, raw in [("overflow", overflow), ("ordinary_extra", ordinary),
                      ("unpaired_surrogate", surrogate), ("excessive_nesting", deep)]:
        read_input = deep_api if name == "excessive_nesting" else lambda: validator.strict_load(raw)
        probes[name] = {"api": api_outcome(read_input, "qa-input.json"), "cli": cli_outcome(raw)}
    assert probes["overflow"]["api"]["failure"]["pointer"] == "/extra/a~1b~0c/0"
    assert probes["overflow"]["api"]["input_digest"] is None and probes["overflow"]["cli"]["input_path_matches"]
    assert probes["ordinary_extra"]["api"]["input_digest_status"] == "CANONICAL"
    assert probes["ordinary_extra"]["api"]["failure"]["code"] == "SAVED_SCHEMA_jev_jm_archive_prefix_input_v1"
    assert all(Path(path).read_bytes() == raw for path, raw in before.items())
    print(json.dumps({
        "reviewed": REVIEWED,
        "manifest_rows": manifest_counts, "source_identity_rows": identities,
        "original_byte_matches": len(raws), "protected_byte_matches": len(before),
        "fixed_original_summary": {"status": result["status"], "class": envelope["classification"],
                                   "result_version": result["version"], "saved_checks": len(result["checks"]),
                                   "current_validator_identity": request["current_validator_identity"],
                                   "saved_facts": facts},
        "temporary_resealed_copies": semantic,
        "input_refusal_probes": probes,
    }, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()

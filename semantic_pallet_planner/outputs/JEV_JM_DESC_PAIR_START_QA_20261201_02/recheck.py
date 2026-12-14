"""Repeat unchanged independent QA probes on the repaired offline constructor."""
import copy
import importlib.util
import json
from pathlib import Path
import subprocess

from semantic_pallet_planner.jev_select import packaging_archive_prefix as archive
from semantic_pallet_planner.jev_select import packaging_offline_pair as pair
from semantic_pallet_planner.jev_select.contracts import validate_schema

ROOT = Path.cwd()
OUT = Path("semantic_pallet_planner/outputs")
DEV = OUT / "JEV_JM_DESC_PAIR_RECEIPT_FIX_20261201_01"
PRIOR = OUT / "JEV_JM_DESC_PAIR_START_QA_20261201_01"
BASE = OUT / "JEV_JM_DESC_PAIR_START_20261130_01"
D2B = OUT / "JEV_JM_DESC_D2B_QA_20261130_03"
REVIEWED = "14737f78ef6014cd331a645a750885efbfc43cb8"
INITIAL_PAIR = "f6dab280bfff6f752da3ef135b623c817155b9a0"


def load_probe_functions():
    spec = importlib.util.spec_from_file_location("frozen_pair_qa", PRIOR / "recheck.py")
    prior = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(prior)
    return prior


def remove_rebound(public, changes):
    old = copy.deepcopy(public)
    for change in changes:
        keys = change["pointer"].strip("/").split("/")
        current = old
        for part in keys[:-1]:
            current = current[part]
        current[keys[-1]] = change["before"]
    return old


def main():
    qa = load_probe_functions()
    manifest = {}
    for key, path, nav_at in [("remediation", DEV, REVIEWED), ("prior_QA", PRIOR, None),
                              ("D2B_QA", D2B, None)]:
        manifest[key] = len(qa.check_rows(qa.load(path / "delivery_manifest.json")["files"], nav_commit=nav_at))
    baseline_files = qa.load(BASE / "delivery_manifest.json")["files"]
    for row in baseline_files:
        raw = subprocess.check_output(["git", "show", INITIAL_PAIR + ":" + row["path"]])
        assert len(raw) == row["bytes"] and qa.sha(raw) == row["sha256"]
    manifest["original_development_git_blobs"] = len(baseline_files)
    inventory = qa.load(DEV / "source_identity.json")
    source_counts = {}
    for key in ("current_constructor_identity", "current_validator_identity"):
        identity = inventory[key]
        source_counts[key] = len(qa.check_rows(identity["source_files"]))
        assert identity["source_digest"] == qa.digest(identity["source_files"])
    protected = qa.check_rows(qa.load(DEV / "protected_before.json")["files"])
    expected_integrity = qa.load(DEV / "original_integrity.json")["files"]
    assert {k: qa.sha(v) for k, v in protected.items()} == {row["path"]: row["sha256"] for row in expected_integrity}
    archive_input = archive.prepare_input(ROOT)
    result, envelope = archive.validate_archive(ROOT, archive_input)
    assert result["status"] == "VALID"
    docs, raw = archive.load_originals(ROOT, archive_input, archive.Checks())
    assert len(raw) == 50 and all(protected[path] == original for path, original in raw.items())
    assert envelope["saved_bindings"] == qa.load(BASE / "start_evidence.json")["saved_bindings"]

    archived_checks = {}
    for mode in ("api", "cli"):
        base = DEV / mode
        archived_input = qa.load(base / "archive_input.json")
        archived_result = qa.load(base / "validation_result.json")
        archived_envelope = qa.load(base / "start_evidence.json")
        request = qa.load(base / "construction_input.json")
        receipt = qa.load(base / "construction_result.json")
        materials = {role: qa.load(base / f"pair_{role}.json") for role in ("A", "B")}
        for obj in (archived_result, archived_envelope, receipt):
            qa.sealed(obj)
        for obj in (request, archived_input):
            validate_schema(obj["version"], obj)
        assert archived_input == request["archive_input"]
        assert archived_result["input_digest"] == qa.digest(archived_input)
        assert request["validation_result_digest"] == archived_envelope["validation_result_digest"] == qa.digest(archived_result)
        assert request["evidence_envelope_digest"] == qa.digest(archived_envelope)
        assert request["validation_input_path"] == archived_result["checks"][0]["path"] == archived_result["checks"][1]["path"]
        assert request["constructor_identity"] == inventory["current_constructor_identity"]
        assert archived_input["current_validator_identity"] == inventory["current_validator_identity"]
        assert receipt["input_digest"] == qa.digest(request) and receipt["status"] == "VALID"
        qa.inspect_materials(materials, docs, raw, request, receipt)
        archived_checks[mode] = {"candidate_ids": {r: m["first_step"]["selected_candidate_id"] for r, m in materials.items()},
                                 "diagnostic_path": request["validation_input_path"], "receipt_seal": receipt["record_digest"]}

    request = pair.prepare_input(archive_input, result, envelope)
    receipt, materials = pair.construct_pair(ROOT, request)
    assert receipt["status"] == "VALID" and pair.validate_pair(ROOT, request, materials) == receipt
    qa.sealed(receipt)
    qa.inspect_materials(materials, docs, raw, request, receipt)

    # Run the prior independent CLI reproducer unchanged, including both original negative shapes.
    cli = qa.cli_probe(archive_input, result, envelope)
    assert cli["d2b_cli_status"] == "VALID" and len(cli["d2b_differing_check_locations"]) == 2
    for source in ("api_receipt", "cli_receipt"):
        assert cli["pair_cli"][source] == {"exit": 0, "stdout_empty": False, "stderr_tail": None,
                                           "failure": None, "has_materials": True}
    api_refusals = {}
    for label, obj, code, pointer in [("empty_validation_object", {}, "INPUT_REQUIRED", "/version"),
                                      ("array_validation_document", [], "INPUT_OBJECT_REQUIRED", "")]:
        observed = cli["pair_cli"][label]
        assert observed["exit"] == 1 and not observed["stdout_empty"] and observed["stderr_tail"] is None
        assert observed["failure"]["code"] == code and observed["failure"]["pointer"] == pointer
        assert observed["failure"]["path"].endswith("/validation_result.json") and observed["has_materials"] is False
        rejected = pair.prepare_input(archive_input, obj, envelope, input_directory="qa-input")
        qa.sealed(rejected)
        assert rejected["status"] == "REJECTED" and rejected["materials_digests"] is None and "archive_input" not in rejected
        assert rejected["failure"] == {"code": code, "path": "qa-input/validation_result.json", "pointer": pointer}
        api_refusals[label] = rejected["failure"]

    forced_diagnostic = "/path/not/opened/pair-input.json"
    alternate_result, alternate_envelope = archive.validate_archive(ROOT, archive_input, input_path=forced_diagnostic)
    alternate = pair.prepare_input(archive_input, alternate_result, alternate_envelope)
    accepted, second_pair = pair.construct_pair(ROOT, alternate)
    assert accepted["status"] == "VALID" and alternate["validation_input_path"] == forced_diagnostic
    assert qa.digest(alternate_result) != qa.digest(result)
    for role, material in second_pair.items():
        original = materials[role]
        for key in ("role", "task_bindings", "inherited_prefix"):
            assert material[key] == original[key]
        assert material["retained"]["state"] == original["retained"]["state"]
        assert material["first_step"]["candidate"] == original["first_step"]["candidate"]
        assert remove_rebound(material["retained"], material["preservation_audit"]["changes"]) == remove_rebound(
            original["retained"], original["preservation_audit"]["changes"])
    alternate["validation_input_path"] += ".altered"
    rejected, supplied = pair.construct_pair(ROOT, alternate)
    qa.sealed(rejected)
    assert supplied is None and rejected["failure"]["code"] == "VALIDATION_RECEIPT_IDENTITY"
    assert all(Path(path).read_bytes() == raw for path, raw in protected.items())

    print(json.dumps({"reviewed_head": REVIEWED, "manifest_rows": manifest, "source_files": source_counts,
                      "local_environment": request["constructor_identity"]["environment"],
                      "protected_bytes_unchanged": len(protected), "originals_bytes_unchanged": len(raw),
                      "archive_saved_checks": len(result["checks"]), "archived_positives": archived_checks,
                      "local_api_construct_and_revalidate": receipt["status"], "prior_cli_reproducer": cli,
                      "original_api_shape_refusals": api_refusals,
                      "diagnostic_path_positive_and_mismatch": {"positive": accepted["status"], "refusal": rejected["failure"]}},
                     ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

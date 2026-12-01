"""Independent read-only checks. Run at the repository root with the planner on PYTHONPATH."""
import copy
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile

from semantic_pallet_planner.jev_select import packaging_archive_prefix as archive
from semantic_pallet_planner.jev_select import packaging_offline_pair as pair
from semantic_pallet_planner.jev_select.contracts import validate_schema

ROOT = Path.cwd()
OUT = Path("semantic_pallet_planner/outputs")
DEV = OUT / "JEV_JM_DESC_PAIR_START_20261130_01"
PARENT = OUT / "JEV_JM_DESC_D2B_QA_20261130_03"
REVIEWED = "f6dab280bfff6f752da3ef135b623c817155b9a0"
NAV = "docs/03_阶段产出分析/Jev/README.md"
ALLOWED = {"/observation/request_id", "/context/local_binding/request_id",
           "/context/local_binding/job_id", "/context/local_binding/decision_id"}
CANDIDATES = {"A": ("E2_00986aa3a14df465", "C37", [-300, 87.5]),
              "B": ("E2_2aeba209df8e7121", "C46", [80, -12.5])}


def load(path):
    return json.loads(path.read_bytes())


def digest(value):
    return sha(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode())


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def check_rows(rows, nav_commit=None):
    contents = {}
    for row in rows:
        path = row["path"]
        assert path not in contents
        if nav_commit and path == NAV:
            raw = subprocess.check_output(["git", "show", f"{nav_commit}:{path}"])
        else:
            raw = Path(path).read_bytes()
        assert len(raw) == row["bytes"] and sha(raw) == row["sha256"], path
        contents[path] = raw
    return contents


def sealed(value):
    validate_schema(value["version"], value)
    assert value["record_digest"] == digest({k: v for k, v in value.items() if k != "record_digest"})


def differences(a, b, path=""):
    if type(a) is dict and type(b) is dict:
        assert a.keys() == b.keys(), path
        return set().union(*(differences(a[k], b[k], path + "/" + k) for k in a))
    if type(a) is list and type(b) is list:
        assert len(a) == len(b), path
        return set().union(*(differences(x, y, path + "/" + str(i)) for i, (x, y) in enumerate(zip(a, b))))
    return {path} if digest(a) != digest(b) else set()


def inspect_materials(materials, documents, raw, request, receipt):
    cp = documents[archive.STAGE(10)]["checkpoint"]
    event = cp["pending_event"]
    public = {k: event[k] for k in ("observation", "bundle", "context")}
    for key in ("job_id", "request_id", "decision_id"):
        assert materials["A"]["new_identity"][key] != materials["B"]["new_identity"][key]
    for role, m in materials.items():
        sealed(m)
        assert receipt["materials_digests"][role] == digest(m)
        assert m["lineage"]["construction_input_digest"] == digest(request)
        assert m["lineage"]["validation_result_digest"] == request["validation_result_digest"]
        assert m["lineage"]["evidence_envelope_digest"] == request["evidence_envelope_digest"]
        assert m["lineage"]["constructor_identity"] == request["constructor_identity"]
        assert m["classification"] == "NON_EXECUTABLE" and m["role"] == role
        retained = m["retained"]
        assert digest(retained["state"]) == digest(cp["state"]) and retained["arrival_cursor"] == 4
        assert differences({k: retained[k] for k in public}, public) == ALLOWED
        assert len(retained["bundle"]["selectable_candidates"]) == len(retained["context"]["display_mapping"]) == 48
        candidate_id, alias, coords = CANDIDATES[role]
        choice = m["first_step"]
        pose = choice["candidate"]["pose"]
        assert choice["selected_candidate_id"] == candidate_id and choice["selected_display_id"] == alias
        assert [pose["x_mm"], pose["y_mm"]] == coords and pose["z_base_mm"] == pose["yaw_deg"] == 0
        assert choice["candidate"]["oriented_size_mm"] == [600, 395, 320]
        assert choice["candidate"]["pick_item_id"] == "item_02"
        assert choice["monitor"] is choice["action"] is None and choice["committed"] is False
        assert choice["model_call_count"] == 0 and choice["network_attempted"] is False
        for section in ("task_bindings", "inherited_prefix"):
            for ref in m[section].values():
                if not isinstance(ref, dict) or "pointer" not in ref:
                    continue
                assert sha(raw[ref["path"]]) == ref["sha256"] and len(raw[ref["path"]]) == ref["bytes"]
                value = documents[ref["path"]]
                for key in ref["pointer"].strip("/").split("/") if ref["pointer"] else ():
                    value = value[key]
                assert digest(value) == ref["value_digest"]


def run_cli(module, *options):
    return subprocess.run([sys.executable, "-B", "-m", module.__name__, *map(str, options)],
                          capture_output=True, text=True, check=False)


def outcome(process):
    payload = json.loads(process.stdout) if process.stdout else None
    body = payload.get("construction_result") if payload else None
    if body:
        sealed(body)
    return {"exit": process.returncode, "stdout_empty": not process.stdout,
            "stderr_tail": process.stderr.splitlines()[-1] if process.stderr else None,
            "failure": body["failure"] if body else None,
            "has_materials": bool(payload and payload.get("materials") is not None)}


def cli_probe(archive_input, api_archive_receipt, api_envelope):
    with tempfile.TemporaryDirectory() as folder:
        tmp = Path(folder)
        archive_path = tmp / "archive_input.json"
        archive_path.write_text(json.dumps(archive_input))
        archive_run = run_cli(archive, "--input", archive_path)
        assert archive_run.returncode == 0 and not archive_run.stderr
        output = json.loads(archive_run.stdout)
        cli_result, cli_envelope = output["validation_result"], output["evidence_envelope"]
        for obj in (cli_result, cli_envelope):
            sealed(obj)
        differing_rows = [{"index": i, "api_path": a["path"], "cli_path": b["path"], "check": a["check"]}
                          for i, (a, b) in enumerate(zip(api_archive_receipt["checks"], cli_result["checks"])) if a != b]
        assert cli_result["status"] == "VALID" and cli_envelope["saved_bindings"] == api_envelope["saved_bindings"]
        results = {}
        for name, result, evidence in [("api_receipt", api_archive_receipt, api_envelope),
                                        ("cli_receipt", cli_result, cli_envelope)]:
            (tmp / "validation_result.json").write_text(json.dumps(result))
            (tmp / "start_evidence.json").write_text(json.dumps(evidence))
            prepared = run_cli(pair, "--prepare", tmp)
            assert prepared.returncode == 0 and not prepared.stderr
            construction_path = tmp / "construction_input.json"
            construction_path.write_text(prepared.stdout)
            results[name] = outcome(run_cli(pair, "--input", construction_path))
        (tmp / "validation_result.json").write_bytes(b"{}")
        results["empty_validation_object"] = outcome(run_cli(pair, "--prepare", tmp))
        (tmp / "validation_result.json").write_bytes(b"[]")
        results["array_validation_document"] = outcome(run_cli(pair, "--prepare", tmp))
        return {"d2b_cli_exit": archive_run.returncode, "d2b_cli_status": cli_result["status"],
                "d2b_differing_check_locations": differing_rows, "pair_cli": results}


def main():
    paths = check_rows(load(DEV / "delivery_manifest.json")["files"], nav_commit=REVIEWED)
    prior = check_rows(load(PARENT / "delivery_manifest.json")["files"])
    protected = check_rows(load(DEV / "protected_before.json")["files"])
    inventory = load(DEV / "source_identity.json")
    n_sources = len(check_rows(inventory["current_constructor_identity"]["source_files"]))
    n_validator = len(check_rows(inventory["current_validator_identity"]["source_files"]))
    previous = {row["path"]: row["sha256"] for row in load(DEV / "original_integrity.json")["files"]}
    assert {path: sha(raw) for path, raw in protected.items()} == previous

    saved_input = load(DEV / "construction_input.json")
    saved_receipt = load(DEV / "construction_result.json")
    saved_materials = {role: load(DEV / f"pair_{role}.json") for role in CANDIDATES}
    saved_result = load(DEV / "validation_result.json")
    saved_envelope = load(DEV / "start_evidence.json")
    for obj in (saved_receipt, saved_result, saved_envelope):
        sealed(obj)
    assert saved_result["input_digest"] == digest(saved_input["archive_input"])
    assert saved_envelope["validation_result_digest"] == digest(saved_result) == saved_input["validation_result_digest"]
    assert saved_input["evidence_envelope_digest"] == digest(saved_envelope)
    assert saved_receipt["input_digest"] == digest(saved_input)
    assert inventory["current_constructor_identity"] == saved_input["constructor_identity"]
    for role in ("current_constructor_identity", "current_validator_identity"):
        identity = inventory[role]
        assert digest(identity["source_files"]) == identity["source_digest"]

    archive_input = archive.prepare_input(ROOT)
    result, envelope = archive.validate_archive(ROOT, archive_input)
    assert result["status"] == "VALID"
    request = pair.prepare_input(archive_input, result, envelope)
    receipt, materials = pair.construct_pair(ROOT, request)
    assert receipt["status"] == "VALID" and pair.validate_pair(ROOT, request, materials) == receipt
    docs, raw = archive.load_originals(ROOT, archive_input, archive.Checks())
    assert len(raw) == 50 and all(protected[path] == original for path, original in raw.items())
    inspect_materials(saved_materials, docs, raw, saved_input, saved_receipt)
    inspect_materials(materials, docs, raw, request, receipt)
    edited = copy.deepcopy(materials)
    edited["B"]["retained"]["state"]["placed_items"][0]["supported_load_kg"] = 2
    archive.seal(edited["B"])
    refused = pair.validate_pair(ROOT, request, edited)
    sealed(refused)
    assert refused["failure"]["code"] == "PUBLIC_CONTENT_DRIFT" and refused["materials_digests"] is None
    probe = cli_probe(archive_input, result, envelope)
    assert all(Path(path).read_bytes() == original for path, original in protected.items())
    print(json.dumps({
        "reviewed": REVIEWED, "manifest_rows": {"delivery": len(paths), "parent_QA": len(prior)},
        "identities": {"constructor_sources": n_sources, "verifier_sources": n_validator,
                       "local_environment": request["constructor_identity"]["environment"]},
        "protected_bytes_unchanged": len(protected), "originals_bytes_unchanged": len(raw),
        "archive_checks": len(result["checks"]), "api_pair_status": receipt["status"], "api_pair_seal": receipt["record_digest"],
        "independent_leaf_differences_each_role": sorted(ALLOWED), "resealed_state_refusal": refused["failure"],
        "cli_probes": probe,
    }, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()

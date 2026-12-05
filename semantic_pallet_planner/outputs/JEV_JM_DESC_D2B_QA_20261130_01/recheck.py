"""Run from NBU_Papper with PYTHONPATH=semantic_pallet_planner/src; output to stdout."""
import copy
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile

from semantic_pallet_planner.jev_select import packaging_archive_prefix as validator
from semantic_pallet_planner.jev_select.contracts import validate_schema

ROOT = Path.cwd()
OUT = Path("semantic_pallet_planner/outputs")
DEV = OUT / "JEV_JM_DESC_D2B_20261130_01"
REVIEWED = "f8726f1a8659ce606fe20eb4e384a73796415386"
NAV = "docs/03_阶段产出分析/Jev/README.md"
SCOPE = Path("semantic_pallet_planner/src/semantic_pallet_planner/jev_select/configs/jm_archive_prefix_scope_v1.json")
ARCHIVE = OUT / "JEV_JM1_B2_FREEZE_CLOSURE_20261112_01"
RUN = ARCHIVE / "materials/future_runs/baseline_1"
ACTIVATION = str(RUN / "activation.json")
C1 = OUT / "JEV_JM1_C1_REAL_BASELINES_20261112_01"
PUBLIC = C1 / "public/baseline_1/D0001"
D1 = OUT / "JEV_JM_DESC_D1_DESIGN_20261116_01"
D2A = OUT / "JEV_JM_DESC_D2A_20261116_01"
D2A_QA = OUT / "JEV_JM_DESC_D2A_QA_20261116_01"
DECISION = "JM1_C1_NEW_00100027_controlled_base_3632016712acb138_D0001"
CONTEXT = str(RUN / "ledger/contexts" / (DECISION + ".json"))
GP6 = "report/visualization/gp6-instruction-comparison/index.html"


def read(path):
    return json.loads(Path(path).read_bytes())


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False).encode()


def digest(value):
    return sha(canonical(value))


def unsigned(value):
    return {key: content for key, content in value.items() if key != "record_digest"}


def seal(value):
    value["record_digest"] = digest(unsigned(value))


def row(path, raw):
    return {"path": str(path), "bytes": len(raw), "sha256": sha(raw)}


def stage(number):
    return str(RUN / "stages" / f"{number:06}.json")


def manifest(directory, nav_commit=None):
    rows = read(directory / "delivery_manifest.json")["files"]
    assert len(rows) == len({entry["path"] for entry in rows})
    for entry in rows:
        path = entry["path"]
        if nav_commit and Path(path).name == "README.md":
            raw = subprocess.check_output(["git", "show", f"{nav_commit}:{path}"])
        else:
            raw = Path(path).read_bytes()
        assert row(path, raw) == entry, path
    return len(rows)


def saved_facts(docs):
    activation = docs[ACTIVATION]
    execution = activation["execution"]
    assert digest(docs[str(ARCHIVE / "source_manifest.json")]) == execution["identity"]["source"]
    assert docs[str(ARCHIVE / "source_identity.json")]["runtime_identity"] == execution["identity"]
    for obj in (activation, execution, activation["initial_checkpoint"]):
        assert obj["record_digest"] == digest(unsigned(obj))
    previous = activation
    timeline = []
    for number in range(1, 11):
        saved = docs[stage(number)]
        cp = saved["checkpoint"]
        assert saved["record_digest"] == digest(unsigned(saved))
        assert cp["record_digest"] == digest(unsigned(cp))
        assert saved["previous_digest"] == digest(previous)
        assert saved["execution_digest"] == digest(execution)
        assert cp["task_digest"] == digest(execution["task"])
        assert cp["config_digest"] == digest(execution["config"])
        timeline.append([saved["sequence"], cp["phase"], cp["cursor"], cp["decision"], len(cp["events"])])
        previous = saved
    before = docs[stage(6)]["checkpoint"]["pending_event"]
    commit = docs[stage(7)]["checkpoint"]["pending_event"]
    ready = docs[stage(8)]["checkpoint"]
    received = docs[stage(9)]["checkpoint"]
    target = docs[stage(10)]["checkpoint"]
    state = target["state"]
    event = target["pending_event"]
    monitor = before["monitor"]
    assert monitor["status"] == monitor["result"]["status"] == "STABLE"
    assert monitor["attempted"] is True and monitor["committed"] is False
    assert monitor["result_digest"] == digest(monitor["result"])
    assert monitor["credential_digest"] == digest({k: v for k, v in monitor.items() if k != "credential_digest"})
    assert commit["monitor"] == monitor and commit["event"] == "PLACE"
    assert commit["action"] == commit["proposed_action"] == before["proposed_action"]
    assert commit["before"] == before["before"] and commit["after"] == ready["state"]
    assert received["state"] == state == event["before"] == event["after"]
    assert event["decision_id"] == DECISION and target["phase"] == "DECISION_READY"
    assert event["selection"] is None and event["monitor"] is None and target["cursor"] == 4
    assert state["arrived_ids"] == execution["task"]["arrival_order"][:4]
    slots = [(x["item"]["item_id"], x["slot"], x["arrival_index"]) for x in state["pending_items"]]
    assert slots == [("item_01", 0, 0), ("item_02", 1, 1), ("item_04", 2, 3)]
    assert ready["state"]["placed_items"] == state["placed_items"]
    placed, = state["placed_items"]
    assert (placed["item_id"], placed["supported_load_kg"], placed["support_fractions"],
            placed["top_load_limit_kg_synthetic"]) == ("item_03", 0, [], 54)
    context = docs[CONTEXT]
    pool = docs[str(PUBLIC / "pool.json")]
    assert context == event["context"] and pool == event["bundle"]["selectable_candidates"]
    candidates = {value["candidate_id"]: value for value in pool}
    assert len(pool) == len(candidates) == len(context["display_mapping"]) == 48
    assert {v["candidate_id"] for v in context["display_mapping"].values()} == set(candidates)
    for v in context["display_mapping"].values():
        assert v["candidate_digest"] == digest(candidates[v["candidate_id"]])
    declared_pair = docs[str(D1 / "selected_pair.json")]
    assert declared_pair["pair"]["point_id"] == "P01_ffcfcc6e4af4"
    pair = {}
    for role, label, cid, x, y in [
        ("A", "C37", "E2_00986aa3a14df465", -300, 87.5),
        ("B", "C46", "E2_2aeba209df8e7121", 80, -12.5),
    ]:
        action = candidates[cid]
        assert context["display_mapping"][label]["candidate_id"] == cid
        assert declared_pair["selected_candidates"][role]["candidate_id"] == cid
        assert action["pick_item_id"] == "item_02" and action["oriented_size_mm"] == [600, 395, 320]
        assert action["pose"] == {"x_mm": x, "y_mm": y, "z_base_mm": 0, "yaw_deg": 0}
        pair[role] = {"historical_label": label, "candidate_id": cid, "pose": action["pose"]}
    return {"decision_id": DECISION, "timeline": timeline, "slots": slots, "placed": placed["item_id"],
            "inherited_monitor_digest": monitor["result_digest"], "pool_and_mapping_size": len(pool), "pair": pair}


def duplicated_receive(docs):
    docs[stage(1)]["checkpoint"] = copy.deepcopy(docs[stage(2)]["checkpoint"])


def future_load_projection(docs):
    ctx = docs[stage(10)]["checkpoint"]["pending_event"]["context"]
    load = {"object_id": "item_05", "before_top_load_kg": 0, "increment_top_load_kg": 1,
            "after_top_load_kg": 1, "max_top_load_kg": 54, "remaining_top_load_kg": 53}
    ctx["criteria"]["C37"]["load_changes"] = [load]
    question = ctx["request_body"]["questions"]["next_action"]
    question["criteria"]["C37"]["load_changes"] = [copy.deepcopy(load)]
    ctx["local_binding"]["criteria_digest"] = digest(ctx["criteria"])
    ctx["local_binding"]["request_body_digest"] = digest(ctx["request_body"])
    docs[CONTEXT] = copy.deepcopy(ctx)


def monitor_outer_mismatch(docs):
    monitor = docs[stage(6)]["checkpoint"]["pending_event"]["monitor"]
    monitor["binding"]["candidate_digest"] = "0" * 64
    monitor["credential_digest"] = digest({k: v for k, v in monitor.items() if k != "credential_digest"})


def with_resealed_copy(original_docs, original_raw, change, request):
    docs = copy.deepcopy(original_docs)
    change(docs)
    previous = docs[ACTIVATION]
    for n in range(1, 11):
        saved = docs[stage(n)]
        saved["previous_digest"] = digest(previous)
        seal(saved["checkpoint"])
        seal(saved)
        previous = saved
    payload = {p: original_raw[p] if docs[p] == original_docs[p] else canonical(docs[p]) for p in docs}
    done = set()

    def refresh(p):
        if p in done or not p.endswith("/delivery_manifest.json"):
            return
        for entry in docs[p]["files"]:
            child = entry["path"]
            if child in payload and child != p:
                refresh(child)
                entry["sha256"] = sha(payload[child])
                if "bytes" in entry:
                    entry["bytes"] = len(payload[child])
        if docs[p] != original_docs[p]:
            payload[p] = canonical(docs[p])
        done.add(p)

    for p in sorted(payload):
        refresh(p)
    changed = sorted(p for p in payload if payload[p] != original_raw[p])
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        for p, raw in payload.items():
            path = root / p
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(raw)
        temporary = {p: (root / p).read_bytes() for p in payload}
        assert temporary == payload
        checks = validator.Checks()
        try:
            validator._validate_saved({p: json.loads(v) for p, v in temporary.items()}, temporary, checks)
        except validator.ArchiveRejected as exc:
            semantic = {"status": "REJECTED", "failure": exc.failure}
        else:
            semantic = {"status": "ACCEPTED", "failure": None}
        public, envelope = validator.validate_archive(root, request)
        assert public["status"] == "REJECTED" and envelope is None
    return {"semantic": semantic, "semantic_checks_reached": len(checks.rows),
            "public_unchanged_byte_anchor": public["failure"], "public_envelope": None,
            "revised_copy_bytes": [row(p, payload[p]) for p in changed]}


def main():
    refs = read(SCOPE)["files"]
    assert len(refs) == len({x["path"] for x in refs}) == 50
    before = {entry["path"]: Path(entry["path"]).read_bytes() for entry in refs}
    assert refs == [row(p, raw) for p, raw in before.items()]
    gp6_before = Path(GP6).read_bytes()
    docs = {p: json.loads(raw) for p, raw in before.items()}
    manifest_counts = {
        "D2B": manifest(DEV, REVIEWED), "D2A": manifest(D2A, "d06ccbdc5"), "D2A_QA": manifest(D2A_QA),
    }
    frozen_refs = {entry["path"]: entry for entry in refs}
    d2a_overlap = {}
    for name in ("input_manifest.json", "input_manifest_sequence2.json"):
        data = docs[str(D2A / name)]
        common = [entry for entry in data["files"] if entry["path"] in frozen_refs]
        assert all(entry == frozen_refs[entry["path"]] for entry in common)
        d2a_overlap[name] = len(common)
    field_rows = docs[str(D2A / "field_binding_matrix.json")]["fields"]
    for entry in field_rows:
        assert entry["sha256"] == frozen_refs[entry["path"]]["sha256"]
    dev_input = read(DEV / "archive_input.json")
    dev_result = read(DEV / "validation_result.json")
    dev_envelope = read(DEV / "start_evidence.json")
    dev_identity = read(DEV / "source_identity.json")["current_validator_identity"]
    assert dev_input["evidence"] == dev_envelope["evidence"] == refs
    assert dev_result["record_digest"] == digest(unsigned(dev_result))
    assert dev_envelope["record_digest"] == digest(unsigned(dev_envelope))
    assert dev_result["input_digest"] == digest(dev_input)
    assert dev_envelope["validation_result_digest"] == digest(dev_result)
    assert dev_identity == dev_input["current_validator_identity"] == dev_envelope["current_validator_identity"]
    assert dev_identity["source_digest"] == digest(dev_identity["source_files"])
    for entry in dev_identity["source_files"]:
        assert row(entry["path"], Path(entry["path"]).read_bytes()) == entry
    for obj in (dev_input, dev_result, dev_envelope):
        validate_schema(obj["version"], obj)

    request = validator.prepare_input(ROOT)
    result, envelope = validator.validate_archive(ROOT, request)
    assert result["status"] == "VALID" and result["failure"] is None and envelope["classification"] == "NON_EXECUTABLE"
    assert envelope["record_digest"] == digest(unsigned(envelope))
    assert envelope["validation_result_digest"] == digest(result)
    for field in ("evidence", "target", "fixed_pair", "observed_prefix", "saved_bindings", "historical_identity"):
        assert envelope[field] == dev_envelope[field], field
    legacy_result, legacy_envelope = validator.validate_archive(ROOT, dev_input)
    assert legacy_result["failure"]["code"] == "CURRENT_VALIDATOR_IDENTITY" and legacy_envelope is None

    probes = {name: with_resealed_copy(docs, before, change, request) for name, change in [
        ("stage_1_duplicate_stage_2_receive", duplicated_receive),
        ("future_item_id_in_public_candidate_load_change", future_load_projection),
        ("wrong_monitor_candidate_digest_with_updated_outer_seals", monitor_outer_mismatch),
    ]}
    # Number text uses an ordinary JSON exponent, parsed as infinity by Python float.
    overflow_raw = canonical(request)[:-1] + b',"unexpected":1e400}'
    overflow = validator.strict_load(overflow_raw)
    try:
        overflow_result, overflow_envelope = validator.validate_archive(ROOT, overflow)
    except Exception as exc:
        overflow_probe = {"status": "RAISED", "type": type(exc).__name__, "code": getattr(exc, "code", None)}
    else:
        overflow_probe = {"status": overflow_result["status"], "failure": overflow_result["failure"],
                          "envelope": overflow_envelope}
    with tempfile.TemporaryDirectory() as temp:
        path = Path(temp) / "overflow.json"
        path.write_bytes(overflow_raw)
        cli = subprocess.run([sys.executable, "-B", "-m", validator.__name__, "--input", str(path)],
                             capture_output=True, text=True, check=False)
        overflow_probe["cli"] = {"returncode": cli.returncode, "stdout_empty": not cli.stdout,
                                 "stderr_contains_traceback": "Traceback" in cli.stderr,
                                 "stderr_last_line": cli.stderr.strip().splitlines()[-1] if cli.stderr else None}
    stats = saved_facts(docs)
    integrity = []
    for p, raw in before.items():
        after = Path(p).read_bytes()
        assert after == raw
        integrity.append({"before": row(p, raw), "after": row(p, after)})
    assert Path(GP6).read_bytes() == gp6_before
    output = {"reviewed_commit": REVIEWED, "manifest_counts": manifest_counts,
              "d2a_whitelist_overlap": d2a_overlap, "d2a_field_matrix_sha_matches": len(field_rows),
              "validated_dev_source_files": len(dev_identity["source_files"]), "saved_facts": stats,
              "local_validator_identity": request["current_validator_identity"],
              "local_valid_original": {"checks": len(result["checks"]), "result_seal": result["record_digest"],
                                       "envelope_seal": envelope["record_digest"], "class": envelope["classification"]},
              "archived_identity_using_local_validator": legacy_result["failure"],
              "independent_resealed_copy_probes": probes, "overflow_input_probe": overflow_probe,
              "original_integrity": integrity, "gp6_unchanged": row(GP6, gp6_before)}
    print(json.dumps(output, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

"""Probe existing import gates and pure A/B bindings. Writes JSON to stdout only."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import subprocess

from semantic_pallet_planner.jev_select import packaging_archive_prefix as archive
from semantic_pallet_planner.jev_select import packaging_jev_v13 as v13
from semantic_pallet_planner.jev_select import packaging_offline_pair as offline_pair
from semantic_pallet_planner.jev_select.candidates import validate_bundle
from semantic_pallet_planner.jev_select.context import validate_context
from semantic_pallet_planner.jev_select.contracts import CandidateBundle, DecisionContext, JevSelectError, digest
from semantic_pallet_planner.o4.extensions.e2.planning import action_for
from semantic_pallet_planner.o4.extensions.e2.protocol import observation

OUT = Path("semantic_pallet_planner/outputs")
C1 = Path(archive.C)
B2 = Path(archive.B)
SUPPLEMENT = OUT / "JEV_JM_C1_SAVED_FIT_SUPPLEMENT_20261205_01"
QA = OUT / "JEV_JM_C1_SAVED_FIT_SUPPLEMENT_QA_20261205_01"
SEEN = {}


def sha(data):
    return hashlib.sha256(data).hexdigest()


def read(path, expected=None):
    p = Path(path)
    raw = p.read_bytes()
    ref = {"path": p.as_posix(), "sha256": sha(raw), "bytes": len(raw)}
    assert expected is None or ref["sha256"] == expected, p
    assert SEEN.setdefault(p, ref) == ref
    return json.loads(raw)


def extract(doc, pointer):
    for token in pointer.split("/")[1:]:
        doc = doc[int(token)] if isinstance(doc, list) else doc[token]
    return doc


def referenced(ref):
    return extract(read(ref["path"], ref["sha256"]), ref.get("pointer", ""))


def archive_manifest(package):
    return {ref["path"]: ref["sha256"] for ref in read(package / "delivery_manifest.json")["files"]}


def load_first():
    qa = read(QA / "receipt.json")
    assert qa["disposition"] == "PASS_OFFLINE_ARCHIVE_REVIEW"
    delivered = read(SUPPLEMENT / "manifest.json", qa["delivery_manifest_sha256"])
    manifest = {ref["path"]: ref["sha256"] for ref in delivered["files"]}
    pair_path = SUPPLEMENT / "strict_pairs.json"
    first = read(pair_path, manifest[str(pair_path)])["first_evidence_complete"]
    qa_pair = qa["first_pair"]
    assert all(first[k] == qa_pair[k] for k in (
        "baseline", "decision", "decision_id", "A", "B", "fit_relation", "A_fit_ids", "B_fit_ids"
    ))
    assert first["pair_record"]["line"] == qa_pair["pair_line"]
    state_path = SUPPLEMENT / "state_inventory.json"
    record = extract(read(state_path, manifest[str(state_path)]), first["state_pointer"])
    assert record["target"] == first["target"] and record["prefix_evidence"] == "EVIDENCE_COMPLETE_PENDING_QA"
    assert qa["first_prefix"]["sha256"] == first["target"]["sha256"]
    return first, record


def load_prefix(first, inventory):
    saved = archive_manifest(B2) | archive_manifest(C1)
    root = Path(inventory["activation"]["path"]).parent
    a = referenced(inventory["activation"])
    assert inventory["activation"]["sha256"] == saved[str(root / "activation.json")]
    ex = a["execution"]
    assert archive.seal(deepcopy(a)) == a and archive.seal(deepcopy(ex)) == ex
    assign = referenced(inventory["assignment"])
    raw_task = referenced(assign["task_ref"])
    task = ex["task"]
    assert assign["job_id"] == ex["job_id"] and assign["runtime_task_digest"] == digest(task)
    assert task["frozen_task_digest"] == digest(raw_task) and task["arrival_order"] == raw_task["arrival_order"]
    prev = a
    stages = {}
    for n in range(1, first["stage_sequence"] + 1):
        path = root / f"stages/{n:06}.json"
        row = read(path, saved[str(path)])
        cp = row["checkpoint"]
        assert row["sequence"] == n and row["previous_digest"] == digest(prev)
        assert row["execution_digest"] == digest(ex) and cp["task_digest"] == digest(task)
        assert cp["config_digest"] == digest(ex["config"])
        assert archive.seal(deepcopy(row)) == row and archive.seal(deepcopy(cp)) == cp
        prev = stages[n] = row
    assert SEEN[Path(first["target"]["path"])]["sha256"] == first["target"]["sha256"]
    cp = stages[first["stage_sequence"]]["checkpoint"]
    state, event = cp["state"], cp["pending_event"]
    assert cp["phase"] == "DECISION_READY" and cp["decision"] == first["decision"]
    assert cp["cursor"] == state["arrival_count"] and event["decision_id"] == first["decision_id"]
    assert state == event["before"] == event["after"]
    assert state["arrived_ids"] == task["arrival_order"][:cp["cursor"]]
    assert all(event[k] is None for k in ("selection", "monitor", "action", "proposed_action"))
    inheritance = []
    for line in inventory["inherited_commits"]:
        mon = referenced(line["monitor"])
        commit = referenced(line["commit"])
        ready = referenced(line["ready"])
        assert commit["event"] == "PLACE" and ready == commit["after"]
        assert commit["monitor"] == mon and mon["status"] == "STABLE"
        assert mon["result_digest"] == digest(mon["result"]) == line["result_digest"]
        assert mon["binding"]["decision_id"] == commit["decision_id"] == line["decision_id"]
        assert mon["binding"]["state_digest"] == digest(commit["before"])
        assert commit["action"] == commit["proposed_action"]
        assert commit["after"]["placed_items"][-1]["item_id"] == line["placed_item_id"]
        assert any(past.get("decision_id") == commit["decision_id"] and past["after"] == ready
                   for past in cp["events"])
        inheritance.append(dict(decision_id=line["decision_id"], placed_item_id=line["placed_item_id"],
                                archived_monitor_result_digest=mon["result_digest"]))
    assert len(inheritance) == state["placed_count"]
    assert [x["placed_item_id"] for x in inheritance] == [x["item_id"] for x in state["placed_items"]]
    bundle = event["bundle"]
    assert referenced(inventory["pool"]) == bundle["selectable_candidates"]
    assert referenced(inventory["binding"]["ledger_context"]) == event["context"]
    return ex, cp, inheritance


def native_gates(first, ex):
    root = Path.cwd()
    valid = archive.prepare_input(root)
    validation, envelope = archive.validate_archive(root, valid, input_path="archive_input.json")
    assert validation["status"] == "VALID" and envelope["classification"] == "NON_EXECUTABLE"
    construction_input = offline_pair.prepare_input(valid, validation, envelope)
    receipt, materials = offline_pair.construct_pair(root, construction_input)
    assert receipt["status"] == "VALID" and set(materials) == {"A", "B"}
    assert all(m["classification"] == "NON_EXECUTABLE" for m in materials.values())

    # Isolate target registration from the fixed evidence requirement.
    new_target = dict(point_id=f'baseline_{first["baseline"]}/D{first["decision"]:04d}',
                      decision_id=first["decision_id"], stage=first["stage_sequence"])
    target_input = valid | {"target": new_target}
    target_receipt, target_envelope = archive.validate_archive(root, target_input, input_path="<c1-target-probe>")
    assert target_receipt["status"] == "REJECTED" and target_envelope is None

    # Separate negative control: change exactly one evidence entry, keeping its shape.
    different_evidence = deepcopy(valid)
    j = next(i for i, r in enumerate(valid["evidence"]) if r["path"] == archive.STAGE(10))
    different_evidence["evidence"][j] = SEEN[Path(first["target"]["path"])]
    evidence_receipt, evidence_envelope = archive.validate_archive(
        root, different_evidence, input_path="<c1-evidence-probe>"
    )
    assert evidence_receipt["failure"]["code"] == "PINNED_WHITELIST" and evidence_envelope is None

    followup_receipt, followup_materials = offline_pair.construct_pair(
        root, construction_input | {"archive_input": target_input}
    )
    assert followup_receipt["status"] == "REJECTED" and followup_materials is None

    # The old start would first apply this exact historical-configuration gate.
    # Avoid calling capture_start, which would read beyond the frozen prefix.
    historical_preflight = {"status": "PASS"}
    try:
        v13.preflight(ex["config"])
    except JevSelectError as exc:
        historical_preflight = {"status": "REJECTED", "code": exc.code}
    return dict(p01_control=dict(archive=validation["status"], offline_pair=receipt["status"],
                                 archive_envelope=envelope["classification"]),
                requested_target=new_target, archive_target_rejection=target_receipt["failure"],
                archive_whitelist_negative=evidence_receipt["failure"],
                constructor_target_rejection=followup_receipt["failure"],
                historical_runtime_config_preflight=historical_preflight,
                c1_archive_envelope_created=False, c1_registered_pair_materials_created=False)


def changed_paths(a, b, path=""):
    if isinstance(a, dict) and isinstance(b, dict) and a.keys() == b.keys():
        return {key for k in a for key in changed_paths(a[k], b[k], f"{path}/{k}")}
    return {path} if a != b else set()


def check_bindings(first, inventory, ex, cp):
    """Check only serialization and identity. No checkpoint or forced selection is built."""
    task, saved = ex["task"], ex["config"]
    state = cp["state"]
    origin = cp["pending_event"]
    obs, bundle, context = (origin[k] for k in ("observation", "bundle", "context"))
    assert obs == observation(state, task["instruction_text"], task["regions"])
    assert len(bundle["selectable_candidates"]) == 48
    map_entries = context["display_mapping"]
    members = {c["candidate_id"]: c for c in bundle["selectable_candidates"]}
    assert len(map_entries) == len(members)
    assert {x["candidate_id"] for x in map_entries.values()} == set(members)
    for entry in map_entries.values():
        ca = members[entry["candidate_id"]]
        assert entry["candidate_digest"] == digest(ca) and entry["pick_item_id"] == ca["pick_item_id"]
    for ref, role in zip(first["original_actions"], ("A", "B"), strict=True):
        assert referenced(ref) == members[first[role]]

    current = v13.load_config(data_identity=saved["runtime_identity"]["data_identity"],
                              task_digest=digest(task))
    v13.preflight(current)
    checked_bundle = validate_bundle(obs, CandidateBundle.from_dict(bundle))
    assert checked_bundle == bundle
    validate_context(DecisionContext.from_dict(context), obs, config=saved)
    protected = dict(task=digest(task), historical_state=digest(state), observation=digest(obs),
                     candidate_bundle=digest(bundle), candidate_mapping=digest(map_entries),
                     area_load_ledger=digest(state["placed_items"]), buffer=digest(state["pending_items"]))
    allowed = {"job_id", "decision_id", "config_digest", "runtime_identity"}
    binding_receipts = {}
    for role in ("A", "B"):
        job = "JM_C1_IMPORT_PROBE_" + digest([first["decision_id"], first[role], role])[:16]
        rebound = deepcopy(context)
        rebound["local_binding"].update(job_id=job, decision_id=job + "_D0000",
                                        config_digest=digest(current), runtime_identity=deepcopy(current["runtime_identity"]))
        paths = changed_paths(context, rebound)
        assert all(p.startswith("/local_binding/") and p.split("/")[2] in allowed for p in paths)
        assert {"/local_binding/job_id", "/local_binding/decision_id"} <= paths
        restored = deepcopy(rebound)
        for k in allowed:
            restored["local_binding"][k] = context["local_binding"][k]
        assert restored == context
        validate_context(DecisionContext.from_dict(rebound), obs, config=current)
        candidate = members[first[role]]
        label, = [lb for lb, row in map_entries.items() if row["candidate_id"] == first[role]]
        proposed = action_for(obs, bundle["physical_candidates"], candidate)
        assert proposed["candidate_id"] == first[role] and proposed["candidate_set_digest"] == bundle["physical_digest"]
        assert proposed["request_id"] == obs["request_id"]
        binding_receipts[role] = dict(probe_job=job, display_label=label, candidate_id=first[role],
                                      pick_item_id=candidate["pick_item_id"], pose=candidate["pose"],
                                      oriented_size_mm=candidate["oriented_size_mm"], candidate_digest=digest(candidate),
                                      changed_paths=sorted(paths), rebound_context_digest=digest(rebound),
                                      action_binding_digest=digest(proposed))
    assert binding_receipts["A"]["probe_job"] != binding_receipts["B"]["probe_job"]
    return dict(scope="NON_EXECUTABLE_BINDING_CHECK_ONLY", checked_current_config="CONSTRUCTED_ONLY",
                original_observation_request_id_retained=True, arrival_cursor=cp["cursor"],
                placed_count=state["placed_count"], pool_count=len(members),
                public_source=inventory["pool"], preserved_digests=protected, role_bindings=binding_receipts,
                current_config_binding_digest=digest(current), historical_config_digest=digest(saved),
                full_runtime_context_reconstruction="NOT_RUN", checkpoint_created=False)


def main():
    first, inventory = load_first()
    ex, cp, inheritance = load_prefix(first, inventory)
    gates = native_gates(first, ex)
    bindings = check_bindings(first, inventory, ex, cp)
    for path, ref in SEEN.items():
        assert sha(path.read_bytes()) == ref["sha256"], path
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    assert subprocess.run(["git", "diff", "--quiet", "HEAD"], check=False).returncode == 0
    print(json.dumps(dict(version="jm_c1_first_pair_import_probe_v1", actual_head=head,
                          verdict="SAVED_PREFIX_BINDINGS_VALID_REGISTERED_IMPORT_BLOCKED",
                          execution_admission="NOT_READY", target=first["target"], native_gates=gates,
                          inherited_commits=inheritance, binding_probe=bindings,
                          inputs=list(SEEN.values()), preservation="UNCHANGED",
                          counters=dict(real_requests=0, orders=0, forks=0, fit_evaluations=0,
                                        candidates_rebuilt=0, prefix_replays=0, stability_solves=0,
                                        live_batches=0, permits_issued=0, checkpoints_created=0), stop=True),
                     ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

"""Audit archived identities through each target DECISION_READY."""
from collections import Counter
from pathlib import Path
import subprocess
from audit import (ACTION, ARCHIVE, B2, C1, EXPECTED, OUT, READS, SRC, child, digest,
                   read, ref, sealed, sha, write)


def need(condition, code):
    if not condition:
        raise ValueError(code)


def parse_reference(reference, exact=False):
    return read(Path(reference["path"]), reference["sha256"], exact=exact)


def public_item(item):
    return dict(item_id=item["item_id"],
                size_mm=[item["dimensions_mm"][k] for k in ("length", "width", "height")],
                mass_kg=item["mass_kg"], max_top_load_kg=item["top_load_limit_kg_synthetic"],
                stackable=item["stackable"])


def public_projection(state):
    return dict(container={k: state["container"][k] for k in
                           ("length_mm", "width_mm", "max_height_mm", "max_payload_kg")},
                buffer=[public_item(slot["item"]) for slot in state["pending_items"]],
                placed_objects=[
                    public_item(box) | dict(pose=box["pose"], oriented_size_mm=box["oriented_size_mm"],
                                            area_current_top_load_kg=box["supported_load_kg"],
                                            area_remaining_top_load_kg=box["top_load_limit_kg_synthetic"] -
                                            box["supported_load_kg"]) for box in state["placed_items"]])


def audit_arrival(cp, task):
    state = cp["state"]
    cursor = cp["cursor"]
    items = {x["item_id"]: x for x in task["items"]}
    need(state["container"] == task["container"] and state["buffer_capacity"] == task["buffer_capacity"],
         "TASK_CONTAINER_OR_BUFFER_CONFLICT")
    need(0 <= cursor <= len(items) and cursor == state["arrival_count"]
         and state["arrived_ids"] == task["arrival_order"][:cursor]
         and (not state["end_of_stream"] or cursor == len(items)), "ARRIVAL_CURSOR_CONFLICT")
    pending = state["pending_items"]
    placed = state["placed_items"]
    need(len({x["slot"] for x in pending}) == len(pending)
         and all(0 <= x["slot"] < state["buffer_capacity"] for x in pending), "BUFFER_SLOT_CONFLICT")
    need(all(0 <= x["arrival_index"] < cursor and
             x["item"] == items[task["arrival_order"][x["arrival_index"]]] for x in pending),
         "BUFFER_ARRIVAL_OR_PAYLOAD_CONFLICT")
    actual_ids = [x["item"]["item_id"] for x in pending] + [x["item_id"] for x in placed]
    need(Counter(actual_ids) == Counter(state["arrived_ids"]) and len(placed) == state["placed_count"],
         "ARRIVED_PARTITION_CONFLICT")
    need(all(all(box[k] == v for k, v in items[box["item_id"]].items()) for box in placed),
         "PLACED_ITEM_PAYLOAD_CONFLICT")


def audit_target(row, stage, target, context_path, ex):
    cp = stage["checkpoint"]
    event = cp["pending_event"]
    state = cp["state"]
    need(cp["phase"] == "DECISION_READY" and cp["decision"] == row["decision"] and
         event["decision_id"] == row["decision_id"] == f'{ex["job_id"]}_D{cp["decision"]:04d}',
         "TARGET_DECISION_CONFLICT")
    need(all(event[k] is None for k in ("selection", "monitor", "action", "proposed_action"))
         and event["before"] == event["after"] == state, "TARGET_PREACTION_CONFLICT")
    audit_arrival(cp, ex["task"])
    pub = parse_reference(row["public"])
    prefix = parse_reference(row["prefix"])
    pool = parse_reference(row["pool"], exact=True)
    need(pub["task_id"] == ex["task"]["task_id"] and
         pub["source_group"] == ex["task"]["source_group_id"], "PUBLIC_TASK_CONFLICT")
    need(prefix == public_projection(state), "PUBLIC_STATE_PROJECTION_CONFLICT")
    exact_target = parse_reference(target, exact=True)["checkpoint"]["pending_event"]
    need(pool == exact_target["bundle"]["selectable_candidates"], "PUBLIC_POOL_MEMBER_OR_ORDER_CONFLICT")
    need(sorted(x["candidate_id"] for x in pool) == row["candidate_ids"], "FROZEN_POOL_ID_CONFLICT")
    obs = event["observation"]
    bundle = event["bundle"]
    ctx = event["context"]
    need(read(context_path) == ctx, "LEDGER_CONTEXT_CONFLICT")
    local = ctx["local_binding"]
    mapping = ctx["display_mapping"]
    ids = {x["candidate_id"]: x for x in bundle["selectable_candidates"]}
    public_mapping = {m["label"]: (m["candidate_id"], m["candidate_digest"]) for m in pub["display_mapping"]}
    need(len(mapping) == len(ids) == len(pub["display_mapping"]) and
         public_mapping == {k: (v["candidate_id"], v["candidate_digest"]) for k, v in mapping.items()}
         and {v["candidate_id"] for v in mapping.values()} == set(ids), "PUBLIC_MAPPING_CONFLICT")
    for mapped in mapping.values():
        candidate = ids[mapped["candidate_id"]]
        need(mapped["candidate_digest"] == digest(candidate) and mapped["pick_item_id"] == candidate["pick_item_id"],
             "MAPPING_MEMBER_BINDING_CONFLICT")
    need(all(p["candidate_digest"] == digest(ids[p["candidate_id"]]) for p in pub["pool"]),
         "PUBLIC_CANDIDATE_DIGEST_CONFLICT")
    need(local["decision_id"] == event["decision_id"] and local["job_id"] == cp["job_id"] and
         local["mapping_digest"] == digest(mapping) and local["config_digest"] == cp["config_digest"] and
         local["runtime_identity"] == cp["runtime_identity"] and
         local["state_hash"] == obs["state_hash"] and
         local["observation_digest"] == obs["observation_digest"] == bundle["observation_digest"] and
         local["selectable_digest"] == bundle["selectable_digest"], "CONTEXT_OBSERVATION_BINDING_CONFLICT")
    need(obs["observation_digest"] == digest({k: v for k, v in obs.items()
                                              if k not in ("request_id", "observation_digest")}),
         "OBSERVATION_SEAL_CONFLICT")
    expected_pending = [{"object_id": x["item"]["item_id"], "arrival_index": x["arrival_index"],
                         "slot": x["slot"]} for x in state["pending_items"]]
    need(obs["buffer_context"] == dict(capacity=state["buffer_capacity"], end_of_stream=state["end_of_stream"],
                                       event_index=state["event_index"], pending=expected_pending),
         "OBSERVATION_BUFFER_CONFLICT")
    for views, originals in ((obs["available_objects"], [x["item"] for x in state["pending_items"]]),
                             (obs["placed_objects"], state["placed_items"])):
        need(len(views) == len(originals), "OBSERVATION_LENGTH_CONFLICT")
        for view, original in zip(views, originals, strict=True):
            need(view["object_id"] == original["item_id"] and
                 all(view[k] == original[k] for k in ("dimensions_mm", "mass_kg", "stackable")) and
                 view["physical_top_load_limit_kg"] == original["top_load_limit_kg_synthetic"] and
                 all(view[k] == original[k] for k in ("pose", "oriented_size_mm") if k in original),
                 "OBSERVATION_OBJECT_CONFLICT")
    return dict(cursor=cp["cursor"], arrival_count=state["arrival_count"], placed_count=state["placed_count"],
                buffer_slots=expected_pending, arrived_ids=state["arrived_ids"],
                public_candidate_count=len(pool), public=child(row["public"], "/display_mapping"),
                public_state=child(row["public"], "/public_state"), public_pool=child(row["public"], "/pool"),
                pool=row["pool"], prefix=row["prefix"], checkpoint=child(target, "/checkpoint"),
                arrival=child(target, "/checkpoint/cursor"), buffer=child(target, "/checkpoint/state/pending_items"),
                placed_ledger=child(target, "/checkpoint/state/placed_items"),
                before=child(target, "/checkpoint/pending_event/before"),
                saved_pool=child(target, "/checkpoint/pending_event/bundle/selectable_candidates"),
                observation=child(target, "/checkpoint/pending_event/observation"),
                mapping=child(target, "/checkpoint/pending_event/context/display_mapping"),
                ledger_context=ref(context_path))


def audit_commit(monitored, committed, ready, ex):
    event = committed["checkpoint"]["pending_event"]
    prior = monitored["checkpoint"]["pending_event"]
    before, after = event["before"], event["after"]
    monitor = event["monitor"]
    selection = event["selection"]
    need(monitored["checkpoint"]["phase"] == "MONITORED" and committed["checkpoint"]["phase"] == "COMMITTED"
         and ready["checkpoint"]["phase"] == "READY" and event["event"] == "PLACE"
         and event["decision_id"] == prior["decision_id"] and before == prior["before"]
         and monitor == prior["monitor"] and selection == prior["selection"]
         and event["proposed_action"] == prior["proposed_action"] and
         all(event[k] == prior[k] for k in ("context", "bundle", "observation")),
         "MONITORED_COMMITTED_SEQUENCE_CONFLICT")
    need(selection["status"] in ("selected", "singleton") and
         selection["local_binding_digest"] == digest(event["context"]["local_binding"]),
         "COMMIT_SELECTION_CONFLICT")
    chosen = next(x for x in event["bundle"]["selectable_candidates"]
                  if x["candidate_id"] == selection["selected_candidate_id"])
    binding = monitor["binding"]
    result = monitor["result"]
    expected_hashes = dict(state_digest=before, candidate_digest=chosen, action_digest=event["proposed_action"],
                           bundle_digest=event["bundle"], context_digest=event["context"],
                           config_digest=ex["config"], selection_digest=selection)
    need(binding == {k: digest(v) for k, v in expected_hashes.items()} |
         dict(decision_id=event["decision_id"], runtime_identity=ex["config"]["runtime_identity"]),
         "STABLE_OUTER_BINDING_CONFLICT")
    frozen = ex["config"]["stability_monitor"]
    need(frozen["enabled"] and monitor["attempted"] and monitor["committed"] is False and
         monitor["status"] == result["status"] == "STABLE" and
         not result.get("diagnostics", {}).get("TEST_DOUBLE", False) and
         monitor["result_digest"] == digest(result) and
         monitor["credential_digest"] == digest({k: v for k, v in monitor.items() if k != "credential_digest"}) and
         result["algorithm_identity"] == frozen["algorithm_identity"] and
         result["config_digest"] == digest(frozen["kernel_config"]), "STABLE_RESULT_SEAL_CONFLICT")
    evaluated = result["evaluated_pose"]
    picked = chosen["pick_item_id"]
    need(result["candidate_id"] == evaluated["item_id"] == picked and
         evaluated["oriented_size_mm"] == chosen["oriented_size_mm"] and
         evaluated["original_bottom_center_mm"] ==
         [chosen["pose"][k] for k in ("x_mm", "y_mm", "z_base_mm")], "MONITOR_EXACT_POSE_CONFLICT")
    need(event["action"] == event["proposed_action"] and event["action"]["candidate_id"] == chosen["candidate_id"]
         and event["context"]["display_mapping"][selection["selected_display_id"]]["candidate_id"] ==
         chosen["candidate_id"], "COMMITTED_ACTION_CONFLICT")
    placed = after["placed_items"][-1]
    need(after["placed_count"] == before["placed_count"] + 1 and placed["item_id"] == picked and
         placed["pose"] == chosen["pose"] and placed["oriented_size_mm"] == chosen["oriented_size_mm"] and
         after["pending_items"] == [x for x in before["pending_items"] if x["item"]["item_id"] != picked] and
         committed["checkpoint"]["state"] == ready["checkpoint"]["state"] == after,
         "COMMIT_AFTER_OR_BUFFER_CONFLICT")
    need(any(all(x.get(k) == event.get(k) for k in ("decision_id", "before", "after", "action", "proposed_action",
             "monitor", "selection", "bundle", "context", "observation", "event"))
             for x in ready["checkpoint"]["events"]), "READY_COMMITTED_EVENT_MISSING")
    audit_arrival(committed["checkpoint"], ex["task"])
    return dict(decision_id=event["decision_id"], placed_item_id=picked, candidate_id=chosen["candidate_id"],
                monitor_status="STABLE", result_digest=monitor["result_digest"])


def main():
    frozen = read(OUT / "freeze_manifest.json")
    freeze_receipt = read(OUT / "freeze_receipt.json")
    need(READS[str(OUT / "freeze_manifest.json")] == freeze_receipt["freeze_sha256"], "FREEZE_CHANGED")
    ARCHIVE.update(frozen["historical_file_receipts"])
    ARCHIVE.update(frozen["frozen_files"])
    saved_assignments = B2 / "materials/training_plan.json"
    assignments = read(saved_assignments)["assignments"]
    source_manifest = B2 / "source_manifest.json"
    sources = read(source_manifest)
    historical_head = read(C1 / "handoff.json")["head"]
    source_mismatches = []
    for path, expected in sources.items():
        actual = subprocess.run(["git", "show", f"{historical_head}:{SRC / path}"],
                                capture_output=True, check=False)
        if actual.returncode != 0 or sha(actual.stdout) != expected:
            source_mismatches.append(str(SRC / path))
    rows, source_records, runs = [], [], []
    errors = (OSError, ValueError, KeyError, StopIteration, AssertionError)
    for baseline in EXPECTED:
        selected = [r for r in frozen["registered"] if r["baseline"] == baseline]
        root = B2 / f"materials/future_runs/baseline_{baseline}"
        activation_path = root / "activation.json"
        activation = read(activation_path)
        ex = activation["execution"]
        i, a = next((i, v) for i, v in enumerate(assignments) if v["ordinal"] == baseline)
        raw_task = parse_reference(a["task_ref"])
        runtime_task = ex["task"]
        need(sealed(activation) and sealed(ex) and sealed(activation["initial_checkpoint"]), "ACTIVATION_SEAL_CONFLICT")
        need(parse_reference(a["execution_ref"]) == ex and ex["job_id"] == a["job_id"] and
             runtime_task["task_id"] == raw_task["task_id"] == a["task_id"] and
             a["runtime_task_digest"] == digest(runtime_task) and runtime_task["frozen_task_digest"] == digest(raw_task),
             "ACTIVATION_ASSIGNMENT_TASK_CONFLICT")
        need(runtime_task["arrival_order"] == raw_task["arrival_order"] and
             a["arrival_digest"] == digest(runtime_task["items"]), "FROZEN_ARRIVAL_ORDER_CONFLICT")
        for old, new in zip(raw_task["items"], runtime_task["items"], strict=True):
            need(all(old[k] == new[k] for k in ("item_id", "dimensions_mm", "mass_kg", "stackable",
                  "top_load_limit_kg_synthetic", "fragile", "weight_class")) and new["product_category"] == "general",
                 "RAW_RUNTIME_ITEM_PROJECTION_CONFLICT")
        need(ex["identity"]["source"] == digest(sources) and not source_mismatches, "HISTORIC_SOURCE_CONFLICT")
        assignment = ref(saved_assignments, f"/assignments/{i}")
        need(all(r.get("component") == a["component"] and r.get("original_order") == raw_task["source_order_key"]
                 and r.get("source_group") == runtime_task["source_group_id"] for r in selected
                 if r.get("geometry_material") == "PUBLIC_FILES_BOUND"), "SOURCE_ASSIGNMENT_CONFLICT")
        source_records.append(dict(baseline=baseline, assignment=assignment, task_ref=a["task_ref"],
                                   source_register=a["source_register_ref"], historical_exposure=a["exposure"],
                                   component=a["component"], original_order=raw_task["source_order_key"],
                                   task_id=raw_task["task_id"], source_group=runtime_task["source_group_id"],
                                   unseen=False))
        wanted = {r["decision_id"]: r for r in selected}
        upper = max(r["decision"] for r in selected)
        chain = []
        chain_error = None
        monitored = committed = None
        commits = []
        commit_errors = []
        prev = activation
        prev_cp = activation["initial_checkpoint"]
        previous_ready = prev_cp
        for seq, path in enumerate(sorted((root / "stages").glob("*.json")), 1):
            try:
                need(path.name == f"{seq:06d}.json" and str(path) in ARCHIVE, "JOURNAL_FILE_MISSING_OR_UNSEALED")
                stage = read(path)
                cp = stage["checkpoint"]
                need(stage["sequence"] == seq and stage["previous_digest"] == digest(prev) and
                     stage["execution_digest"] == digest(ex) and sealed(stage) and sealed(cp),
                     "JOURNAL_CHAIN_CONFLICT")
                need(cp["task_digest"] == digest(runtime_task) and cp["config_digest"] == digest(ex["config"]) and
                     cp["runtime_identity"] == ex["config"]["runtime_identity"] and cp["job_id"] == ex["job_id"]
                     and cp["method"] == "jev_no_memory", "CHECKPOINT_IDENTITY_CONFLICT")
                target = ref(path)
                chain.append(target | {"sequence": seq, "phase": cp["phase"]})
                phase = cp["phase"]
                event = cp["pending_event"]
                if phase == "MONITORED":
                    monitored = (stage, target)
                elif phase == "COMMITTED":
                    committed = (stage, target)
                elif phase == "READY" and prev_cp["phase"] == "COMMITTED":
                    try:
                        need(monitored is not None and committed is not None, "MISSING_INHERITED_STAGE")
                        evidence = audit_commit(monitored[0], committed[0], stage, ex)
                        commits.append(evidence | dict(
                            monitor=child(monitored[1], "/checkpoint/pending_event/monitor"),
                            commit=child(committed[1], "/checkpoint/pending_event"),
                            ready=child(target, "/checkpoint/state"),
                        ))
                    except errors as exc:
                        commit_errors.append(dict(stage=target, reason=str(exc)))
                    monitored = committed = None
                if phase == "READY":
                    previous_ready = cp
                if phase == "DECISION_READY" and event["decision_id"] in wanted:
                    row = wanted.pop(event["decision_id"])
                    audit = row | dict(stage_sequence=seq, activation=ref(activation_path),
                                       assignment=assignment, target=target, inherited_commits=list(commits),
                                       inherited_gaps=list(commit_errors))
                    audit["prefix_evidence"] = "EVIDENCE_COMPLETE_PENDING_QA"
                    try:
                        need(row["geometry_material"] == "PUBLIC_FILES_BOUND", "PUBLIC_MATERIAL_INCOMPLETE")
                        context_path = root / "ledger/contexts" / (event["decision_id"] + ".json")
                        audit["binding"] = audit_target(row, stage, target, context_path, ex)
                        audit["public_private_identity"] = "MATCH"
                    except errors as exc:
                        audit["public_private_identity"] = "MISSING" if isinstance(exc, FileNotFoundError) else "CONFLICT"
                        audit["binding_gap"] = str(exc)
                        audit["prefix_evidence"] = "UNKNOWN"
                    try:
                        need(previous_ready["state"] == cp["state"], "READY_DECISION_STATE_CONFLICT")
                        events = cp["events"]
                        previous_state = activation["initial_checkpoint"]["state"]
                        for old in events:
                            need(old["before"] == previous_state, "INHERITED_EVENT_STATE_CHAIN_CONFLICT")
                            previous_state = old["after"]
                        need(previous_state == cp["state"], "INHERITED_EVENT_TARGET_STATE_CONFLICT")
                        places = [old for old in events if old["event"] == "PLACE"]
                        need(not commit_errors and len(places) == len(commits) == cp["state"]["placed_count"] and
                             [x["decision_id"] for x in places] == [x["decision_id"] for x in commits] and
                             [x["item_id"] for x in cp["state"]["placed_items"]] ==
                             [x["placed_item_id"] for x in commits], "INHERITED_STABLE_OR_COMMIT_INCOMPLETE")
                    except errors as exc:
                        audit["prefix_evidence"] = "UNKNOWN"
                        audit["inheritance_gap"] = str(exc)
                    rows.append(audit)
                if phase == "DECISION_READY" and cp["decision"] >= upper:
                    break
                prev, prev_cp = stage, cp
            except errors as exc:
                chain_error = dict(path=str(path), reason=str(exc))
                break
        for row in wanted.values():
            rows.append(row | dict(prefix_evidence="UNKNOWN", public_private_identity="MISSING",
                                   binding_gap=chain_error or "TARGET_DECISION_READY_MISSING"))
        runs.append(dict(baseline=baseline, activation=ref(activation_path), journal=chain,
                         chain_gap=chain_error, stop_after_decision=upper,
                         historical_dependencies=ex["identity"]["dependencies"]))
    states = sorted(rows, key=lambda r: (r["baseline"], r["decision"]))
    write("state_inventory.json", dict(version="jm_c1_saved_prefix_inventory_v1", states=states, journals=runs,
                                      files_read=READS, freeze_sha256=freeze_receipt["freeze_sha256"],
                                      historical_source=dict(ref=ref(source_manifest), head=historical_head,
                                                             checked=len(sources), mismatches=source_mismatches),
                                      production_bridge="NOT_RUN"))
    write("source_inventory.json", dict(version="jm_c1_saved_sources_v1", baselines=source_records,
                                       exposure=frozen["source_roles"], independent_unseen_sources=0))
    print(Counter((r["prefix_evidence"], r["public_private_identity"]) for r in states))
    for row in states:
        if row["prefix_evidence"] == "UNKNOWN":
            print(row["baseline"], row["decision"], row.get("binding_gap"), row.get("inheritance_gap"),
                  row.get("inherited_gaps"))


if __name__ == "__main__":
    main()

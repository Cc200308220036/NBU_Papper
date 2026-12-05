"""Import the registered C1 first pair for offline startup validation."""
from __future__ import annotations

import argparse
from copy import deepcopy
from pathlib import Path

from semantic_pallet_planner.o4.extensions.e2.protocol import observation

from . import packaging_archive_prefix as archive
from . import packaging_jev_v13 as v13
from . import packaging_pair_driver as driver
from .contracts import CandidateBundle, DecisionContext, JevSelectError, canonical, digest, validate_schema
from .packaging_versions import JM_C1_PREFIX_IMPORT
from .stability.monitor import validate_monitor

REGISTRATION = Path(__file__).with_name("configs") / "jm_c1_first_pair_registration_v1.json"


def _need(condition, code, path=""):
    if not condition:
        raise JevSelectError("c1_prefix_" + code, str(path))


def _sealed(value, path):
    _need(value["record_digest"] == digest({k: v for k, v in value.items() if k != "record_digest"}),
          "seal_changed", path)


def _load_originals(root, registration):
    originals = {}
    for path, expected in registration["files"].items():
        try:
            raw = archive.path_under(root, path).read_bytes()
        except OSError as exc:
            raise JevSelectError("c1_prefix_missing_original", path) from exc
        _need(archive.sha(raw) == expected, "original_bytes_changed", path)
        value = archive.strict_load(raw)
        canonical(value)
        originals[Path(path)] = value
    return originals


def _journal(originals, chain, registration):
    path = chain / "activation.json"
    prior = activation = originals[path]
    execution = activation["execution"]
    validate_schema("jm_v13_execution", execution)
    for value in (activation, execution, activation["initial_checkpoint"]):
        _sealed(value, path)
    seen = []
    for number in range(1, registration["stage"] + 1):
        path = chain / f"stages/{number:06}.json"
        record = originals[path]
        cp = record["checkpoint"]
        validate_schema("jm_v13_journal", record)
        validate_schema("checkpoint_v13", cp)
        _sealed(record, path)
        _sealed(cp, path)
        _need(record["sequence"] == number and record["previous_digest"] == digest(prior)
              and record["execution_digest"] == digest(execution), "journal_binding", path)
        _need(cp["job_id"] == execution["job_id"] and cp["method"] == "jev_no_memory"
              and cp["task_digest"] == digest(execution["task"])
              and cp["config_digest"] == digest(execution["config"])
              and cp["runtime_identity"] == execution["config"]["runtime_identity"], "checkpoint_identity", path)
        seen.append((path, cp))
        prior = record
    return activation, seen


def _inherited(activation, journal, target, hashes):
    base = activation["initial_checkpoint"]["state"]
    history = []
    for event in target["events"]:
        _need(event["before"] == base and event["event"] in ("WAIT_RECEIVE", "PLACE"),
              "saved_event_continuity")
        base = event["after"]
        if event["event"] == "PLACE":
            history.append(event)
    _need(base == target["state"], "saved_event_target_state")

    execution = activation["execution"]
    records, committed = [], []
    for index, (path, cp) in enumerate(journal[:-1]):
        if cp["phase"] != "COMMITTED":
            continue
        _need(index > 0, "commit_without_monitor", path)
        mon_path, mon_cp = journal[index - 1]
        ready_path, ready = journal[index + 1]
        monitored, event = mon_cp["pending_event"], cp["pending_event"]
        _need(mon_cp["phase"] == "MONITORED" and ready["phase"] == "READY" and event["event"] == "PLACE",
              "inherited_phase", path)
        same = ("decision_id", "before", "bundle", "context", "observation", "selection", "proposed_action", "monitor")
        _need(all(monitored[k] == event[k] for k in same) and monitored["before"] == mon_cp["state"]
              and event["after"] == cp["state"] == ready["state"], "inherited_state_binding", path)
        selected = monitored["selection"]
        candidate = driver.resolve_constructed_display_id(
            DecisionContext.from_dict(monitored["context"]), selected["selected_display_id"],
            monitored["observation"], CandidateBundle.from_dict(monitored["bundle"]), execution["config"])
        monitor = monitored["monitor"]
        _need(monitor["status"] == "STABLE" and not monitor["result"]["diagnostics"].get("TEST_DOUBLE", False),
              "inherited_stable_required", mon_path)
        validate_monitor(monitor, monitored["before"], candidate, monitored, execution["config"], require_stable=True)
        placed = event["after"]["placed_items"][-1]
        _need(event["action"] == monitored["proposed_action"]
              and event["action"]["candidate_id"] == selected["selected_candidate_id"] == candidate["candidate_id"]
              and placed["item_id"] == candidate["pick_item_id"] and placed["pose"] == candidate["pose"]
              and placed["oriented_size_mm"] == candidate["oriented_size_mm"]
              and event["after"]["placed_count"] == event["before"]["placed_count"] + 1
              and event["after"]["pending_items"] == [
                  p for p in event["before"]["pending_items"] if p["item"]["item_id"] != placed["item_id"]
              ], "inherited_exact_commit", path)
        _need(len(records) < len(history) and history[len(records)]["decision_id"] == event["decision_id"]
              and all(history[len(records)][k] == event[k] for k in (*same, "event", "action", "after")),
              "inherited_history_binding", path)
        committed.append(placed["item_id"])

        def reference(original, pointer):
            return dict(path=original.as_posix(), sha256=hashes[original.as_posix()], pointer=pointer)

        records.append(dict(decision_id=event["decision_id"], item_id=placed["item_id"],
                            candidate_id=candidate["candidate_id"], monitor_result_digest=monitor["result_digest"],
                            monitor=reference(mon_path, "/checkpoint/pending_event/monitor"),
                            commit=reference(path, "/checkpoint/pending_event"),
                            ready_state=reference(ready_path, "/checkpoint/state")))
    _need(len(records) == len(history) == target["state"]["placed_count"]
          and committed == [box["item_id"] for box in target["state"]["placed_items"]], "inherited_count")
    return records


def _target(originals, ex, target, registration, chain):
    task = ex["task"]
    assignments = originals[Path(archive.B) / "materials/training_plan.json"]["assignments"]
    assignment = next(x for x in assignments if x["ordinal"] == registration["baseline"])
    raw_task_ref = assignment["task_ref"]
    config = ex["config"]
    _need(assignment["job_id"] == ex["job_id"] and ex == originals[Path(assignment["execution_ref"]["path"])]
          and task["frozen_task_digest"] == digest(originals[Path(raw_task_ref["path"])])
          and registration["files"][raw_task_ref["path"]] == raw_task_ref["sha256"]
          and assignment["runtime_task_digest"] == digest(task)
          and assignment["arrival_digest"] == digest(task["items"])
          and config["runtime_identity"]["task_identity"] == digest(task)
          and config["runtime_identity"]["data_identity"] == assignment["data_identity"]
          and ex["identity"]["source"] == digest(originals[Path(archive.B) / "source_manifest.json"]),
          "task_binding")
    state, event = target["state"], target["pending_event"]
    cursor = target["cursor"]
    _need(target["phase"] == "DECISION_READY" and cursor == state["arrival_count"] == registration["cursor"]
          and state["placed_count"] == registration["placed_count"]
          and event["decision_id"] == registration["decision_id"]
          and event["decision_id"] == ex["job_id"] + f'_D{target["decision"]:04d}'
          and event["before"] == event["after"] == state
          and all(event[k] is None for k in ("selection", "monitor", "action", "proposed_action")),
          "registered_decision_binding")
    arrived = task["arrival_order"][:cursor]
    pending = state["pending_items"]
    items = {item["item_id"]: item for item in task["items"]}
    _need(state["arrived_ids"] == arrived
          and state["attributes"] == {k: task["attributes"][k] for k in arrived}
          and all(0 <= p["arrival_index"] < cursor and p["item"] == items[arrived[p["arrival_index"]]] for p in pending),
          "arrival_binding")
    original_observation = event["observation"]
    _need(observation(state, task["instruction_text"], task["regions"]) == original_observation,
          "saved_observation")
    public_root = Path(archive.C) / f'public/baseline_{registration["baseline"]}'
    entry = next(x for x in originals[public_root / "index.json"]["decisions"]
                 if x["decision_id"] == registration["decision_id"])
    public_path = public_root / entry["public_ref"]["path"]
    public = originals[public_path]
    saved_pool = originals[public_root / public["pool_ref"]["path"]]
    _need(entry["status"] == "PUBLIC_SAVED" and public["decision_id"] == event["decision_id"]
          and public["public_state"] == originals[public_root / public["prefix_ref"]["path"]]
          and saved_pool == event["bundle"]["selectable_candidates"]
          and [c["frozen_candidate"] for c in public["pool"]] == saved_pool
          and event["context"] == originals[chain / "ledger/contexts" / f'{event["decision_id"]}.json'],
          "saved_pool_context")
    original_mapping = event["context"]["display_mapping"]
    _need(len(original_mapping) == len(saved_pool) == entry["candidate_count"] == len(public["display_mapping"])
          and {m["label"]: (m["candidate_id"], m["candidate_digest"]) for m in public["display_mapping"]}
          == {k: (m["candidate_id"], m["candidate_digest"]) for k, m in original_mapping.items()},
          "saved_mapping")
    return raw_task_ref, state, event


def _no_new_monitor(*_args, **_kwargs):
    raise JevSelectError("c1_prefix_unexpected_new_monitor")


def _startup(role, candidate_id, state, event, cursor, task, config, import_id):
    mapping = event["context"]["display_mapping"]
    labels = [label for label, row in mapping.items() if row["candidate_id"] == candidate_id]
    _need(len(labels) == 1, "registered_candidate_missing", role)
    label = labels[0]
    candidate = next((c for c in event["bundle"]["selectable_candidates"] if c["candidate_id"] == candidate_id), None)
    _need(candidate is not None, "registered_candidate_missing", role)
    material = {
        "retained": {"state": state, "arrival_cursor": cursor,
                     **{key: event[key] for key in ("observation", "context", "bundle")}},
        "first_step": {"candidate": candidate, "selected_display_id": label},
    }
    ex = dict(version=JM_C1_PREFIX_IMPORT, job_id=f"{import_id}_{role}", task=task,
              config=config, material=material)
    physical_request_id = event["observation"]["request_id"]

    def initial(binding):
        return driver.build_saved_prefix_checkpoint(binding, observation_request_id=physical_request_id)

    cp = initial(ex)
    driver._validate_checkpoint(cp, ex, initial, driver.resolve_constructed_display_id, _no_new_monitor)
    restored_context = deepcopy(cp["pending_event"]["context"])
    for key in ("job_id", "decision_id", "config_digest", "runtime_identity"):
        restored_context["local_binding"][key] = event["context"]["local_binding"][key]
    _need(cp["state"] == state and cp["cursor"] == cursor and cp["events"] == []
          and cp["pending_event"]["bundle"] == event["bundle"]
          and cp["pending_event"]["observation"] == event["observation"]
          and restored_context == event["context"], "startup_preservation", role)
    return cp


def load_saved_prefix(root):
    """Validate and return the pinned C1 task, original decision and inherited receipts."""
    raw_registration = REGISTRATION.read_bytes()
    registration = archive.strict_load(raw_registration)
    _need(registration["version"] == "jm_c1_first_pair_registration_v1", "registration_version")
    chain = Path(archive.B) / f'materials/future_runs/baseline_{registration["baseline"]}'
    originals = _load_originals(root, registration)
    activation, journal = _journal(originals, chain, registration)
    path, cp = journal[-1]
    ex = activation["execution"]
    task_ref, state, event = _target(originals, ex, cp, registration, chain)
    inherited = _inherited(activation, journal, cp, registration["files"])
    return registration, archive.sha(raw_registration), path, ex, cp, task_ref, state, event, inherited


def import_prefix(root, namespace):
    """Build sealed offline startup evidence for exactly the registered A/B pair."""
    _need(isinstance(namespace, str) and 0 < len(namespace) <= 80
          and namespace.isascii() and all(c.isalnum() or c in "-_" for c in namespace), "namespace")
    registration, registration_digest, path, ex, cp, task_ref, state, event, inherited = load_saved_prefix(root)
    config = v13.load_config(data_identity=ex["config"]["runtime_identity"]["data_identity"],
                            task_digest=cp["task_digest"])
    v13.preflight(config)
    import_id = "JM_C1_OFFLINE_" + digest([registration_digest, namespace, config])[:24]
    starts = {role: _startup(role, candidate_id, state, event, cp["cursor"], ex["task"], config, import_id)
              for role, candidate_id in registration["candidates"].items()}
    material = archive.seal(dict(
        version=JM_C1_PREFIX_IMPORT, classification="NON_EXECUTABLE", execution_admission="NOT_READY",
        real_calls_authorized=0, registration_sha256=registration_digest, namespace=namespace,
        target=dict(decision_id=event["decision_id"], stage=registration["stage"], path=path.as_posix(),
                    sha256=registration["files"][path.as_posix()]),
        preserved=dict(cursor=cp["cursor"], placed_count=state["placed_count"], state_digest=digest(state),
                       task_ref=task_ref, runtime_task_digest=cp["task_digest"],
                       historical_runtime_identity_digest=digest(cp["runtime_identity"]),
                       historical_event_digest=digest(cp["events"])),
        startup_config_digest=digest(config), inherited_commits=inherited, starts=starts,
    ))
    validate_schema(JM_C1_PREFIX_IMPORT, material)
    return material


def validate_import(root, material):
    """Read-back gate. A recomputed seal alone cannot authorize changed material."""
    validate_schema(JM_C1_PREFIX_IMPORT, material)
    _sealed(material, "<import>")
    for role, checkpoint in material["starts"].items():
        validate_schema("checkpoint_v13", checkpoint)
        _sealed(checkpoint, role)
    expected = import_prefix(root, material["namespace"])
    _need(canonical(expected) == canonical(material), "startup_material_changed")
    return material


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path("."))
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--prepare", metavar="NAMESPACE")
    group.add_argument("--validate", type=Path)
    args = parser.parse_args()
    try:
        if args.validate is None:
            output = import_prefix(args.root, args.prepare)
        else:
            material = validate_import(args.root, archive.strict_load(args.validate.read_bytes()))
            output = dict(status="STARTUP_VALIDATED", roles=sorted(material["starts"]),
                          cursor=material["preserved"]["cursor"], inherited_commits=len(material["inherited_commits"]),
                          record_digest=material["record_digest"], execution_admission=material["execution_admission"])
    except (OSError, ValueError) as exc:
        parser.exit(1, str(exc) + "\n")
    print(canonical(output))


if __name__ == "__main__":
    main()

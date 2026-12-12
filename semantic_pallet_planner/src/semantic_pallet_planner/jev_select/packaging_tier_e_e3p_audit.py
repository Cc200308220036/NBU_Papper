"""Recompute E3p only from the sealed development manifest and local archives."""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import contextmanager
from decimal import Decimal
import json
import mmap
import os
from pathlib import Path
import sys
from unittest.mock import patch

from . import dataset_packaging, episode, packaging_remote, selector
from . import packaging_tier_e_e3l_posterior_projection as posterior
from . import packaging_tier_e_e3p_layer as layer
from .contracts import digest

e3, pool, holdout = posterior.e3, posterior.pool, posterior.holdout
OUTPUT = Path("semantic_pallet_planner/outputs/EXP_TIER_E_20261212_E3P_D0002_BIFURCATION_AND_LAYER_AUDIT")
ARCHIVES = {
    "E3b": ("EXP_TIER_E_20261209_E3B_LIVE", 9),
    "E3f": ("EXP_TIER_E_20261210_E3F_STEP_LIVE", 6),
    "E3i": ("EXP_TIER_E_20261210_E3I_POOL2_STEP_LIVE", 9),
    "E3k": ("EXP_TIER_E_20261211_E3K_M3V2_ABLATION_LIVE", 6),
    "E3m": ("EXP_TIER_E_20261211_E3M_M4_POOL2_CLOSED_LOOP_LIVE", 6),
    "E3o": ("EXP_TIER_E_20261211_E3O_M4_COMPACT_CLOSED_LOOP_LIVE", 12),
}
M0 = "M0_F0_N"
M4 = "M4_StratumProj_SameObj"
FOCUS = "00100555"
BRANCHES = ("C43", "C35", "C30", "C47")
BANDS = ((14, 20), (21, 30), (31, 40))
REFUSALS = {"UNSTABLE", "UNASSESSABLE", "ERROR"}


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


_guard_depth = 0
_guard_installed = False


def _audit_hook(event, args):
    if not _guard_depth:
        return
    if event.startswith("socket.") or event == "os.system":
        raise PermissionError("E3p offline guard blocked network or subprocess")
    if event == "subprocess.Popen" and args[1] != ["file", "-b", sys.executable]:
        raise PermissionError("E3p blocked subprocess outside the Python platform probe")
    if event in {"open", "os.listdir", "os.scandir"} and isinstance(args[0], (str, bytes, os.PathLike)):
        name = Path(os.fsdecode(args[0])).name.lower()
        if name.startswith((".env", "pool1", "credentials", "typesafe_api_key")) or name in {".netrc", "deepseek_api.md"}:
            raise PermissionError("E3p blocked a credential or formal pool path")


@contextmanager
def offline_guard():
    global _guard_depth, _guard_installed
    if not _guard_installed:
        sys.addaudithook(_audit_hook)
        _guard_installed = True
    original = os.environ.__class__.__getitem__
    original_iter = os.environ.__class__.__iter__

    def sensitive(key):
        lowered = os.fsdecode(key).lower()
        return any(word in lowered for word in ("api_key", "token", "secret", "credential", "password"))

    def guarded_get(environment, key):
        if sensitive(key):
            raise PermissionError("E3p blocked a credential environment lookup")
        return original(environment, key)

    _guard_depth += 1
    try:
        def guarded_iter(environment):
            return (key for key in original_iter(environment) if not sensitive(key))

        with patch.object(os.environ.__class__, "__getitem__", guarded_get), \
             patch.object(os.environ.__class__, "__iter__", guarded_iter):
            yield
    finally:
        _guard_depth -= 1


def development_manifest(repo):
    path = repo / pool.POOL2
    require(holdout.file_sha(path) == pool.SEALED_INPUTS[pool.POOL2], "Sealed pool 2 manifest changed")
    manifest = read(path)
    entries = {row["component_id"]: row for row in manifest["orders"]}
    band_counts = [sum(lo <= row["items"] <= hi for row in entries.values()) for lo, hi in BANDS]
    require(manifest["pool"] == "TIER_E_DEVELOPMENT_ONLY" and len(entries) == len(manifest["orders"]) == 12
            and band_counts == [4, 4, 4], "Unexpected development denominator")
    require(all(cid == row["representative_raw_key"] for cid, row in entries.items()),
            "Unexpected development key")
    return manifest, entries


def load_development_order(repo, entries, cid):
    """Seek and decode only an authorized record, without deserializing the corpus."""
    require(cid in entries, "Raw order is outside the sealed development manifest")
    entry = entries[cid]
    marker = f'"{cid}": {{"item_sequence":'.encode()
    with (repo / holdout.RAW).open("rb") as stream, mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ) as data:
        start = data.find(marker)
        require(start >= 0, "Authorized order is missing")
        next_key = pool.KEY_PREFIX.search(data, start + len(marker))
        end = next_key.start() if next_key else len(data)
        order, _ = json.JSONDecoder().raw_decode(data[start + len(cid) + 4:end].decode("utf-8"))
    require(digest(order) == entry["representative_order_digest"], "Authorized order digest changed")
    return order


def development_tasks(repo):
    manifest, entries = development_manifest(repo)
    cfg = read(repo / "semantic_pallet_dataset_v1/configs/mvd_v0.1.json")
    weights = read(repo / "semantic_pallet_dataset_v1/statistics/dataset_summary.json")["weight_class_thresholds_kg"]
    spec = dataset_packaging.packaging_spec()
    normalizer = holdout.load_normalizer(repo)
    identity = digest(manifest)
    for cid, entry in entries.items():
        order = load_development_order(repo, entries, cid)
        task = holdout.development_task(entry, order, spec, cfg, weights, normalizer)
        runtime = packaging_remote.load_remote_config(data_identity=identity, task_digest=digest(task), enabled=True)
        require(runtime["per_object_top_k"] == 16
                and runtime["stability_monitor"]["algorithm"] == "pct_contact_network_v2"
                and runtime["display_order_seed"] == posterior.probe.DEFAULT_DISPLAY_ORDER_SEED,
                "Candidate or monitor settings changed")
        yield cid, task, runtime, identity


def decisions(run):
    return [event for event in run["events"] if event.get("decision_id")]


def selected_label(event):
    return event["selection"]["selected_display_id"] if event["selection"] else None


def monitor_status(event):
    return event["monitor"]["status"] if event["monitor"] else None


def outcome(run, task):
    events = decisions(run)
    require(run["checkpoint"]["phase"] == "TERMINATED", "Replay did not terminate")
    statuses = Counter()
    for event in events:
        status = monitor_status(event)
        if selected_label(event):
            require(status in REFUSALS | {"STABLE"}, "Missing independent monitor decision")
            statuses[status] += 1
        if status in REFUSALS:
            require(event is events[-1] and event["action"] is None and event["before"] == event["after"],
                    "Monitor refusal must stop without committing")
    return e3._compute_geometry_metrics(run["final_state"], task) | {
        "termination": run["checkpoint"]["reason"], "v2": dict(statuses),
        "decision_steps": len(events), "multi_candidate_steps": sum(e["route"] == "CHOICE_REQUIRED" for e in events),
    }


def evidence(event):
    return {"state_digest": digest(event["before"]), "pool_digest": event["bundle"]["selectable_digest"],
            "display_mapping_digest": digest(event["context"]["display_mapping"])}


def fork(task, runtime, event):
    state = event["before"]
    return {"version": e3.PREFIX_PROTOCOL, "task_digest": digest(task), "config_digest": digest(runtime),
            "state": state, "cursor": state["arrival_count"], "evidence": evidence(event)}


class RecordedSelector:
    def __init__(self, rows):
        self.rows = {row["decision_id"]: row for row in rows}

    def select(self, context, *, decision_id):
        label = self.rows[decision_id]["selected"]
        return selector.result(context, status="selected", source="test_double", label=label)


def checked_pair(request_path, response_path):
    request, response = read(request_path), read(response_path)
    body = request["request_body"]
    sha = digest(body)
    require(request["request_body_sha256"] == response["request_body_sha256"] == sha
            and all(request[key] == response[key] for key in ("slot_id", "method_id", "decision_id")),
            "Archived request/response identities disagree")
    retrieved = response["raw_response_json"]
    require(response["network_attempted"] is True and response["transport_origin"] == "jev"
            and response["http_status"] == 200 and response["parse_status"] == "selected"
            and isinstance(retrieved, dict), "Invalid real archive receipt")
    answer = retrieved["answers"]["next_action"]
    require(answer["choice"] == response["selected_display_id"], "Archived native choice differs")
    return body, answer, response


def near_tie_record(body, answer, receipt):
    criteria = body["questions"]["next_action"]["criteria"]
    original, probabilities = answer["choice"], answer["probabilities"]
    picked, tied = layer.near_tie_choice(criteria, original, probabilities)
    ordered = sorted(probabilities.values(), reverse=True)
    margin = Decimal(str(ordered[0])) - Decimal(str(ordered[1]))
    native, alternative = criteria[original], criteria[picked]
    return {
        "slot": receipt["slot_id"], "decision_id": receipt["decision_id"], "task_id": receipt["task_id"],
        "request_sha256": receipt["request_body_sha256"], "answer_digest": digest(answer), "top_margin": str(margin), "eligible": tied,
        "native_candidate_digest": receipt["selected_candidate_digest"],
        "native": original, "selected": picked, "changed": original != picked,
        "probabilities": {label: probabilities[label] for label in tied},
        "candidate_count": len(criteria), "same_object": native["pick_object"] == alternative["pick_object"],
        "same_stratum": native["pose"]["z_base_mm"] == alternative["pose"]["z_base_mm"],
        "native_features": native["features"], "selected_features": alternative["features"],
    }


def archive_root(repo, tag):
    return repo / OUTPUT.parent / ARCHIVES[tag][0]


def historical_near_ties(repo):
    result = {}
    for tag, (_, expected) in ARCHIVES.items():
        raw = archive_root(repo, tag) / "raw"
        requests = sorted(raw.glob(f"*{M0}*.request.json"))
        responses = sorted(raw.glob(f"*{M0}*.response.json"))
        records = []
        require(len(requests) == len(responses) == expected, f"{tag} native archive coverage changed")
        for request, response in zip(requests, responses):
            require(request.name.removesuffix(".request.json") == response.name.removesuffix(".response.json"),
                    f"{tag} unmatched raw archive slot")
            body, answer, receipt = checked_pair(request, response)
            require(receipt["method_id"] == M0, f"{tag} non-M0 receipt in primary audit")
            records.append(near_tie_record(body, answer, receipt))
        result[tag] = {"archived": len(records), "near_ties": sum(len(r["eligible"]) > 1 for r in records),
                       "changed": sum(r["changed"] for r in records), "rows": records}
    return result


def trace_row(event):
    context = event["context"]
    state, criteria = context["model_state"], context["criteria"]
    placed = state["placed_objects"]
    depth = {}
    for box in sorted(placed, key=lambda row: row["pose"]["z_base_mm"]):
        depth[box["object_id"]] = 1 + max(
            (depth[support["object_id"]] for support in box["support_fractions"]), default=0,
        )
    label = selected_label(event)
    action = criteria[label] if label else None
    support = action["features"]["supported_by"] if action else []
    levels = sorted({box["pose"]["z_base_mm"] + box["oriented_size_mm"][2] for box in placed})
    used = {box["object_id"]: box["current_top_load_kg"] for box in placed}
    remaining = {box["object_id"]: box["remaining_top_load_kg"] for box in placed}
    committed = event["action"] is not None
    return {
        "decision": event["decision_id"], "label": label, "picked_object": action["pick_object"] if action else None,
        "pose": action["pose"] if action else None, "selected_features": action["features"] if action else None,
        "placed": event["after"]["placed_count"], "stop": event["reason"], "v2": monitor_status(event),
        "candidate_count": len(criteria), "deck_before": {str(z): layer.intact_deck(state, z) for z in levels},
        "deck_after_on_existing_levels": {
            str(z): layer.intact_deck(state, z, action if committed and action["pose"]["z_base_mm"] <= z
                                      < action["pose"]["z_base_mm"] + action["oriented_size_mm"][2] else None)
            for z in levels
        },
        "support_depth_before": max(depth.values(), default=0),
        "selected_support_depth": 1 + max((depth[key] for key in support), default=0) if action else None,
        "top_load_before_kg": used, "top_load_remaining_before_kg": remaining,
        "selected_top_load_changes": action["load_changes"] if action else [],
        "visible_objects": [
            {key: box[key] for key in ("object_id", "dimensions_mm", "mass_kg", "stackable")}
            for box in state["available_objects"]
        ],
        "generation": event["bundle"]["generation_counts"] if not criteria else None,
    }


def archived_trajectory(repo, task, runtime, start, row):
    run = episode.run_episode(task, RecordedSelector(row["decisions"]), runtime, job_id=row["job"],
                              method="jev_no_memory", training_fork=fork(task, runtime, start))
    events = decisions(run)
    require(len(events) == len(row["decisions"]), "E3o trajectory length changed")
    for event, saved in zip(events, row["decisions"]):
        bound = evidence(event)
        require((event["decision_id"], bound["state_digest"], bound["pool_digest"], bound["display_mapping_digest"],
                 digest(event["after"]), selected_label(event), event["reason"], monitor_status(event))
                == (saved["decision_id"], saved["state_digest"], saved["pool_digest"], saved["display_digest"],
                    saved["after_digest"], saved["selected"], saved["reason"], saved["monitor_status"]),
                "E3o replay differs from the recorded trajectory")
    result = outcome(run, task)
    require(result["termination"] == row["termination"] and result["v2"] == row["monitors"],
            "E3o terminal evidence changed")
    return events, result


def audit_changed_pool2_slots(hist, cid, task, runtime, identity):
    """Use the archived E3i prefix only for changed native choices from this order."""
    rows = [row for row in hist["E3i"]["rows"] if row["changed"] and row["task_id"] == task["task_id"]]
    if not rows:
        return []
    anchor = pool.replay_prefix(task, identity, pool.TARGETS[cid][0])
    context = anchor["context"]
    target = {"task": task, "config": runtime, "state": anchor["before"], "hashes": evidence(anchor)}
    for row in rows:
        require(digest(context["request_body"]) == row["request_sha256"]
                and context["display_mapping"][row["native"]]["candidate_digest"] == row["native_candidate_digest"],
                "Changed archive action does not bind to the rebuilt E3i state")
    labels = sorted({row[key] for row in rows for key in ("native", "selected")})
    branches = {(label, policy): posterior.replay_suffix(target, label, policy)
                for label in labels for policy in layer.POLICIES}
    return [{"slot": row["slot"], "policy": policy, "reference": branches[row["native"], policy],
             "stabilizer": branches[row["selected"], policy]} for row in rows for policy in layer.POLICIES]


def bifurcation(repo, task, runtime, identity):
    root = archive_root(repo, "E3o")
    start = pool.replay_prefix(task, identity, 2)
    rows = [row for row in read(root / "results.json")["orders"] if row["arm"] == M4]
    require([row["repeat"] for row in rows] == [1, 2], "E3o M4 repeat coverage changed")
    traces, probes = [], []
    common = None
    for row in rows:
        events, result = archived_trajectory(repo, task, runtime, start, row)
        anchor = events[2]
        if common is None:
            common = evidence(anchor)
        require(evidence(anchor) == common, "E3o D0002 is not the same public state")
        slot = anchor["decision_id"]
        body, answer, receipt = checked_pair(root / "raw" / f"{slot}.request.json",
                                             root / "raw" / f"{slot}.response.json")
        require(row["decisions"][2]["native_choice"] == answer["choice"]
                and row["decisions"][2]["request_digest"] == receipt["request_body_sha256"],
                "E3o native D0002 is mismatched")
        probes.append(near_tie_record(body, answer, receipt))
        traces.append({"repeat": row["repeat"], "outcome": result, "steps": [trace_row(e) for e in events[2:]]})
    target = {"task": task, "config": runtime, "state": anchor["before"], "hashes": common}
    branches = [posterior.replay_suffix(target, label, policy) for label in BRANCHES for policy in layer.POLICIES]
    state, criteria = anchor["context"]["model_state"], anchor["context"]["criteria"]
    capacity = {label: layer.intact_deck(state, criteria[label]["pose"]["z_base_mm"], criteria[label])
                for label in BRANCHES}
    return {"shared_state": common, "recorded": traces, "forced_branches": branches,
            "native_m4_arm_near_ties": probes, "intact_faces_after_action": capacity}


def new_refusal(base, variant):
    return any(variant["v2"].get(status, 0) > base["v2"].get(status, 0) for status in REFUSALS)


def stress_order(cid, task, runtime, policy):
    arms = {}
    for arm in ("reference", "floor_only", "layer_deck"):
        runner = layer.LayerSelector(policy, arm)
        run = episode.run_episode(task, runner, runtime, job_id=task["task_id"], method="jev_no_memory")
        rows = [
            {"decision": event["decision_id"], "route": event["route"], "v2": monitor_status(event),
             "monitor_reason": event["monitor"]["result"]["reason_code"] if event["monitor"] else None,
             "stop": event["reason"], "placed": event["after"]["placed_count"],
             "selected": selected_label(event)} | runner.choices.get(event["decision_id"], {})
            for event in decisions(run)
        ]
        arms[arm] = outcome(run, task) | {"triggers": dict(runner.counts), "steps": rows}
    base, variant = arms["reference"], arms["layer_deck"]
    delta = variant["placed_items"] - base["placed_items"]
    size = len(task["items"])
    lo, hi = next((lo, hi) for lo, hi in BANDS if lo <= size <= hi)
    return {"component": cid, "band": f"{lo}–{hi}", "policy": policy, "items": size, "delta": delta,
            "new_monitor_stop": new_refusal(base, variant),
            "technical_stop": any(arm["termination"] not in {
                "ALL_ITEMS_PLACED", "STOP_NO_PHYSICAL_CANDIDATE", "PREDICTED_STATIC_INSTABILITY",
                "STABILITY_UNASSESSABLE",
            } for arm in arms.values()),
            "result": "win" if delta > 0 else "loss" if delta < 0 else "tie", **arms}


def summarize_stress(rows, reference):
    summary = {}
    for policy in layer.POLICIES:
        cohort = [row for row in rows if row["policy"] == policy]
        groups = {"all": cohort}
        groups.update({f"{lo}–{hi}": [row for row in cohort if row["band"] == f"{lo}–{hi}"] for lo, hi in BANDS})
        for band, group in groups.items():
            variants = [row["layer_deck"] for row in group]
            refs = [row[reference] for row in group]
            deltas = [variant["placed_items"] - ref["placed_items"] for ref, variant in zip(refs, variants)]
            triggers = Counter()
            ref_v2, variant_v2 = Counter(), Counter()
            for ref, variant in zip(refs, variants):
                triggers.update(variant["triggers"])
                ref_v2.update(ref["v2"])
                variant_v2.update(variant["v2"])
            total, multi = (sum(v[key] for v in variants) for key in ("decision_steps", "multi_candidate_steps"))
            summary.setdefault(policy, {})[band] = {
                "orders": len(group), "win": sum(delta > 0 for delta in deltas),
                "tie": deltas.count(0), "loss": sum(delta < 0 for delta in deltas),
                "net_placed": sum(deltas),
                "triggered_orders": sum(bool(v["triggers"]) for v in variants),
                "triggers": dict(triggers), "decision_steps": total, "multi_candidate_steps": multi,
                "trigger_rate_all": triggers.total() / total if total else 0,
                "trigger_rate_multi": triggers.total() / multi if multi else 0,
                "reference_v2": dict(ref_v2), "layer_v2": dict(variant_v2),
                "new_monitor_stops": sum(new_refusal(ref, variant) for ref, variant in zip(refs, variants)),
                "technical_stops": sum(row["technical_stop"] for row in group),
            }
    return summary


def qualifies(summary):
    """Require net positive in each size band under both fixed policies."""
    return all(
        groups["all"]["win"] - groups["all"]["loss"] >= 2
        and groups["all"]["orders"] == 12 and not groups["all"]["new_monitor_stops"]
        and not groups["all"]["technical_stops"]
        and all(groups[f"{lo}–{hi}"]["orders"] == 4
                and groups[f"{lo}–{hi}"]["win"] > groups[f"{lo}–{hi}"]["loss"]
                and groups[f"{lo}–{hi}"]["net_placed"] > 0 for lo, hi in BANDS)
        for groups in summary.values()
    )


def run(repo, *, progress=None):
    with offline_guard():
        hist = historical_near_ties(repo)
        stress, historical_suffixes, focus = [], [], None
        for cid, task, runtime, identity in development_tasks(repo):
            if cid == FOCUS:
                focus = bifurcation(repo, task, runtime, identity)
            historical_suffixes.extend(audit_changed_pool2_slots(hist, cid, task, runtime, identity))
            stress.extend(stress_order(cid, task, runtime, policy) for policy in layer.POLICIES)
            if progress:
                progress(cid)
        summary = summarize_stress(stress, "reference")
        incremental = summarize_stress(stress, "floor_only")
        require(focus is not None and len(stress) == 24, "Incomplete E3p denominator")
        historical_refusals = sum(new_refusal(row["reference"], row["stabilizer"]) for row in historical_suffixes)
        changed_slots = {row["slot"] for archive in hist.values() for row in archive["rows"] if row["changed"]}
        assessed_slots = {row["slot"] for row in historical_suffixes}
        proceed = (qualifies(summary) and qualifies(incremental)
                   and assessed_slots == changed_slots and not historical_refusals)
        return {"exposure": "EXPOSED_EXPLORATION", "base_commit": "c91bb71db",
                "isolation": {"model_api_calls": 0, "network_requests": 0, "credential_reads": 0,
                              "pool1_manifest_opens": 0, "pool1_order_decodes": 0,
                              "pool1_candidate_enumerations": 0, "pool1_replays": 0},
                "decision": "GO_POOL2_MINIMAL_VALIDATION" if proceed else "PIVOT_TO_WRAP_UP",
                "next_pool2_minimal_budget": {"max_sends": 28, "max_retries": 0, "design":
                    "E3o 00100555 D0002 common saved prefix, one baseline/variant pair; 14 remaining items per arm, "
                    "stop both arms at the aggregate cap or any provider/monitor failure"} if proceed else None,
                "bifurcation": focus, "stress_summary": summary, "stress_vs_floor_only": incremental,
                "stress_orders": stress, "historical_m0": hist, "historical_changed_suffixes": historical_suffixes,
                "historical_changed_slots_not_replayed": sorted(changed_slots - assessed_slots),
                "historical_new_monitor_stops": historical_refusals}


def main(argv=None):
    from .packaging_tier_e_e3p_report import render
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=Path.cwd())
    args = parser.parse_args(argv)
    metrics = run(args.repo, progress=lambda cid: print(f"Completed pool 2 order {cid}", file=sys.stderr, flush=True))
    output = args.repo / OUTPUT
    output.mkdir(parents=True, exist_ok=True)
    (output / "metrics.json").write_text(json.dumps(metrics, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
                                         encoding="utf-8")
    (output / "diagnosis.md").write_text(render(metrics), encoding="utf-8")
    print(metrics["decision"])


if __name__ == "__main__":
    main()

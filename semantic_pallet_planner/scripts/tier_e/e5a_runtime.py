"""Shared monitored episode execution and exact local continuation cache."""
from pathlib import Path
from math import prod

from semantic_pallet_planner.evaluation.geometry_oracle import bounds
from semantic_pallet_planner.jev_select import episode, selector
from semantic_pallet_planner.jev_select.config import generator_config_for
from semantic_pallet_planner.jev_select.contracts import digest
from semantic_pallet_planner.jev_select.stability.monitor import load_monitor_config
from semantic_pallet_planner.jev_select.tier_e.m5_policy import M5Policy, TWO
from semantic_pallet_planner.jev_select.tier_e.datasets import build_bedbpp_packaging_task, file_sha256
from semantic_pallet_planner.jev_select.tier_p.manifest import screen

from semantic_pallet_planner.jev_select.ebank.pool_train import PoolBoundary, read, require

ROOT = Path("semantic_pallet_planner/outputs")
OUT = ROOT / "EXP_TIER_E_20261213_E5A_EBANK_V2_OFFLINE"
E4E = ROOT / "EXP_TIER_E_20261213_E4E_M5_PROD_AND_R22_OFFLINE/metrics.json"
E4E_SHA = "9b685bf8cfbe940dd428e24c1eea0c4aad735349ce7b268d37d9cf0684138ceb"
METHOD = "local_geometry_test_double"
STUDENT, TEACHER = "local_geometry", TWO


def archived_e4e():
    require(file_sha256(E4E) == E4E_SHA, "E4e archive changed")
    return read(E4E)


def task_inputs(repo, manifest, scope, cid, frozen, boundary):
    raw = boundary.decode(cid)
    row = boundary.entries[cid]
    require(boundary.opens == 1 and boundary.decoded == [cid], "Unexpected corpus access")
    if scope == "train":
        row = row | {"static_necessary_conditions": screen(raw, manifest["container"])}
    task = build_bedbpp_packaging_task(repo, row, raw, partition=scope,
                                    task_prefix="E5A_TRAIN_" if scope == "train" else "E3H_DEV_")
    sha = digest(task)
    if scope == "dev":
        require(sha == frozen["task_digests"][cid], "Pool-2 task changed")
    config = load_monitor_config(data_identity=digest(manifest), task_digest=sha, enabled=True)
    monitor = config["stability_monitor"]
    require(monitor["algorithm"] == frozen["monitor"]
            and monitor["algorithm_identity"] == frozen["monitor_identity"]
            and generator_config_for(config) == frozen["generator"]
            and config["display_order_seed"] == frozen["display_seed"]
            and config["per_object_top_k"] == frozen["candidate_limit_per_box"]
            and task["buffer_capacity"] == frozen["buffer_capacity"], "Frozen runtime differs")
    return task, config


class Choice:
    def __init__(self, fn):
        self.fn = fn

    def select(self, context, *, decision_id):
        label = self.fn(context, decision_id)
        return selector.result(context, status="selected", source="test_double", label=label)


def play(task, config, choice, *, resume=None, hook=None):
    result = episode.run_episode(task, choice, config, method=METHOD, job_id=task["task_id"],
                                 resume=resume, hook=hook)
    require(result["checkpoint"]["phase"] == "TERMINATED", "Episode did not terminate")
    return result


def decisions(run):
    return [event for event in run["events"] if event.get("decision_id")]


def compact_step(event):
    monitor, selection = event["monitor"], event["selection"]
    if selection and selection["status"] in {"selected", "singleton"}:
        require(monitor and monitor["status"] in {"STABLE", "UNSTABLE", "UNASSESSABLE", "ERROR"}
                and not selection.get("network_attempted"), "Invalid offline monitoring")
        if monitor["status"] != "STABLE":
            require(event["action"] is None and event["before"] == event["after"], "Refusal committed")
    return {"decision_id": event["decision_id"], "route": event["route"],
            "label": selection["selected_display_id"] if selection else None,
            "candidate_id": selection["selected_candidate_id"] if selection else None,
            "pool_digest": (event["bundle"] or {}).get("selectable_digest"),
            "monitor": monitor["status"] if monitor else None,
            "monitor_reason": monitor.get("reason_code", (monitor.get("result") or {}).get("reason_code"))
            if monitor else None, "monitor_detail": monitor if monitor and monitor["status"] != "STABLE" else None,
            "committed": event["action"] is not None, "action": event["action"], "error": event["error"]}


def outcome(run, start=0):
    state, summary = run["final_state"], run["summary"] or {}
    placed = state["placed_items"]
    container = state["container"]
    faces = [bounds(box) for box in placed]
    volume = sum(prod(box["oriented_size_mm"]) for box in placed)
    envelope = prod(max(box[axis + 1] for box in faces) - min(box[axis] for box in faces)
                    for axis in (0, 2, 4)) if faces else None
    fields = ("planned_items", "placed_item_ratio", "placed_volume_ratio", "placed_mass_ratio",
              "placed_mass_kg", "planned_mass_kg", "max_height_mm", "completed", "monitor_statistics", "cost")
    metrics = {key: summary.get(key) for key in fields}
    metrics.update(placed_volume_mm3=volume, fixed_container_utilization=volume /
                   prod(container[key] for key in ("length_mm", "width_mm", "max_height_mm")),
                   envelope_utilization=volume / envelope if envelope else None)
    return {"placed_items": len(run["final_state"]["placed_items"]), "stop": run["checkpoint"]["reason"],
            "metrics": metrics, "steps": [compact_step(e) for e in decisions(run) if ordinal(e["decision_id"]) >= start]}


def ordinal(decision_id):
    return int(decision_id.rsplit("_D", 1)[1])


def start_key(event):
    context = event["context"]
    return digest([event["decision_id"], event["before"], event["bundle"]["selectable_digest"],
                   context["display_mapping"], context["model_state"], context["criteria"]])


class Continuations:
    def __init__(self, task, config):
        self.task, self.config = task, config
        self.generator = generator_config_for(config)
        self.teacher = M5Policy(TWO, self.generator)
        self.labels = {}
        self.outcomes = {}
        self.reused = self.executed = 0

    def label(self, policy, context):
        if policy == STUDENT:
            return selector.baseline_label(context, "shared_geometry")
        data = context.data
        key = digest([data["model_state"], data["criteria"]])
        if key not in self.labels:
            self.labels[key] = self.teacher.choose(data["model_state"], data["criteria"])
        return self.labels[key]

    def record(self, run, policy, start):
        final = outcome(run, start)
        for index, event in enumerate(e for e in decisions(run) if ordinal(e["decision_id"]) >= start):
            if event["route"] != "CHOICE_REQUIRED" or not event["selection"]:
                continue
            # After the optional forced first step, every cached root is native to policy.
            label = event["selection"]["selected_display_id"]
            key = start_key(event), label, policy
            self.outcomes[key] = final | {"steps": final["steps"][index:]}
        return final

    def baseline(self, policy):
        latest = None
        ready = {}

        def hook(phase, event):
            nonlocal latest
            if phase == "after_checkpoint":
                latest = event
            elif phase == "decision_ready" and event["route"] == "CHOICE_REQUIRED":
                require(latest is not None and latest["state"] == event["before"], "Prefix missing")
                ready[start_key(event)] = latest

        run = play(self.task, self.config, Choice(lambda c, _: self.label(policy, c)), hook=hook)
        return self.record(run, policy, 0), run, ready

    def branch(self, event, checkpoint, label, policy):
        key = start_key(event), label, policy
        if key in self.outcomes:
            self.reused += 1
            return self.outcomes[key]
        target = event["decision_id"]

        def hook(phase, current):
            if phase == "decision_ready" and current["decision_id"] == target:
                require(start_key(current) == key[0], "Fork root binding changed")

        choice = Choice(lambda c, did: label if did == target else self.label(policy, c))
        run = play(self.task, self.config, choice, resume=checkpoint, hook=hook)
        self.executed += 1
        final = self.record(run, policy, ordinal(target))
        require(final["steps"] and final["steps"][0]["label"] == label, "Fork was not executed")
        return final

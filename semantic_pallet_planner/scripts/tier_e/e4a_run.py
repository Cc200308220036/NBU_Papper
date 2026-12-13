"""Run E4a from the repository root with the NBU interpreter and an empty environment."""
from __future__ import annotations

from collections import Counter
from contextlib import contextmanager
import math
import os
from pathlib import Path
import sys
from time import process_time

from semantic_pallet_planner.evaluation.geometry_oracle import bounds
from semantic_pallet_planner.evaluation.state import state_metrics
from semantic_pallet_planner.jev_select import episode, selector
from semantic_pallet_planner.o4.extensions.e2.candidates import _cached_generation
from semantic_pallet_planner.jev_select.config import generator_config_for
from semantic_pallet_planner.jev_select.contracts import digest
from semantic_pallet_planner.jev_select.stability.monitor import load_monitor_config
from semantic_pallet_planner.jev_select.tier_e import (
    LocalBaselineSelector, POOL2_MANIFEST_REL, RAW_BEDBPP_REL, build_bedbpp_packaging_task,
    decode_authorized_bedbpp_order, file_sha256, load_pool_manifest, pool1_isolation_guard,
    read_git_head, write_json, write_text,
)

from e4a_diagnostics import baseline_diagnostic
from e4a_policy import DECK_WEIGHT, LOAD_WEIGHT, SUCCESSOR_WEIGHT, PublicPolicy
from e4a_report import aggregate, summary, timing

POOL_SHA = "cd820c624f38ba53f43ad11ea9bc2d4b686a8aa157f1080f746cd5afa6ca0f0f"
OUTPUT = Path("semantic_pallet_planner/outputs/EXP_TIER_E_20261213_E4A_M5_BUFFER_LOOKAHEAD_OFFLINE")
BANDS = ((14, 20), (21, 30), (31, 40))
BASE = "local_geometry"
LOAD = "M5a_LoadAware_1Step"
GEOM = "M5b_BufferLookahead_Geom"
BOTH = "M5c_BufferLookahead_LoadAware"
PRIMARY_CPU_P95_MS = 1000
ORDER_SELECTION_CPU_S = 30
WIDTHS = (6, 12)
SOURCE_FILES = (
    Path(__file__),
    Path(__file__).with_name("e4a_policy.py"),
    Path(__file__).with_name("e4a_diagnostics.py"),
    Path(__file__).with_name("e4a_report.py"),
)


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def band(items):
    return next(f"{lo}–{hi}" for lo, hi in BANDS if lo <= items <= hi)


class DataBoundary:
    """Allow the shared raw reader only during one sealed Pool-2 decode."""

    def __init__(self, repo):
        self.raw = (repo / RAW_BEDBPP_REL).resolve()
        self.active = False
        self.decoding = False
        self.raw_opens = 0
        self.blocked = 0
        self.decoded = []

    @contextmanager
    def protect(self):
        sys.addaudithook(self.audit)
        self.active = True
        try:
            yield
        finally:
            self.active = False

    def audit(self, event, args):
        if not self.active or event not in ("open", "os.listdir", "os.scandir") or not args:
            return
        if not isinstance(args[0], (str, bytes, os.PathLike)):
            return
        path = Path(os.fsdecode(args[0]))
        paths = (path, path.resolve())
        if any(
            "p1_holdout" in part.lower() or part.lower().startswith("tier_p_12_manifest")
            for p in paths for part in p.parts
        ):
            self.blocked += 1
            raise PermissionError("E4a blocked Tier-P holdout access")
        if paths[1] == self.raw:
            if event != "open" or not self.decoding:
                self.blocked += 1
                raise PermissionError("E4a raw reads require an authorized Pool-2 record")
            self.raw_opens += 1

    def decode(self, cid, entries):
        require(cid in entries and entries[cid]["representative_raw_key"] == cid,
                "Record outside sealed Pool-2 keys")
        self.decoding = True
        try:
            order = decode_authorized_bedbpp_order(self.raw, entries[cid], allowed_keys=entries.keys())
        finally:
            self.decoding = False
        self.decoded.append(cid)
        return order


def tasks(repo, boundary):
    manifest, entries = load_pool_manifest(repo, expected_sha256=POOL_SHA)
    require(Counter(band(row["items"]) for row in entries.values()) ==
            {band(lo): 4 for lo, _ in BANDS}, "Pool-2 denominator changed")
    identity = digest(manifest)
    for cid, entry in sorted(entries.items()):
        order = boundary.decode(cid, entries)
        task = build_bedbpp_packaging_task(repo, entry, order)
        require(len(task["items"]) == entry["items"], "Pool-2 order count changed")
        config = load_monitor_config(data_identity=identity, task_digest=digest(task), enabled=True)
        require(config["per_object_top_k"] == 16 and config["display_order_seed"] == 20261102
                and config["stability_monitor"]["algorithm"] == "pct_contact_network_v2",
                "Frozen candidate display or monitoring changed")
        yield cid, task, config


class TimedChoice:
    def __init__(self, baseline=None, policy=None):
        self.baseline = baseline
        self.policy = policy
        self.samples = {}

    def select(self, context, *, decision_id):
        started = process_time()
        if self.policy is None:
            selection = self.baseline.select(context, decision_id=decision_id)
        else:
            label = self.policy.choose(context.data["model_state"], context.data["criteria"])
            selection = selector.result(context, status="selected", source="test_double", label=label)
        self.samples[decision_id] = (process_time() - started) * 1000
        return selection


def run_arm(cid, task, config, arm, policy=None):
    _cached_generation.cache_clear()
    choice = TimedChoice(baseline=LocalBaselineSelector(arm) if policy is None else None, policy=policy)
    started = process_time()
    result = episode.run_episode(task, choice, config, job_id=task["task_id"],
                                 method="local_geometry_test_double")
    cpu_s = process_time() - started
    events = [event for event in result["events"] if event.get("decision_id")]
    checkpoint = result["checkpoint"]
    require(checkpoint["phase"] == "TERMINATED", "Episode did not reach a terminal state")
    statuses = Counter()
    samples = []
    steps = []
    for event in events:
        monitor = event["monitor"]
        selected = event["selection"]
        if selected:
            require(monitor is not None and monitor["status"] in {"STABLE", "UNSTABLE", "UNASSESSABLE", "ERROR"},
                    "Selected episode action lacks a v2 result")
            statuses[monitor["status"]] += 1
            require(selected.get("network_attempted", False) is False, "Local selector attempted network")
            if monitor["status"] != "STABLE":
                require(event is events[-1] and event["action"] is None and event["before"] == event["after"],
                        "Monitor refusal must terminate without a commit")
        if event["decision_id"] in choice.samples:
            samples.append(choice.samples[event["decision_id"]])
        elif event["route"] == "SINGLETON_BYPASS" and selected:
            samples.append(0.0)
        steps.append({
            "route": event["route"],
            "label": selected["selected_display_id"] if selected else None,
            "pool_digest": (event["bundle"] or {}).get("selectable_digest"),
            "monitor": monitor["status"] if monitor else None,
            "error": event["error"],
        })
    placed = result["final_state"]["placed_items"]
    volume = sum(math.prod(obj["oriented_size_mm"]) for obj in placed)
    planned = sum(math.prod(obj["dimensions_mm"].values()) for obj in task["items"])
    physical = state_metrics(task["container"], placed)
    boxes = [bounds(obj) for obj in placed]
    envelope = ((max(b[1] for b in boxes) - min(b[0] for b in boxes))
                * (max(b[3] for b in boxes) - min(b[2] for b in boxes))
                * physical["max_height_mm"]) if boxes else 0
    return {
        "cid": cid, "arm": arm, "band": band(len(task["items"])), "planned_items": len(task["items"]),
        "placed_items": len(placed), "placed_volume_ratio": volume / planned,
        "fixed_container_utilization": physical["volume_utilization"],
        "envelope_utilization": volume / envelope if envelope else None,
        "height_mm": physical["max_height_mm"], "stop": checkpoint["reason"],
        "monitor": dict(statuses), "timing": timing(samples), "cpu_samples_ms": samples,
        "choice_cpu_ms": list(choice.samples.values()),
        "episode_cpu_s": cpu_s, "steps": steps,
    }, events


def make_policy(arm, config, top_k):
    return PublicPolicy(config, depth=1 if arm == LOAD else 2, load_aware=arm != GEOM, top_k=top_k)


def collect_baselines(repo, boundary):
    inputs, rows, diagnostics, probes = [], [], {}, []
    for cid, task, config in tasks(repo, boundary):
        print(f"baseline {cid}", flush=True)
        inputs.append((cid, task, config))
        row, events = run_arm(cid, task, config, BASE)
        rows.append(row)
        generator_config = generator_config_for(config)
        diagnostics[cid] = baseline_diagnostic(events, generator_config)
        choices = [event["context"] for event in events if event["route"] == "CHOICE_REQUIRED"]
        if choices:
            for index in sorted({0, len(choices) // 2, len(choices) - 1}):
                probes.append((cid, index, choices[index], generator_config))
    return inputs, rows, diagnostics, probes


def profile(probes):
    rows = []
    for cid, index, context, config in probes:
        for k in WIDTHS:
            _cached_generation.cache_clear()
            policy = make_policy(BOTH, config, k)
            started = process_time()
            label = policy.choose(context["model_state"], context["criteria"])
            rows.append({"cid": cid, "choice_index": index, "k": k, "label": label,
                         "cpu_ms": (process_time() - started) * 1000})
    summaries = {k: timing([row["cpu_ms"] for row in rows if row["k"] == k]) for k in WIDTHS}
    # Select the wider width only when its isolated CPU estimate fits the predeclared limit.
    selected = max((k for k in WIDTHS if summaries[k]["p95_ms"] <= PRIMARY_CPU_P95_MS), default=min(WIDTHS))
    return rows, summaries, selected


def run_matrix(repo, boundary):
    inputs, rows, diagnostics, probes = collect_baselines(repo, boundary)
    print(f"profiling {len(probes)} paired states", flush=True)
    profile_rows, profile_summary, selected_k = profile(probes)
    other_k = next(k for k in WIDTHS if k != selected_k)
    sensitivity = all(
        stats["p95_ms"] <= PRIMARY_CPU_P95_MS and stats["max_ms"] * max(len(t["items"]) for _, t, _ in inputs)
        <= ORDER_SELECTION_CPU_S * 1000 for stats in profile_summary.values()
    )
    print(f"primary K={selected_k}, sensitivity K={other_k if sensitivity else None}", flush=True)
    for cid, task, config in inputs:
        gen = generator_config_for(config)
        for arm in ("local_first", LOAD, GEOM, BOTH):
            print(f"{arm} {cid}", flush=True)
            policy = None if arm == "local_first" else make_policy(arm, gen, selected_k)
            rows.append(run_arm(cid, task, config, arm, policy)[0])
        if sensitivity:
            for arm in (GEOM, BOTH):
                print(f"{arm} K={other_k} {cid}", flush=True)
                policy = make_policy(arm, gen, other_k)
                rows.append(run_arm(cid, task, config, f"{arm}_K{other_k}", policy)[0])
    primary = [BASE, "local_first", LOAD, GEOM, BOTH]
    require(all(sum(row["arm"] == arm for row in rows) == 12 for arm in primary), "Incomplete matrix")
    return {
        "scope": "EXPOSED_EXPLORATION", "rows": rows, "primary_arms": primary, "diagnostics": diagnostics,
        "profile": {"samples": profile_rows, "by_k": profile_summary, "primary_k": selected_k,
                    "sensitivity_k": other_k if sensitivity else None},
        "thresholds": {"p95_ms": PRIMARY_CPU_P95_MS, "order_selection_cpu_s": ORDER_SELECTION_CPU_S,
                       "positive_bands": 2, "new_monitor_refusal_orders": 0},
        "policy_weights": {"load": LOAD_WEIGHT, "deck": DECK_WEIGHT, "successor_geometry": SUCCESSOR_WEIGHT},
        "run_config": {"episode": "jev_packaging_monitored_v5", "pool_manifest": str(POOL2_MANIFEST_REL),
                       "pool_sha256": POOL_SHA, "candidate_limit_per_box": 16, "display_seed": 20261102,
                       "monitor": "pct_contact_network_v2", "buffer_capacity": 3, "remote_budget": 0,
                       "generator": generator_config_for(inputs[0][2]),
                       "monitor_identity": inputs[0][2]["stability_monitor"]["algorithm_identity"],
                       "python_version": sys.version.split()[0],
                       "numpy_version": inputs[0][2]["stability_monitor"]["execution_environment"]["numpy"],
                       "task_digests": {cid: digest(task) for cid, task, _ in inputs}},
    }


def main():
    repo = Path.cwd()
    base = read_git_head(repo)
    boundary = DataBoundary(repo)
    with boundary.protect(), pool1_isolation_guard() as guard:
        metrics = run_matrix(repo, boundary)
        require(boundary.raw_opens == len(boundary.decoded) == len(set(boundary.decoded)) == 12,
                "Raw access did not match the sealed 12-order denominator")
        audit = dict(guard)
        audit["blocked_sensitive_file"] = audit.pop("blocked_credentials")
        metrics.update(base_git_head=base, source_sha256={p.name: file_sha256(p) for p in SOURCE_FILES},
                       isolation=audit | {"blocked_data_access": boundary.blocked,
                                                "pool2_raw_opens": boundary.raw_opens,
                                                "pool2_decoded_keys": boundary.decoded},
                       model_api_calls=0, retries=0)
        require(not any(guard.values()) and not boundary.blocked, "Unexpected guarded access attempt")
        metrics["aggregates"], metrics["go"] = aggregate(metrics)
        write_json(repo / OUTPUT / "metrics.json", metrics)
        write_text(repo / OUTPUT / "summary.md", summary(metrics))


if __name__ == "__main__":
    main()

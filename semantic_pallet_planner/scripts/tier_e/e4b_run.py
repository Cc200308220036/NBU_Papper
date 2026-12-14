"""Run the E4b Pool-2 ablations with the NBU interpreter and empty environment."""
from collections import Counter
from math import prod
from pathlib import Path
import sys
from time import process_time

from semantic_pallet_planner.evaluation.geometry_oracle import bounds
from semantic_pallet_planner.evaluation.state import state_metrics
from semantic_pallet_planner.jev_select import episode, selector
from semantic_pallet_planner.jev_select.config import generator_config_for
from semantic_pallet_planner.jev_select.tier_e import (
    file_sha256, pool1_isolation_guard, read_git_head, write_json, write_text,
)
from semantic_pallet_planner.o4.extensions.e2.candidates import _cached_generation

from e4b_data import BASELINE_SHA, POOL_SHA, PoolBoundary, band, baseline_archive, inputs, require
from e4b_lookahead import POSES_PER_BOX, VALID_PER_BOX
from e4b_policy import ARMS, ROOTS_PER_BOX, WEIGHTS, PRESSURE_RATIO, Policy
from e4b_report import aggregate, render, timing

OUTPUT = Path("semantic_pallet_planner/outputs/EXP_TIER_E_20261213_E4B_M5_DECOUPLED_CRITIC_OFFLINE")


class PublicSelector:
    def __init__(self, policy):
        self.policy = policy
        self.choices = {}

    def select(self, context, *, decision_id):
        started = process_time()
        label = self.policy.choose(context.data["model_state"], context.data["criteria"])
        result = selector.result(context, status="selected", source="test_double", label=label)
        self.choices[decision_id] = ((process_time() - started) * 1000, self.policy.audit)
        return result


def extract_steps(events, choices):
    statuses = Counter()
    steps = []
    for event in events:
        monitor = event["monitor"]
        selected = event["selection"]
        if selected:
            require(monitor and monitor["status"] in {"STABLE", "UNSTABLE", "UNASSESSABLE", "ERROR"}
                    and not selected.get("network_attempted"), "Missing independent offline result")
            statuses[monitor["status"]] += 1
            if monitor["status"] != "STABLE":
                require(event is events[-1] and event["action"] is None and event["before"] == event["after"],
                        "Monitor refusal must terminate without a commit")
        sample = choices.get(event["decision_id"])
        steps.append({
            "route": event["route"], "label": selected["selected_display_id"] if selected else None,
            "pool_digest": (event["bundle"] or {}).get("selectable_digest"),
            "monitor": monitor["status"] if monitor else None,
            "committed": event["action"] is not None, "error": event["error"],
            "choice_cpu_ms": sample[0] if sample else None,
            "selection_audit": sample[1] if sample else None,
        })
    return statuses, steps


def run_arm(cid, task, config, policy):
    choice = PublicSelector(policy)
    started = process_time()
    result = episode.run_episode(task, choice, config, job_id=task["task_id"], method="local_geometry_test_double")
    duration = process_time() - started
    checkpoint = result["checkpoint"]
    require(checkpoint["phase"] == "TERMINATED", "Episode did not reach a terminal state")
    events = [event for event in result["events"] if event.get("decision_id")]
    statuses, steps = extract_steps(events, choice.choices)
    placed = result["final_state"]["placed_items"]
    physical = state_metrics(task["container"], placed)
    volume = sum(prod(obj["oriented_size_mm"]) for obj in placed)
    planned = sum(prod(obj["dimensions_mm"].values()) for obj in task["items"])
    mass = sum(obj["mass_kg"] for obj in task["items"])
    boxes = [bounds(obj) for obj in placed]
    envelope = ((max(b[1] for b in boxes) - min(b[0] for b in boxes))
                * (max(b[3] for b in boxes) - min(b[2] for b in boxes))
                * physical["max_height_mm"]) if boxes else 0
    samples = [x[0] for x in choice.choices.values()]
    return {
        "cid": cid, "arm": policy.arm, "band": band(len(task["items"])), "planned_items": len(task["items"]),
        "placed_items": len(placed), "placed_volume_ratio": volume / planned,
        "placed_mass_ratio": physical["total_mass_kg"] / mass if mass else None,
        "fixed_container_utilization": physical["volume_utilization"],
        "envelope_utilization": volume / envelope if envelope else None,
        "height_mm": physical["max_height_mm"], "stop": checkpoint["reason"],
        "monitor": dict(statuses), "choice_cpu_ms": samples, "timing": timing(samples),
        "episode_cpu_s": duration, "steps": steps, "timing_origin": "E4b measured",
    }


def run_matrix(repo, head, boundary):
    baselines, previous_config = baseline_archive(repo, head)
    rows = list(baselines.values())
    for cid, task, config in inputs(repo, boundary, previous_config, baselines):
        generator = generator_config_for(config)
        require(generator == previous_config["generator"], "Generator differs from the archive")
        _cached_generation.cache_clear()
        for arm in ARMS[1:]:
            row = run_arm(cid, task, config, Policy(arm, generator))
            rows.append(row)
            print(f"{cid} {arm}: {row['placed_items']}, CPU P95 {row['timing']['p95_ms']}", flush=True)
    require(len({(r["cid"], r["arm"]) for r in rows}) == len(rows) == 48, "Incomplete matrix")
    return rows, previous_config


def main():
    repo = Path.cwd()
    head = read_git_head(repo)
    with PoolBoundary(repo).protect() as boundary, pool1_isolation_guard() as guard:
        rows, config = run_matrix(repo, head, boundary)
        require(boundary.opens == len(boundary.decoded) == len(set(boundary.decoded)) == 12
                and not boundary.blocked and not any(guard.values()), "Unexpected access or denominator")
        audit = dict(guard)
        audit["blocked_sensitive_file"] = audit.pop("blocked_credentials")
        audit.update(pool2_raw_opens=boundary.opens, pool2_decoded_keys=boundary.decoded,
                     blocked_data_access=boundary.blocked)
        metrics = {
            "scope": "EXPOSED_EXPLORATION", "base_git_head": head,
            "source_sha256": {p.name: file_sha256(p) for p in Path(__file__).parent.glob("e4b_*.py")},
            "baseline_sha256": BASELINE_SHA, "pool_sha256": POOL_SHA, "config": config,
            "isolation": audit, "model_api_calls": 0, "python_version": sys.version.split()[0],
            "weights": WEIGHTS, "pressure_threshold": PRESSURE_RATIO,
            "probe_limits": {"roots_per_box": ROOTS_PER_BOX, "poses_per_box": POSES_PER_BOX,
                             "valid_per_box": VALID_PER_BOX},
            "rows": rows,
        }
        metrics["aggregates"], metrics["go"] = aggregate(metrics)
        summary = render(metrics)
        write_json(repo / OUTPUT / "metrics.json", metrics)
        write_text(repo / OUTPUT / "summary.md", summary)


if __name__ == "__main__":
    main()

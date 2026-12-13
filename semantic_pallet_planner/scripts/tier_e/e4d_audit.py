"""Read-only verification of eight archived E4c terminal selections."""
from collections import Counter
import json
from pathlib import Path

from semantic_pallet_planner.evaluation.geometry_oracle import TOL, bounds
from semantic_pallet_planner.jev_select.tier_e import file_sha256

from e4b_data import require
from e4c_audit import MONITOR_STOP, replay_target
from e4c_policy import ONE as E4C_ONE, TWO as E4C_TWO
from e4d_policy import obstructs, overlap_area

ARCHIVE = Path("semantic_pallet_planner/outputs/EXP_TIER_E_20261213_E4C_M5_SUPPORT_ROBUST_OFFLINE/metrics.json")
ARCHIVE_SHA = "6ee6fc225d1b13f5152d66b3267d82d70bb7069d66d5feb6d8bfdfccb78f0a0e"


def targets(repo, frozen):
    path = repo / ARCHIVE
    require(file_sha256(path) == ARCHIVE_SHA, "E4c archive changed")
    metrics = json.loads(path.read_text(encoding="utf-8"))
    require(metrics["config"] == frozen, "E4c and baseline inputs differ")
    rows = [r for r in metrics["rows"] if r["stop"] == MONITOR_STOP]
    require(Counter(r["arm"] for r in rows) == {E4C_ONE: 5, E4C_TWO: 3}, "Expected eight E4c stops")
    return rows, metrics["rules"]


def inspect(task, config, saved):
    event = replay_target(task, config, saved)
    context = event["context"]
    selected = event["selection"]["selected_display_id"]
    root = bounds(context["criteria"][selected])
    pieces = [(obj["object_id"], bounds(obj)) for obj in context["model_state"]["placed_objects"]]
    blockers = [
        {"object_id": key, "bounds_mm": other, "horizontal_overlap_mm2": overlap_area(root, other),
         "top_clearance_delta_mm": other[5] - root[4], "above_scoring_tolerance": obstructs(root, other)}
        for key, other in pieces if other[5] > root[4] and overlap_area(root, other) > 0
    ]
    monitor = event["monitor"]["result"]
    return {
        "cid": saved["cid"], "arm": saved["arm"], "step": len(saved["steps"]),
        "decision_id": event["decision_id"], "label": selected, "candidate_bounds_mm": root,
        "pool_digest": event["bundle"]["selectable_digest"], "candidate_pool_size": len(context["criteria"]),
        "public_blockers": blockers, "has_positive_overlap": bool(blockers),
        "occluded": any(b["above_scoring_tolerance"] for b in blockers),
        "highest_blocker_top_mm": max((b["bounds_mm"][5] for b in blockers), default=None),
        "monitor_reason": monitor["reason_code"], "monitor_height_delta_mm": monitor.get("height_delta_mm"),
        "tol": TOL,
    }

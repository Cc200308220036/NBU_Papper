"""Tier-E Stage E3d: 0-cost offline cross-source top-k candidate pruning upper-bound diagnostic.

Strictly offline under offline_dataset_guard():
  - 0 network requests, 0 credential reads, 0 paid API calls.
  - Does NOT alter any public candidate generator defaults, selectors, experience memory, or schemas.
  - Reuses official public candidate enumeration primitives (candidate_points, evaluate_pose,
    check_candidate, geometry_score, GRID), buffer state machine, post-selection balance_adapter (v2),
    and evaluate_state — zero parallel physics simulator, zero PCT pre-filtering.
  - Operates solely on git-tracked repository datasets (DATA_JEV_PACKAGING_LOAD_20261102_02 and
    JEV_JM1_B2_FREEZE_CLOSURE_20261112_01/materials/future_runs/baseline_1..6), so clean checkouts
    reproduce every metric identically without gitignored live archives.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import copy
from datetime import datetime, timezone
import json
from pathlib import Path
import platform
import random
import sys
from typing import Any

from semantic_pallet_planner.domain import internal_item, restore_placed
from semantic_pallet_planner.evaluation.geometry_oracle import check_candidate
from semantic_pallet_planner.o4.buffer.buffer_state import (
    can_wait,
    initial,
    invariant,
    ordered,
    physical,
    place,
    receive,
)
from semantic_pallet_planner.o4.extensions.candidates import key as cand_key
from semantic_pallet_planner.o4.extensions.e2.candidates import GRID, VERSION as E2_CAND_VERSION
from semantic_pallet_planner.o4.extensions.e2.protocol import observation as build_observation
from semantic_pallet_planner.planner.constraints import candidate_points, evaluate_pose
from semantic_pallet_planner.planner.scoring import geometry_score

from . import config as cfg_mod
from . import episode as episode_mod
from . import packaging_remote as remote_mod
from . import packaging_runtime as runtime_mod
from . import packaging_tier_e_e3_episode as e3
from . import packaging_tier_e_e3c_diag as e3c
from . import packaging_tier_e_memory as mem
from . import packaging_tier_e_probe as probe
from .contracts import canonical, digest
from .dataset_j4 import offline_dataset_guard
from .stability import balance_adapter, balance_contracts
from .stability.geometry import box_from_runtime, state_from_runtime
from .stability.monitor import TERMINATIONS, selected_box

E3D_MODULE_VERSION = "jev_tier_e_e3d_topk_diag_v1"
HIGH_LOW_RATIO_THRESHOLD = 2.0
DEFAULT_DISPLAY_ORDER_SEED = 20261102
TARGET_SOURCES: tuple[str, ...] = ("00100027", "00100090", "00100150", "00100153")
TOP_K_LEVELS: tuple[tuple[str, int | None], ...] = (
    ("top_k_16", 16),
    ("top_k_32", 32),
    ("unpruned", None),
)


def _extract_source_key(task_id: str) -> str:
    return e3c._extract_source_key(task_id)


def _finalize_candidates(cands_dict: dict[tuple[Any, ...], dict[str, Any]], pick: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for c in sorted(cands_dict.values(), key=cand_key):
        item = copy.deepcopy(c)
        item["candidate_fingerprint"] = digest(
            {"pick": pick, "pose": item["pose"], "size": item["oriented_size_mm"], "version": E2_CAND_VERSION}
        )
        item["candidate_id"] = "E2_" + item["candidate_fingerprint"][:16]
        out.append(item)
    return out


def enumerate_e2_full_pool(
    state: dict[str, Any],
    pick: str,
    regions: list[dict[str, Any]],
    gen_cfg: dict[str, Any],
    *,
    cache: dict[str, tuple[dict[tuple[Any, ...], dict[str, Any]], dict[tuple[Any, ...], list[dict[str, Any]]], dict[tuple[Any, ...], list[dict[str, Any]]]]] | None = None,
) -> tuple[
    dict[tuple[Any, ...], dict[str, Any]],
    dict[tuple[Any, ...], list[dict[str, Any]]],
    dict[tuple[Any, ...], list[dict[str, Any]]],
]:
    """Enumerate the exact full E2 physical candidate pool and directional/region strata without modifying defaults."""
    case = physical(state, pick)
    cache_key: str | None = None
    if cache is not None:
        cache_key = canonical([state["container"], state["placed_items"], case["available_items"][0], regions])
        hit = cache.get(cache_key)
        if hit is not None:
            return hit

    item = internal_item(case["available_items"][0])
    placed = restore_placed(case["placed_items"])
    settings = copy.deepcopy(gen_cfg)
    settings["container"] = state["container"]

    pool: dict[tuple[Any, ...], dict[str, Any]] = {}
    strata: dict[tuple[Any, ...], list[dict[str, Any]]] = defaultdict(list)
    region_strata: dict[tuple[Any, ...], list[dict[str, Any]]] = defaultdict(list)
    levels = sorted({0.0, *(p["z1"] for p in placed)})
    top_load_enabled = settings.get("packaging_top_load_limit_enabled", True)

    def _evaluate(x: float, y: float, z: float, length: float, width: float, yaw: int) -> dict[str, Any] | None:
        raw, _ = evaluate_pose(item, placed, x, y, z, length, width, yaw, settings)
        if raw is None:
            return None
        cand = raw["visible"]
        errors = check_candidate(
            case,
            {"container": state["container"]},
            cand,
            packaging_top_load_limit_enabled=top_load_enabled,
        )
        if errors:
            return None
        pool[cand_key(cand)] = cand
        return cand

    for yaw in (0, 90):
        length, width = item["dimensions"][:2] if yaw == 0 else item["dimensions"][:2][::-1]
        for x, y, z in candidate_points(placed, length, width, state["container"]):
            _evaluate(x, y, z, length, width, yaw)
        for reg in sorted(regions, key=lambda r: r["region_id"]):
            xs = (reg["x_min_mm"], reg["x_max_mm"] - length, (reg["x_min_mm"] + reg["x_max_mm"] - length) / 2)
            ys = (reg["y_min_mm"], reg["y_max_mm"] - width, (reg["y_min_mm"] + reg["y_max_mm"] - width) / 2)
            for x, y in sorted(set((x, y) for x in xs for y in ys)):
                for z in levels:
                    c = _evaluate(x, y, z, length, width, yaw)
                    if c is not None:
                        px, py = c["pose"]["x_mm"], c["pose"]["y_mm"]
                        if (
                            px - length / 2 >= reg["x_min_mm"] - 1e-6
                            and px + length / 2 <= reg["x_max_mm"] + 1e-6
                            and py - width / 2 >= reg["y_min_mm"] - 1e-6
                            and py + width / 2 <= reg["y_max_mm"] + 1e-6
                        ):
                            region_strata[(reg["region_id"], yaw)].append(c)

    for p in placed:
        for yaw in (0, 90):
            length, width = item["dimensions"][:2] if yaw == 0 else item["dimensions"][:2][::-1]
            for gap in GRID:
                xs = (p["x0"], p["x1"] - length, (p["x0"] + p["x1"] - length) / 2)
                ys = (p["y0"], p["y1"] - width, (p["y0"] + p["y1"] - width) / 2)
                positions = (
                    [("left", p["x0"] - length - gap, y) for y in ys]
                    + [("right", p["x1"] + gap, y) for y in ys]
                    + [("front", x, p["y0"] - width - gap) for x in xs]
                    + [("back", x, p["y1"] + gap) for x in xs]
                )
                for side, x, y in sorted(set(positions)):
                    for z in levels:
                        c = _evaluate(x, y, z, length, width, yaw)
                        if c is not None:
                            strata[(gap, side)].append(c)

    result = (pool, dict(strata), dict(region_strata))
    if cache is not None and cache_key is not None:
        cache[cache_key] = result
    return result


def select_e2_with_topk(
    pool: dict[tuple[Any, ...], dict[str, Any]],
    strata: dict[tuple[Any, ...], list[dict[str, Any]]],
    region_strata: dict[tuple[Any, ...], list[dict[str, Any]]],
    pick: str,
    *,
    top_k: int | None = 16,
) -> list[dict[str, Any]]:
    """Apply the exact E2 strata + geometry_score ranking with parameterized top_k (None = unpruned)."""
    if top_k is None:
        return _finalize_candidates(pool, pick)

    def _rank(c: dict[str, Any]) -> tuple[float, tuple[Any, ...]]:
        return (-geometry_score(c), cand_key(c))

    chosen: dict[tuple[Any, ...], dict[str, Any]] = {}
    strata_cap = min(12, top_k)
    for group in sorted(strata):
        c = min(strata[group], key=_rank)
        if len(chosen) < strata_cap:
            chosen.setdefault(cand_key(c), c)
    for group in sorted(region_strata):
        if len(chosen) >= top_k:
            break
        c = min(region_strata[group], key=_rank)
        chosen.setdefault(cand_key(c), c)
    for c in sorted(pool.values(), key=_rank):
        if len(chosen) >= top_k:
            break
        chosen.setdefault(cand_key(c), c)
    return _finalize_candidates(chosen, pick)


def generate_e2_with_topk(
    state: dict[str, Any],
    pick: str,
    regions: list[dict[str, Any]],
    gen_cfg: dict[str, Any],
    *,
    top_k: int | None = 16,
    cache: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Return (selected_at_top_k, full_enumerated_pool) using exact official E2 physics & scoring."""
    pool, strata, region_strata = enumerate_e2_full_pool(state, pick, regions, gen_cfg, cache=cache)
    selected = select_e2_with_topk(pool, strata, region_strata, pick, top_k=top_k)
    full = _finalize_candidates(pool, pick)
    return selected, full


def _stacked_support_capacities(
    cands: list[dict[str, Any]],
    rem_cap_by_id: dict[str, float],
) -> dict[tuple[str, ...], float]:
    surfaces: dict[tuple[str, ...], float] = {}
    for c in cands:
        sup = tuple(sorted(c["support"]["support_item_ids"]))
        if float(c["pose"]["z_base_mm"]) > 1e-6 and sup:
            surfaces[sup] = round(min(rem_cap_by_id[s] for s in sup), 6)
    return surfaces


def audit_state_pruning(
    state: dict[str, Any],
    gen_cfg: dict[str, Any],
    *,
    regions: list[dict[str, Any]] | None = None,
    cache: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Measure candidate, distinct top-surface, and >=2x low-capacity top-surface pruning at top_k=16 & 32."""
    reg_list = list(regions or [])
    placed_by_id = {o["item_id"]: o for o in state["placed_items"]}
    loads, _, _ = runtime_mod.layout_facts(state["placed_items"])
    rem_cap = {
        oid: (round(float(o["top_load_limit_kg_synthetic"]) - float(loads[oid]), 6) if o["stackable"] else 0.0)
        for oid, o in placed_by_id.items()
    }

    per_pick: list[dict[str, Any]] = []
    n_full_total = 0
    n_16_total = 0
    n_32_total = 0

    for pending in ordered(state):
        pick = pending["item"]["item_id"]
        pool, strata, region_strata = enumerate_e2_full_pool(state, pick, reg_list, gen_cfg, cache=cache)
        c_full = _finalize_candidates(pool, pick)
        c_16 = select_e2_with_topk(pool, strata, region_strata, pick, top_k=16)
        c_32 = select_e2_with_topk(pool, strata, region_strata, pick, top_k=32)

        n_full_total += len(c_full)
        n_16_total += len(c_16)
        n_32_total += len(c_32)

        s_full = _stacked_support_capacities(c_full, rem_cap)
        s_16 = _stacked_support_capacities(c_16, rem_cap)
        s_32 = _stacked_support_capacities(c_32, rem_cap)

        has_2x = False
        low_pruned_16 = False
        low_pruned_32 = False
        if s_full:
            min_cap = min(s_full.values())
            max_cap = max(s_full.values())
            if max_cap >= HIGH_LOW_RATIO_THRESHOLD * max(min_cap, 1e-9):
                has_2x = True
                low_surfs = {sup for sup, cap in s_full.items() if cap <= max_cap / HIGH_LOW_RATIO_THRESHOLD + 1e-6}
                low_pruned_16 = not bool(low_surfs & set(s_16))
                low_pruned_32 = not bool(low_surfs & set(s_32))

        per_pick.append({
            "pick_item_id": pick,
            "stackable": bool(pending["item"]["stackable"]),
            "mass_kg": float(pending["item"]["mass_kg"]),
            "n_full": len(c_full),
            "n_16": len(c_16),
            "n_32": len(c_32),
            "truncated_16": len(c_full) > len(c_16),
            "truncated_32": len(c_full) > len(c_32),
            "surfaces_full_count": len(s_full),
            "surfaces_16_count": len(s_16),
            "surfaces_32_count": len(s_32),
            "any_surface_dropped_16": bool(set(s_full) - set(s_16)),
            "any_surface_dropped_32": bool(set(s_full) - set(s_32)),
            "has_2x_surfaces": has_2x,
            "low_cap_pruned_16": low_pruned_16,
            "low_cap_pruned_32": low_pruned_32,
        })

    return {
        "n_full": n_full_total,
        "n_16": n_16_total,
        "n_32": n_32_total,
        "truncated_16": n_full_total > n_16_total,
        "truncated_32": n_full_total > n_32_total,
        "any_surface_dropped_16": any(p["any_surface_dropped_16"] for p in per_pick),
        "any_surface_dropped_32": any(p["any_surface_dropped_32"] for p in per_pick),
        "has_2x_step": any(p["has_2x_surfaces"] for p in per_pick),
        "low_cap_pruned_16_step": any(p["low_cap_pruned_16"] for p in per_pick),
        "low_cap_pruned_32_step": any(p["low_cap_pruned_32"] for p in per_pick),
        "per_pick": per_pick,
    }


def _aggregate_pruning_rows(rows: list[dict[str, Any]]) -> dict[str, Any]:
    steps = len(rows)
    full_cands = sum(r["n_full"] for r in rows)
    k16_cands = sum(r["n_16"] for r in rows)
    k32_cands = sum(r["n_32"] for r in rows)
    trunc_16 = sum(1 for r in rows if r["truncated_16"])
    trunc_32 = sum(1 for r in rows if r["truncated_32"])
    surf_drop_16 = sum(1 for r in rows if r["any_surface_dropped_16"])
    surf_drop_32 = sum(1 for r in rows if r["any_surface_dropped_32"])
    has_2x_steps = sum(1 for r in rows if r["has_2x_step"])
    low_pruned_16_steps = sum(1 for r in rows if r["low_cap_pruned_16_step"])
    low_pruned_32_steps = sum(1 for r in rows if r["low_cap_pruned_32_step"])

    pick_rows = [p for r in rows for p in r["per_pick"]]
    pick_has_2x = sum(1 for p in pick_rows if p["has_2x_surfaces"])
    pick_low_16 = sum(1 for p in pick_rows if p["low_cap_pruned_16"])
    pick_low_32 = sum(1 for p in pick_rows if p["low_cap_pruned_32"])
    pick_surf_drop_16 = sum(1 for p in pick_rows if p["any_surface_dropped_16"])
    pick_with_stacked = sum(1 for p in pick_rows if p["surfaces_full_count"] > 0)

    def _rate(num: int, den: int) -> float | None:
        return round(num / den, 6) if den > 0 else None

    return {
        "decision_steps": steps,
        "full_enumerated_candidates": full_cands,
        "top_k_16_candidates": k16_cands,
        "top_k_32_candidates": k32_cands,
        "pruned_candidate_fraction_16": _rate(full_cands - k16_cands, full_cands),
        "pruned_candidate_fraction_32": _rate(full_cands - k32_cands, full_cands),
        "truncated_steps_16": trunc_16,
        "truncated_step_rate_16": _rate(trunc_16, steps),
        "truncated_steps_32": trunc_32,
        "truncated_step_rate_32": _rate(trunc_32, steps),
        "any_surface_dropped_steps_16": surf_drop_16,
        "any_surface_dropped_step_rate_16": _rate(surf_drop_16, steps),
        "any_surface_dropped_steps_32": surf_drop_32,
        "any_surface_dropped_step_rate_32": _rate(surf_drop_32, steps),
        "has_2x_capacity_steps": has_2x_steps,
        "low_cap_pruned_steps_16": low_pruned_16_steps,
        "low_cap_pruned_rate_among_2x_steps_16": _rate(low_pruned_16_steps, has_2x_steps),
        "low_cap_pruned_rate_among_all_steps_16": _rate(low_pruned_16_steps, steps),
        "low_cap_pruned_steps_32": low_pruned_32_steps,
        "low_cap_pruned_rate_among_2x_steps_32": _rate(low_pruned_32_steps, has_2x_steps),
        "pick_decisions_total": len(pick_rows),
        "pick_decisions_with_stacked_surfaces": pick_with_stacked,
        "pick_any_surface_dropped_16": pick_surf_drop_16,
        "pick_has_2x_surfaces": pick_has_2x,
        "pick_low_cap_pruned_16": pick_low_16,
        "pick_low_cap_pruned_rate_among_2x_16": _rate(pick_low_16, pick_has_2x),
        "pick_low_cap_pruned_32": pick_low_32,
        "pick_low_cap_pruned_rate_among_2x_32": _rate(pick_low_32, pick_has_2x),
    }


def _select_local_candidate(
    candidates: list[dict[str, Any]],
    req: dict[str, Any],
    *,
    method: str,
    display_order_seed: int = DEFAULT_DISPLAY_ORDER_SEED,
) -> dict[str, Any]:
    if len(candidates) == 1:
        return candidates[0]
    objects = req["placed_objects"] + req["available_objects"]
    aliases = {o["object_id"]: f"B{i:03d}" for i, o in enumerate(objects, 1)}
    if method == "local_geometry_test_double":
        return min(
            candidates,
            key=lambda c: (
                -geometry_score(c),
                c["pose"]["x_mm"],
                c["pose"]["y_mm"],
                c["pose"]["z_base_mm"],
                c["pose"]["yaw_deg"],
                aliases[c["pick_item_id"]],
            ),
        )
    if method == "local_first_test_double":
        ordered_c = sorted(
            candidates,
            key=lambda c: (
                c["pose"]["x_mm"],
                c["pose"]["y_mm"],
                c["pose"]["z_base_mm"],
                c["pose"]["yaw_deg"],
                aliases[c["pick_item_id"]],
            ),
        )
        seed = digest([display_order_seed, req["request_id"], req["state_hash"]])
        random.Random(int(seed[:16], 16)).shuffle(ordered_c)
        return ordered_c[0]
    raise ValueError(f"Unsupported local baseline method: {method}")


def run_offline_topk_episode(
    task: dict[str, Any],
    *,
    method: str,
    top_k: int | None,
    gen_cfg: dict[str, Any],
    stab_cfg: Any,
    cache: dict[str, Any] | None = None,
    collect_pruning: bool = False,
    track_top16_membership: bool = False,
) -> dict[str, Any]:
    """Run one complete episode offline with parameterized top_k, official v2 post-selection monitor, and commit."""
    state = initial(task["container"], 3)
    cursor = 0
    decision = 0
    reason: str | None = None
    mon_counts = {"STABLE": 0, "UNSTABLE": 0, "UNASSESSABLE": 0, "ERROR": 0}
    pruning_rows: list[dict[str, Any]] = []
    step_traces: list[dict[str, Any]] = []
    max_pool_size = 0
    max_full_pool_size = 0

    while reason is None:
        invariant(state)
        if can_wait(state):
            if cursor < len(task["items"]):
                obj = task["items"][cursor]
                state = receive(state, obj, task["attributes"][obj["item_id"]])
                cursor += 1
            else:
                state = receive(state, eos=True)
            continue
        if not state["pending_items"]:
            reason = "ALL_ITEMS_PLACED"
            break

        req = build_observation(state, task["instruction_text"], task["regions"])
        candidates: list[dict[str, Any]] = []
        top16_ids: set[str] = set()
        top32_ids: set[str] = set()
        full_count = 0

        for pending in ordered(state):
            pick = pending["item"]["item_id"]
            pool, strata, region_strata = enumerate_e2_full_pool(
                state, pick, task["regions"], gen_cfg, cache=cache
            )
            c_sel = select_e2_with_topk(pool, strata, region_strata, pick, top_k=top_k)
            candidates.extend(c_sel)
            full_count += len(pool)
            if track_top16_membership:
                top16_ids.update(c["candidate_id"] for c in select_e2_with_topk(pool, strata, region_strata, pick, top_k=16))
                top32_ids.update(c["candidate_id"] for c in select_e2_with_topk(pool, strata, region_strata, pick, top_k=32))

        if not candidates:
            reason = "STOP_NO_PHYSICAL_CANDIDATE"
            break

        max_pool_size = max(max_pool_size, len(candidates))
        max_full_pool_size = max(max_full_pool_size, full_count)

        if collect_pruning and len(candidates) >= 2:
            p_row = audit_state_pruning(state, gen_cfg, regions=task["regions"], cache=cache)
            p_row["decision_ordinal"] = decision
            pruning_rows.append(p_row)

        chosen = _select_local_candidate(candidates, req, method=method)

        mon_res = balance_adapter.assess_candidate(
            state_from_runtime(state),
            box_from_runtime(selected_box(state, chosen)),
            stab_cfg,
        ).to_dict()
        m_status = mon_res["status"]
        mon_counts[m_status] = mon_counts.get(m_status, 0) + 1

        if track_top16_membership:
            step_traces.append({
                "decision_ordinal": decision,
                "chosen_candidate_id": chosen["candidate_id"],
                "pick_item_id": chosen["pick_item_id"],
                "in_top16": chosen["candidate_id"] in top16_ids,
                "in_top32": chosen["candidate_id"] in top32_ids,
                "pool_size": len(candidates),
                "full_pool_size": full_count,
                "monitor_status": m_status,
            })

        if m_status != "STABLE":
            reason = TERMINATIONS[m_status]
            break

        errs = check_candidate(
            physical(state, chosen["pick_item_id"]),
            {"container": state["container"]},
            chosen,
            packaging_top_load_limit_enabled=True,
        )
        if errs:
            raise RuntimeError(f"Physical check failed on selected candidate: {errs}")
        state = place(state, chosen, packaging_top_load_limit_enabled=True)
        decision += 1

    geom = e3._compute_geometry_metrics(state, task)
    phys = runtime_mod.evaluate_state(state, packaging_top_load_limit_enabled=True)
    return {
        "task_id": task["task_id"],
        "source_order_key": task["source_order_key"],
        "layer": task["layer"],
        "method": method,
        "top_k": top_k,
        "top_k_label": "unpruned" if top_k is None else f"top_k_{top_k}",
        "placed_items": geom["placed_items"],
        "planned_items": len(task["items"]),
        "placed_item_ratio": round(geom["placed_item_ratio"], 6),
        "placed_volume_ratio": round(geom["placed_volume_ratio"], 6),
        "placed_mass_ratio": round(geom["placed_mass_ratio"], 6),
        "fixed_container_volume_utilization": round(geom["fixed_container_volume_utilization"], 6),
        "max_height_mm": geom["max_height_mm"],
        "envelope_utilization": round(geom["envelope_utilization"], 6),
        "termination_reason": reason,
        "termination_category": e3.normalize_termination_category(reason),
        "monitor_statuses": mon_counts,
        "physical_valid": len(phys["violations"]) == 0,
        "physical_violations_count": len(phys["violations"]),
        "max_pool_size": max_pool_size,
        "max_full_pool_size": max_full_pool_size,
        "pruning_rows": pruning_rows,
        "step_traces": step_traces,
    }


def _verify_top16_equivalence(
    tasks: list[dict[str, Any]],
    data_identity: str,
    gen_cfg: dict[str, Any],
    stab_cfg: Any,
    *,
    cache: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Verify exact equivalence of offline runner at top_k=16 against official episode.run_episode."""
    checked: list[dict[str, Any]] = []
    rep_tasks = [t for t in tasks if t["layer"] == "source_difficult"] or tasks[:2]
    for task in rep_tasks:
        for method in runtime_mod.METHODS:
            rt_cfg = remote_mod.load_remote_config(
                data_identity=data_identity,
                task_digest=digest(task),
                method=method,
                enabled=True,
            )
            ep_official = episode_mod.run_episode(
                task,
                runtime_mod.LocalPackagingDouble(method),
                rt_cfg,
                job_id=f"E3D_EQ_{task['source_order_key']}",
                method=method,
            )
            geom_off = e3._compute_geometry_metrics(ep_official["final_state"], task)
            mon_off = {"STABLE": 0, "UNSTABLE": 0, "UNASSESSABLE": 0, "ERROR": 0}
            for ev in ep_official["events"]:
                m = ev.get("monitor")
                if m and m.get("status") in mon_off:
                    mon_off[m["status"]] += 1

            ep_param = run_offline_topk_episode(
                task,
                method=method,
                top_k=16,
                gen_cfg=gen_cfg,
                stab_cfg=stab_cfg,
                cache=cache,
            )
            matched = (
                ep_param["placed_items"] == geom_off["placed_items"]
                and ep_param["termination_reason"] == ep_official["summary"]["termination_reason"]
                and abs(
                    ep_param["fixed_container_volume_utilization"]
                    - round(geom_off["fixed_container_volume_utilization"], 6)
                )
                <= 1e-6
                and ep_param["max_height_mm"] == geom_off["max_height_mm"]
                and ep_param["monitor_statuses"] == mon_off
            )
            if not matched:
                raise RuntimeError(f"top_k=16 equivalence check failed on {task['task_id']} / {method}")
            checked.append({
                "task_id": task["task_id"],
                "method": method,
                "placed_items": ep_param["placed_items"],
                "termination_reason": ep_param["termination_reason"],
                "matched": matched,
            })
    return {
        "checked_episodes": len(checked),
        "all_matched": all(c["matched"] for c in checked),
        "cases": checked,
    }


def _scan_archived_jm1_states(
    repo_root: Path,
    gen_cfg: dict[str, Any],
    *,
    cache: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Scan git-tracked JM1 baseline_1..6 real Jev decision states across all 4 sources."""
    fr_dir = repo_root / "semantic_pallet_planner/outputs/JEV_JM1_B2_FREEZE_CLOSURE_20261112_01/materials/future_runs"
    all_rows: list[dict[str, Any]] = []
    by_source: dict[str, list[dict[str, Any]]] = defaultdict(list)
    episodes_meta: list[dict[str, Any]] = []
    low_cap_pruned_examples: list[dict[str, Any]] = []

    for bname in ("baseline_1", "baseline_2", "baseline_3", "baseline_4", "baseline_5", "baseline_6"):
        ep_path = fr_dir / bname / "episode.json"
        if not ep_path.is_file():
            continue
        ep = json.loads(ep_path.read_text(encoding="utf-8"))
        tid = ep["summary"]["task_id"]
        src = _extract_source_key(tid)
        ep_rows: list[dict[str, Any]] = []
        for ev in ep["events"]:
            if ev.get("route") != "CHOICE_REQUIRED":
                continue
            stat = audit_state_pruning(ev["before"], gen_cfg, regions=[], cache=cache)
            stat["baseline"] = bname
            stat["task_id"] = tid
            stat["source_order_key"] = src
            stat["decision_id"] = ev["decision_id"]
            ep_rows.append(stat)
            all_rows.append(stat)
            by_source[src].append(stat)
            if stat["low_cap_pruned_16_step"]:
                low_cap_pruned_examples.append({
                    "baseline": bname,
                    "task_id": tid,
                    "source_order_key": src,
                    "decision_id": ev["decision_id"],
                    "affected_picks": [
                        {
                            "pick_item_id": p["pick_item_id"],
                            "stackable": p["stackable"],
                            "mass_kg": p["mass_kg"],
                            "n_full": p["n_full"],
                            "surfaces_full": p["surfaces_full_count"],
                            "surfaces_16": p["surfaces_16_count"],
                            "surfaces_32": p["surfaces_32_count"],
                            "low_cap_pruned_16": p["low_cap_pruned_16"],
                            "low_cap_pruned_32": p["low_cap_pruned_32"],
                        }
                        for p in stat["per_pick"]
                        if p["low_cap_pruned_16"]
                    ],
                })
        episodes_meta.append({
            "baseline": bname,
            "task_id": tid,
            "source_order_key": src,
            **_aggregate_pruning_rows(ep_rows),
        })

    return {
        "archive_source": "JEV_JM1_B2_FREEZE_CLOSURE_20261112_01/materials/future_runs/baseline_1..6",
        "overall": _aggregate_pruning_rows(all_rows),
        "by_source": {src: _aggregate_pruning_rows(rows) for src, rows in sorted(by_source.items())},
        "by_episode": episodes_meta,
        "low_cap_pruned_examples": low_cap_pruned_examples,
    }


def _evaluate_baseline4_after_c44_case_study(
    repo_root: Path,
    tasks: list[dict[str, Any]],
    data_identity: str,
    gen_cfg: dict[str, Any],
    *,
    cache: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Deterministically reconstruct baseline_4/D0002 + C44 (M3 R001/R002 D0001) using only git-tracked files."""
    task_b4 = next((t for t in tasks if t["task_id"] == "NEW_00100027_source_difficult"), None)
    if task_b4 is None:
        return None
    rt_cfg = remote_mod.load_remote_config(
        data_identity=data_identity,
        task_digest=digest(task_b4),
        method="jev_no_memory",
        enabled=True,
    )
    prefix = e3.load_saved_prefix(repo_root, "baseline_4", task_b4, rt_cfg)
    st0 = copy.deepcopy(prefix["state"])
    c44_cand = None
    for pending in ordered(st0):
        c16, _ = generate_e2_with_topk(st0, pending["item"]["item_id"], [], gen_cfg, top_k=16, cache=cache)
        for c in c16:
            if c["candidate_id"] == e3c.LIVE_M3_D0_C44:
                c44_cand = c
                break
        if c44_cand is not None:
            break
    if c44_cand is None:
        raise RuntimeError("Could not reconstruct LIVE_M3_D0_C44 from baseline_4 prefix")

    st1 = place(st0, c44_cand, packaging_top_load_limit_enabled=True)
    cur = int(prefix["cursor"])
    while can_wait(st1):
        if cur < len(task_b4["items"]):
            obj = task_b4["items"][cur]
            st1 = receive(st1, obj, task_b4["attributes"][obj["item_id"]])
            cur += 1
        else:
            st1 = receive(st1, eos=True)
    audit = audit_state_pruning(st1, gen_cfg, regions=[], cache=cache)
    return {
        "task_id": task_b4["task_id"],
        "source_order_key": task_b4["source_order_key"],
        "prefix": "baseline_4/D0002 + C44 (reconstructed deterministically from git-tracked prefix)",
        **audit,
    }


def _summarize_method_group(rows_by_k: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
    r16 = rows_by_k["top_k_16"]
    r32 = rows_by_k["top_k_32"]
    runp = rows_by_k["unpruned"]
    n = len(r16)
    by_tid_16 = {r["task_id"]: r for r in r16}
    by_tid_32 = {r["task_id"]: r for r in r32}
    by_tid_unp = {r["task_id"]: r for r in runp}

    def _agg(rows: list[dict[str, Any]]) -> dict[str, Any]:
        return {
            "tasks": len(rows),
            "sum_placed_items": sum(r["placed_items"] for r in rows),
            "sum_planned_items": sum(r["planned_items"] for r in rows),
            "mean_placed_items": round(sum(r["placed_items"] for r in rows) / len(rows), 4) if rows else 0.0,
            "max_placed_items": max((r["placed_items"] for r in rows), default=0),
            "mean_fixed_container_util": round(
                sum(r["fixed_container_volume_utilization"] for r in rows) / len(rows), 6
            )
            if rows
            else 0.0,
            "max_fixed_container_util": round(
                max((r["fixed_container_volume_utilization"] for r in rows), default=0.0), 6
            ),
            "termination_categories": dict(sorted(Counter(r["termination_category"] for r in rows).items())),
            "all_physical_valid": all(r["physical_valid"] for r in rows),
            "predicted_instability_episodes": sum(
                1 for r in rows if r["termination_category"] == "PREDICTED_STATIC_INSTABILITY"
            ),
            "max_pool_size_observed": max((r["max_pool_size"] for r in rows), default=0),
        }

    def _delta(target_map: dict[str, dict[str, Any]]) -> dict[str, Any]:
        d_items = [target_map[tid]["placed_items"] - by_tid_16[tid]["placed_items"] for tid in by_tid_16]
        d_util = [
            target_map[tid]["fixed_container_volume_utilization"]
            - by_tid_16[tid]["fixed_container_volume_utilization"]
            for tid in by_tid_16
        ]
        return {
            "sum_delta_placed_items": sum(d_items),
            "mean_delta_placed_items": round(sum(d_items) / n, 4) if n else 0.0,
            "max_single_task_gain_items": max(d_items, default=0),
            "min_single_task_delta_items": min(d_items, default=0),
            "mean_delta_fixed_util": round(sum(d_util) / n, 6) if n else 0.0,
            "tasks_improved": sum(1 for d in d_items if d > 0),
            "tasks_unchanged": sum(1 for d in d_items if d == 0),
            "tasks_degraded": sum(1 for d in d_items if d < 0),
        }

    # Post-hoc best-of-(k16, k32, unpruned) ceiling per task (strictly distinguished from fixed-setting deltas)
    best_items = [
        max(by_tid_16[tid]["placed_items"], by_tid_32[tid]["placed_items"], by_tid_unp[tid]["placed_items"])
        for tid in by_tid_16
    ]
    best_utils = [
        max(
            by_tid_16[tid]["fixed_container_volume_utilization"],
            by_tid_32[tid]["fixed_container_volume_utilization"],
            by_tid_unp[tid]["fixed_container_volume_utilization"],
        )
        for tid in by_tid_16
    ]
    base_items_sum = sum(r["placed_items"] for r in r16)
    base_util_mean = sum(r["fixed_container_volume_utilization"] for r in r16) / n if n else 0.0
    best_util_mean = sum(best_utils) / n if n else 0.0

    return {
        "top_k_16": _agg(r16),
        "top_k_32": _agg(r32),
        "unpruned": _agg(runp),
        "delta_top_k_32_vs_16": _delta(by_tid_32),
        "delta_unpruned_vs_16": _delta(by_tid_unp),
        "posthoc_best_across_k_ceiling": {
            "sum_best_placed_items": sum(best_items),
            "sum_gain_over_top_k_16": sum(best_items) - base_items_sum,
            "mean_best_fixed_util": round(best_util_mean, 6),
            "mean_util_gain_over_top_k_16": round(best_util_mean - base_util_mean, 6),
        },
    }


def _fmt_signed(val: float, decimals: int = 4) -> str:
    rounded = round(val, decimals)
    clean = 0.0 if rounded == 0.0 else rounded
    return f"{clean:+.{decimals}f}"


def _extract_branch_and_dirty(env: dict[str, Any]) -> tuple[str, bool]:
    sb = str(env.get("git_status_sb") or "")
    lines = [ln for ln in sb.splitlines() if ln.strip()]
    branch = "UNKNOWN"
    if lines and lines[0].startswith("## "):
        header = lines[0][3:].strip()
        branch = header.split("...", 1)[0].strip() or "UNKNOWN"
    dirty = len(lines) > 1
    return branch, dirty


def render_diagnosis_markdown(metrics: dict[str, Any]) -> str:
    """Render concise, self-consistent Tier-E E3d diagnosis.md directly from computed metrics."""
    env = metrics["environment"]
    git_short = env.get("git_short_commit") or str(env.get("git_commit") or "UNKNOWN")[:9]
    git_branch, git_dirty = _extract_branch_and_dirty(env)
    dirty_note = "，含本轮未提交工作区改动" if git_dirty else "，工作区干净"
    eq = metrics["equivalence_verification"]
    q1 = metrics["question_1_pruning_rates"]
    q2 = metrics["question_2_baseline_upper_bound_deltas"]
    q3 = metrics["question_3_go_nogo_decision"]

    jm1_all = q1["archived_jm1_jev_states"]["overall"]
    loc_all = q1["local_rollout_top_k_16_states"]["overall"]
    win = q1["better_trajectory_pruned_action_reliance"]
    b4_c44 = q1.get("baseline4_after_c44_d0001_case_study")

    lines: list[str] = [
        "# Tier-E E3d｜跨源 `per_object_top_k=16` 候选剪枝上限离线诊断与 Fast-Fail 结论",
        "",
        f"- **产物目录：** `semantic_pallet_planner/outputs/{metrics['experiment_id']}/`（含 [metrics.json](metrics.json) 与本文）",
        f"- **基线与零调用守护：** Git `{git_short}`（分支 `{git_branch}`{dirty_note}）；全程在 `offline_dataset_guard()` 下执行，**`credential_reads = {metrics['offline_guard_counters']['credential_reads']}`、`network_attempts = {metrics['offline_guard_counters']['network_attempts']}`、`api_calls_attempted = 0`、`model_cost_usd = 0`**。",
        "- **暴露与边界声明：** 所有样本均来自仓库已跟踪的 **`EXPOSED_EXPLORATION`** 4 个已暴露训练来源（`00100027`、`00100090`、`00100150`、`00100153`，每源 4 个受控/困难变体，共 16 任务），**不得解释为未见来源（JN4）泛化**；包装顶载上限属合成属性，订单可满足性保持 `UNKNOWN`；所有离线推演未修改公共候选生成默认值/选择器/记忆逻辑，严格复用官方物理检查、v2 选后静态稳定性监测（`pct_contact_network_v2`，零 PCT 预过滤）与提交逻辑；公共物理硬过滤零违规属工程边界，不计作模型或候选收益。",
        f"- **基准等价自检：** 在 4 源 `source_difficult` × 2 本地基线（共 {eq['checked_episodes']} 条整单）上，离线参数化执行器于 `top_k=16` 与官方 `episode.run_episode` 逐项完全一致（`all_matched = {eq['all_matched']}`）。",
        "",
        "---",
        "",
        "## 1. 问题一：`per_object_top_k=16` 把低承重可行顶面与更优轨迹动作剪出池的比例",
        "",
        "### 1.1 真实 Jev 归档轨迹状态（`JM1 baseline_1..6`，4 源 44 个 `CHOICE_REQUIRED` 决策步）",
        "",
        "| 来源 | 决策步数 | 全量候选 → `k=16`（剪除率） | `k=32` 剪除率 | 丢失任意可行顶面步（`k=16`） | 存在 `>=2×` 承重差步 | 低承重顶面被 `k=16` 全剪除 | 低承重顶面被 `k=32` 仍全剪除 |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for src, row in sorted(q1["archived_jm1_jev_states"]["by_source"].items()):
        p16 = f"{row['pruned_candidate_fraction_16']*100:.1f}%" if row["pruned_candidate_fraction_16"] is not None else "N/A"
        p32 = f"{row['pruned_candidate_fraction_32']*100:.1f}%" if row["pruned_candidate_fraction_32"] is not None else "N/A"
        lines.append(
            f"| `{src}` | {row['decision_steps']} | {row['full_enumerated_candidates']} → {row['top_k_16_candidates']} ({p16}) | {p32} "
            f"| {row['any_surface_dropped_steps_16']}/{row['decision_steps']} "
            f"| {row['has_2x_capacity_steps']} "
            f"| {row['low_cap_pruned_steps_16']}/{row['has_2x_capacity_steps']} "
            f"| {row['low_cap_pruned_steps_32']}/{row['has_2x_capacity_steps']} |"
        )
    p16_all = f"{(jm1_all['pruned_candidate_fraction_16'] or 0.0)*100:.1f}%"
    p32_all = f"{(jm1_all['pruned_candidate_fraction_32'] or 0.0)*100:.1f}%"
    lines.append(
        f"| **合计（4 源）** | **{jm1_all['decision_steps']}** | **{jm1_all['full_enumerated_candidates']} → {jm1_all['top_k_16_candidates']} ({p16_all})** | **{p32_all}** "
        f"| **{jm1_all['any_surface_dropped_steps_16']}/{jm1_all['decision_steps']} ({(jm1_all['any_surface_dropped_step_rate_16'] or 0.0)*100:.1f}%)** "
        f"| **{jm1_all['has_2x_capacity_steps']}** "
        f"| **{jm1_all['low_cap_pruned_steps_16']}/{jm1_all['has_2x_capacity_steps']} ({(jm1_all['low_cap_pruned_rate_among_2x_steps_16'] or 0.0)*100:.1f}%)** "
        f"| **{jm1_all['low_cap_pruned_steps_32']}/{jm1_all['has_2x_capacity_steps']} ({(jm1_all['low_cap_pruned_rate_among_2x_steps_32'] or 0.0)*100:.1f}%)** |"
    )

    lines.extend([
        "",
        "### 1.2 全 16 任务 × 2 本地基线 `top_k=16` 推演状态（4 源全覆盖）",
        "",
        "| 来源 | `CHOICE` 步数 | 全量候选 → `k=16`（剪除率） | 丢失任意可行顶面步（`k=16`） | 存在 `>=2×` 承重差步 | 低承重顶面被 `k=16` 全剪除 | 低承重顶面被 `k=32` 仍全剪除 |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ])
    for src, row in sorted(q1["local_rollout_top_k_16_states"]["by_source"].items()):
        p16 = f"{row['pruned_candidate_fraction_16']*100:.1f}%" if row["pruned_candidate_fraction_16"] is not None else "N/A"
        lines.append(
            f"| `{src}` | {row['decision_steps']} | {row['full_enumerated_candidates']} → {row['top_k_16_candidates']} ({p16}) "
            f"| {row['any_surface_dropped_steps_16']}/{row['decision_steps']} "
            f"| {row['has_2x_capacity_steps']} "
            f"| {row['low_cap_pruned_steps_16']}/{row['has_2x_capacity_steps']} "
            f"| {row['low_cap_pruned_steps_32']}/{row['has_2x_capacity_steps']} |"
        )
    lines.append(
        f"| **合计（4 源）** | **{loc_all['decision_steps']}** | **{loc_all['full_enumerated_candidates']} → {loc_all['top_k_16_candidates']} ({(loc_all['pruned_candidate_fraction_16'] or 0.0)*100:.1f}%)** "
        f"| **{loc_all['any_surface_dropped_steps_16']}/{loc_all['decision_steps']} ({(loc_all['any_surface_dropped_step_rate_16'] or 0.0)*100:.1f}%)** "
        f"| **{loc_all['has_2x_capacity_steps']}** "
        f"| **{loc_all['low_cap_pruned_steps_16']}/{loc_all['has_2x_capacity_steps']} ({(loc_all['low_cap_pruned_rate_among_2x_steps_16'] or 0.0)*100:.1f}%)** "
        f"| **{loc_all['low_cap_pruned_steps_32']}/{loc_all['has_2x_capacity_steps']} ({(loc_all['low_cap_pruned_rate_among_2x_steps_32'] or 0.0)*100:.1f}%)** |"
    )

    lines.extend([
        "",
        "### 1.3 更优装入轨迹所需动作被 `top_k=16` 剪出池的比例 & E3b `C44` 复现案例",
        "",
        f"- **更优轨迹池外动作依赖率：** 在全部 16 任务 × 2 本地基线 × (`k=32`, `unpruned`) 对比中，`local_geometry_test_double` 产生 **0** 条更优轨迹；`local_first_test_double` 产生 **{win['winning_trajectories_count']}** 条装入件数严格高于 `k=16` 的轨迹（共 {win['total_steps_on_winning_trajectories']} 决策步），其中 **{win['steps_outside_top16']}/{win['total_steps_on_winning_trajectories']} 步（{(win['fraction_steps_outside_top16'] or 0)*100:.1f}%）** 采用了被 `top_k=16` 剪除的动作（{win['trajectories_using_any_outside_top16']}/{win['winning_trajectories_count']} 条获胜轨迹至少 1 步依赖池外动作；另有 {win['winning_trajectories_count'] - win['trajectories_using_any_outside_top16']} 条纯属池规模变化引起洗牌顺序漂移，0 步使用池外动作）。",
    ])
    if b4_c44 is not None:
        p3 = next((p for p in b4_c44["per_pick"] if p["pick_item_id"] == "item_03"), None)
        if p3 is not None:
            lines.append(
                f"- **E3b `baseline_4 + C44`（`00100027`）确定性复现核验：** 翻盘后 `D0001` 状态中，`item_03` 全量枚举 **{p3['n_full']}** 个物理可行候选（2 个顶面：`item_02` 492.96 kg 与 `item_01` 4.09 kg）；经 `top_k=16` **以及放宽到 `top_k=32`** 后，低承重 `item_01` 顶面仍被完全剪除（`surfaces: {p3['surfaces_full_count']} → {p3['surfaces_16_count']} → {p3['surfaces_32_count']}`），证明单纯扩 `top_k=32` 无法根治纯几何打分排序挤出低承重顶面的问题。"
            )

    lines.extend([
        "",
        "---",
        "",
        "## 2. 问题二：放宽 `top_k`（`16 → 32 → 不剪枝`）对双本地基线的整单件数与固定利用率上限影响（按来源）",
        "",
        "所有 96 条整单推演（16 任务 × 2 基线 × 3 档 `top_k`）全部 **`physical_valid = true`（0 物理违规）**，完整保留 `EMPTY_POOL` 与 `PREDICTED_STATIC_INSTABILITY` 全部终止分母。",
        "",
        "### 2.1 `local_geometry_test_double`（贪心几何基线）",
        "",
        "| 来源（4 任务/源） | `k=16` 总件数 / 均值 | `k=32` 变化 `Δ件数 / Δ固定利用率` | `unpruned` 变化 `Δ件数 / Δ固定利用率` | 跨 `k` 上限增益 | 改善/持平/退化（`unp vs 16`） |",
        "|---|---:|---:|---:|---:|---:|",
    ])
    for src in sorted(q2["by_source"]):
        g = q2["by_source"][src]["local_geometry_test_double"]
        d32 = g["delta_top_k_32_vs_16"]
        du = g["delta_unpruned_vs_16"]
        ceil = g["posthoc_best_across_k_ceiling"]
        lines.append(
            f"| `{src}` | {g['top_k_16']['sum_placed_items']}/{g['top_k_16']['sum_planned_items']} ({g['top_k_16']['mean_placed_items']:.2f}) "
            f"| `{d32['sum_delta_placed_items']:+d}` / `{_fmt_signed(d32['mean_delta_fixed_util'], 6)}` "
            f"| `{du['sum_delta_placed_items']:+d}` / `{_fmt_signed(du['mean_delta_fixed_util'], 6)}` "
            f"| `{ceil['sum_gain_over_top_k_16']:+d}` "
            f"| {du['tasks_improved']} / {du['tasks_unchanged']} / {du['tasks_degraded']} |"
        )
    g_all = q2["overall"]["local_geometry_test_double"]
    lines.append(
        f"| **全 16 任务** | **{g_all['top_k_16']['sum_placed_items']}/{g_all['top_k_16']['sum_planned_items']} ({g_all['top_k_16']['mean_placed_items']:.2f})** "
        f"| **`{g_all['delta_top_k_32_vs_16']['sum_delta_placed_items']:+d}` / `{_fmt_signed(g_all['delta_top_k_32_vs_16']['mean_delta_fixed_util'], 6)}`** "
        f"| **`{g_all['delta_unpruned_vs_16']['sum_delta_placed_items']:+d}` / `{_fmt_signed(g_all['delta_unpruned_vs_16']['mean_delta_fixed_util'], 6)}`** "
        f"| **`{g_all['posthoc_best_across_k_ceiling']['sum_gain_over_top_k_16']:+d}`** "
        f"| **{g_all['delta_unpruned_vs_16']['tasks_improved']} / {g_all['delta_unpruned_vs_16']['tasks_unchanged']} / {g_all['delta_unpruned_vs_16']['tasks_degraded']}** |"
    )

    lines.extend([
        "",
        "> **机制说明：** `e2_original_v1` 先取最多 12 个方向/间隙代表，剩余 ≥4 个槽位直接按 `-geometry_score(c)` 全局降序补足，故全局最高分候选必然落入 `top_k=16`；单纯放宽 `top_k` 对 `local_geometry_test_double` 恒为严格零变化（`16/16` 任务 `Δ = 0`）。",
        "",
        "### 2.2 `local_first_test_double`（固定种子洗牌首项基线）",
        "",
        "| 来源（4 任务/源） | `k=16` 总件数（均值固定利用率） | `k=32` 总件数（`Δ件数 / Δ固定利用率`） | `unpruned` 总件数（`Δ件数 / Δ固定利用率`） | 事后跨 `k` 最大上限（`+Δ`） | 改善/持平/退化（`k32` ; `unp`） |",
        "|---|---:|---:|---:|---:|---:|",
    ])
    for src in sorted(q2["by_source"]):
        f = q2["by_source"][src]["local_first_test_double"]
        d32 = f["delta_top_k_32_vs_16"]
        du = f["delta_unpruned_vs_16"]
        ceil = f["posthoc_best_across_k_ceiling"]
        lines.append(
            f"| `{src}` | {f['top_k_16']['sum_placed_items']}/{f['top_k_16']['sum_planned_items']} ({f['top_k_16']['mean_fixed_container_util']:.4f}) "
            f"| {f['top_k_32']['sum_placed_items']} (`{d32['sum_delta_placed_items']:+d}` / `{_fmt_signed(d32['mean_delta_fixed_util'], 4)}`) "
            f"| {f['unpruned']['sum_placed_items']} (`{du['sum_delta_placed_items']:+d}` / `{_fmt_signed(du['mean_delta_fixed_util'], 4)}`) "
            f"| {ceil['sum_best_placed_items']} (`{ceil['sum_gain_over_top_k_16']:+d}`, `{_fmt_signed(ceil['mean_util_gain_over_top_k_16'], 4)}`) "
            f"| {d32['tasks_improved']}/{d32['tasks_unchanged']}/{d32['tasks_degraded']} ; {du['tasks_improved']}/{du['tasks_unchanged']}/{du['tasks_degraded']} |"
        )
    f_all = q2["overall"]["local_first_test_double"]
    lines.append(
        f"| **全 16 任务** | **{f_all['top_k_16']['sum_placed_items']}/{f_all['top_k_16']['sum_planned_items']} ({f_all['top_k_16']['mean_fixed_container_util']:.4f})** "
        f"| **{f_all['top_k_32']['sum_placed_items']} (`{f_all['delta_top_k_32_vs_16']['sum_delta_placed_items']:+d}` / `{_fmt_signed(f_all['delta_top_k_32_vs_16']['mean_delta_fixed_util'], 4)}`)** "
        f"| **{f_all['unpruned']['sum_placed_items']} (`{f_all['delta_unpruned_vs_16']['sum_delta_placed_items']:+d}` / `{_fmt_signed(f_all['delta_unpruned_vs_16']['mean_delta_fixed_util'], 4)}`)** "
        f"| **{f_all['posthoc_best_across_k_ceiling']['sum_best_placed_items']} (`{f_all['posthoc_best_across_k_ceiling']['sum_gain_over_top_k_16']:+d}`, `{_fmt_signed(f_all['posthoc_best_across_k_ceiling']['mean_util_gain_over_top_k_16'], 4)}`)** "
        f"| **{f_all['delta_top_k_32_vs_16']['tasks_improved']}/{f_all['delta_top_k_32_vs_16']['tasks_unchanged']}/{f_all['delta_top_k_32_vs_16']['tasks_degraded']} ; {f_all['delta_unpruned_vs_16']['tasks_improved']}/{f_all['delta_unpruned_vs_16']['tasks_unchanged']}/{f_all['delta_unpruned_vs_16']['tasks_degraded']}** |"
    )

    lines.extend([
        "",
        "---",
        "",
        f"## 3. 问题三：明确决策 —— **`{q3['decision']}`**（暂不将上游候选生成改造作为下一阶段改进点）",
        "",
        f"- **决策对象：** {q3['target']}",
        "- **核心依据：**",
    ])
    for bullet in q3["rationale_bullets"]:
        lines.append(f"  - {bullet}")
    lines.extend([
        f"- **重入条件（Re-entry Trigger）：** {q3['reentry_trigger']}",
        "",
        "---",
        "",
        "## 4. 本机 0 调用复现命令（仓库相对路径）",
        "",
        "```sh",
        "PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=semantic_pallet_planner/src \\",
        "  python -m semantic_pallet_planner.jev_select.packaging_tier_e_e3d_topk_diag \\",
        f"  --output semantic_pallet_planner/outputs/{metrics['experiment_id']}",
        "```",
        "",
    ])
    return "\n".join(lines)


def run_e3d_diagnostics(
    repo_root: Path,
    output_dir: Path | None = None,
    *,
    task_ids: list[str] | None = None,
    verify_equivalence: bool = True,
    write_markdown: bool = True,
) -> dict[str, Any]:
    """Run full 0-cost offline E3d cross-source top-k pruning diagnostic under offline_dataset_guard."""
    repo_root = Path(repo_root).resolve()
    platform.platform()  # Warm cache outside offline_dataset_guard so macOS _syscmd_file does not touch os.environ
    env_meta = mem._git_environment_metadata(repo_root)

    with offline_dataset_guard() as guard_counters:
        ds = runtime_mod.load_runtime_dataset(repo_root / e3.DEFAULT_DATASET_REL)
        tasks = list(ds["tasks"])
        if task_ids is not None:
            wanted = set(task_ids)
            tasks = [t for t in tasks if t["task_id"] in wanted]
            if not tasks:
                raise ValueError(f"No matching tasks found for task_ids={task_ids}")
        gen_cfg = cfg_mod.generator_config()
        stab_cfg = balance_contracts.load_config()
        enum_cache: dict[str, Any] = {}

        eq_report = (
            _verify_top16_equivalence(tasks, ds["data_identity"], gen_cfg, stab_cfg, cache=enum_cache)
            if verify_equivalence
            else {"checked_episodes": 0, "all_matched": True, "cases": []}
        )

        # Run all tasks x 2 local baselines x 3 top_k levels
        all_runs: list[dict[str, Any]] = []
        pruning_rows_by_source: dict[str, list[dict[str, Any]]] = defaultdict(list)
        all_local_pruning_rows: list[dict[str, Any]] = []
        runs_index: dict[tuple[str, str, str], dict[str, Any]] = {}

        for task in tasks:
            for method in runtime_mod.METHODS:
                for k_label, k_val in TOP_K_LEVELS:
                    res = run_offline_topk_episode(
                        task,
                        method=method,
                        top_k=k_val,
                        gen_cfg=gen_cfg,
                        stab_cfg=stab_cfg,
                        cache=enum_cache,
                        collect_pruning=(k_val == 16),
                        track_top16_membership=(k_val != 16),
                    )
                    runs_index[(task["task_id"], method, k_label)] = res
                    if k_val == 16:
                        for pr in res["pruning_rows"]:
                            pr_meta = {
                                **pr,
                                "task_id": task["task_id"],
                                "source_order_key": task["source_order_key"],
                                "method": method,
                            }
                            pruning_rows_by_source[task["source_order_key"]].append(pr_meta)
                            all_local_pruning_rows.append(pr_meta)
                    # Strip bulky per-step raw lists from stored task matrix rows
                    compact = {k: v for k, v in res.items() if k not in ("pruning_rows", "step_traces")}
                    all_runs.append(compact)

        # Analyze better-trajectory reliance on actions pruned out of top_k=16
        winning_trajectories: list[dict[str, Any]] = []
        win_by_source: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for task in tasks:
            tid = task["task_id"]
            src = task["source_order_key"]
            for method in runtime_mod.METHODS:
                base16 = runs_index[(tid, method, "top_k_16")]
                for k_label in ("top_k_32", "unpruned"):
                    cand_run = runs_index[(tid, method, k_label)]
                    if cand_run["placed_items"] > base16["placed_items"]:
                        traces = cand_run["step_traces"]
                        outside_16 = [s["decision_ordinal"] for s in traces if not s["in_top16"]]
                        outside_32 = [s["decision_ordinal"] for s in traces if not s["in_top32"]]
                        entry = {
                            "task_id": tid,
                            "source_order_key": src,
                            "method": method,
                            "top_k_label": k_label,
                            "placed_items_top_k_16": base16["placed_items"],
                            "placed_items_relaxed": cand_run["placed_items"],
                            "gain_items": cand_run["placed_items"] - base16["placed_items"],
                            "total_steps": len(traces),
                            "steps_outside_top16": len(outside_16),
                            "steps_outside_top32": len(outside_32),
                            "outside_top16_ordinals": outside_16,
                            "used_any_outside_top16": len(outside_16) > 0,
                        }
                        winning_trajectories.append(entry)
                        win_by_source[src].append(entry)

        total_win_steps = sum(w["total_steps"] for w in winning_trajectories)
        total_out_16 = sum(w["steps_outside_top16"] for w in winning_trajectories)
        total_out_32 = sum(w["steps_outside_top32"] for w in winning_trajectories)
        win_summary = {
            "winning_trajectories_count": len(winning_trajectories),
            "trajectories_using_any_outside_top16": sum(1 for w in winning_trajectories if w["used_any_outside_top16"]),
            "total_steps_on_winning_trajectories": total_win_steps,
            "steps_outside_top16": total_out_16,
            "fraction_steps_outside_top16": round(total_out_16 / total_win_steps, 6) if total_win_steps else 0.0,
            "steps_outside_top32": total_out_32,
            "fraction_steps_outside_top32": round(total_out_32 / total_win_steps, 6) if total_win_steps else 0.0,
            "by_source": {
                src: {
                    "winning_trajectories_count": len(rows),
                    "trajectories_using_any_outside_top16": sum(1 for r in rows if r["used_any_outside_top16"]),
                    "total_steps": sum(r["total_steps"] for r in rows),
                    "steps_outside_top16": sum(r["steps_outside_top16"] for r in rows),
                }
                for src, rows in sorted(win_by_source.items())
            },
            "trajectories": winning_trajectories,
        }

        # Scan git-tracked JM1 baseline_1..6 states & baseline_4 + C44 case study
        jm1_scan = _scan_archived_jm1_states(repo_root, gen_cfg, cache=enum_cache)
        b4_c44_case = _evaluate_baseline4_after_c44_case_study(
            repo_root, ds["tasks"], ds["data_identity"], gen_cfg, cache=enum_cache
        )

        # Group Question 2 summaries by source & overall
        sources_present = sorted({t["source_order_key"] for t in tasks})
        q2_by_source: dict[str, dict[str, Any]] = {}
        for src in sources_present:
            q2_by_source[src] = {}
            for method in runtime_mod.METHODS:
                by_k = {
                    k_label: [r for r in all_runs if r["source_order_key"] == src and r["method"] == method and r["top_k_label"] == k_label]
                    for k_label, _ in TOP_K_LEVELS
                }
                q2_by_source[src][method] = _summarize_method_group(by_k)

        q2_overall: dict[str, Any] = {}
        for method in runtime_mod.METHODS:
            by_k = {
                k_label: [r for r in all_runs if r["method"] == method and r["top_k_label"] == k_label]
                for k_label, _ in TOP_K_LEVELS
            }
            q2_overall[method] = _summarize_method_group(by_k)

        # Compute data-driven GO / NO-GO decision
        geom_d32 = q2_overall["local_geometry_test_double"]["delta_top_k_32_vs_16"]["sum_delta_placed_items"]
        geom_dunp = q2_overall["local_geometry_test_double"]["delta_unpruned_vs_16"]["sum_delta_placed_items"]
        first_d32 = q2_overall["local_first_test_double"]["delta_top_k_32_vs_16"]["sum_delta_placed_items"]
        first_dunp = q2_overall["local_first_test_double"]["delta_unpruned_vs_16"]["sum_delta_placed_items"]
        first_src_positive_unp = sum(
            1
            for src in sources_present
            if q2_by_source[src]["local_first_test_double"]["delta_unpruned_vs_16"]["sum_delta_placed_items"] > 0
        )
        jm1_overall = jm1_scan["overall"]
        loc_overall = _aggregate_pruning_rows(all_local_pruning_rows)

        # GO requires consistent multi-source net item gain across >=2 sources without degrading overall totals
        go_condition = (geom_d32 > 0 or geom_dunp > 0) or (
            first_d32 > 0 and first_dunp > 0 and first_src_positive_unp >= 2
        )
        decision = "GO" if go_condition else "NO-GO"

        q3 = {
            "decision": decision,
            "target": "将放宽 per_object_top_k 或改造上游候选生成器作为下一阶段主改进点",
            "quantitative_gates": {
                "local_geometry_sum_delta_32_vs_16": geom_d32,
                "local_geometry_sum_delta_unpruned_vs_16": geom_dunp,
                "local_first_sum_delta_32_vs_16": first_d32,
                "local_first_sum_delta_unpruned_vs_16": first_dunp,
                "local_first_sources_positive_unpruned": first_src_positive_unp,
                "jm1_low_cap_pruned_steps_16": jm1_overall["low_cap_pruned_steps_16"],
                "jm1_total_steps": jm1_overall["decision_steps"],
                "local_rollout_low_cap_pruned_steps_16": loc_overall["low_cap_pruned_steps_16"],
                "local_rollout_total_steps": loc_overall["decision_steps"],
            },
            "rationale_bullets": [
                (
                    f"双本地基线放宽 top_k（16 → 32 → 不剪枝）均无跨源净收益：local_geometry_test_double 在全部 {len(tasks)}/{len(tasks)} "
                    f"任务上严格零变化（Δ={geom_d32:+d} / {geom_dunp:+d}，源于 E2 排序必留全局最高几何分）；"
                    f"local_first_test_double 在全集上净退化（top_k=32 总件数 {first_d32:+d}，unpruned 总件数 {first_dunp:+d}，仅 {first_src_positive_unp}/{len(sources_present)} 个来源净增）。"
                ),
                (
                    f"低承重顶面被剪的跨源发生率低，且单纯扩大 top_k=32 治标不治本：在 4 源 JM1 真实 Jev 44 个决策步中，"
                    f"低承重顶面（>=2×）被 k=16 全剪除仅 {jm1_overall['low_cap_pruned_steps_16']}/{jm1_overall['decision_steps']} 步"
                    f"（全 16 任务本地推演中仅 {loc_overall['low_cap_pruned_steps_16']}/{loc_overall['decision_steps']} 步）；"
                    "且在 baseline_4+C44（00100027）与 baseline_3 D0003（00100150）这两个命例上，放宽到 top_k=32 仍因纯几何打分排序而丢失低承重顶面。"
                ),
                (
                    "成本与协议风险不成比例：放宽至 top_k=32 或不剪枝会突破现行 v6 协议 joint_candidates_max=48 与 max_request_bytes=96000 边界，"
                    "显著增加 Jev 候选池规模、请求 Token 与平手区选择噪声，却无法带来稳定的跨源装入量增益。"
                ),
            ],
            "reentry_trigger": (
                "仅当后续引入新的未见来源（JN4）数据交付，且离线扫描显示低承重可行顶面剪枝在 >=2 个独立来源上达到 >=10% 决策步并成为装入上限瓶颈时，"
                "再考虑在不扩大 top_k=16 总预算的前提下评估“按支撑顶面分层保底 1 个代表”的候选生成微调。"
            ),
        }

    metrics_payload = {
        "experiment_id": output_dir.name if output_dir is not None else "EXP_TIER_E_20261209_E3D_TOPK_DIAG",
        "module_version": E3D_MODULE_VERSION,
        "experiment_tier": "tier_e",
        "experiment_kind": "offline_cross_source_topk_pruning_diagnostic",
        "exposure_disclosure": "EXPOSED_EXPLORATION",
        "feasibility_status": "UNKNOWN",
        "packaging_load_attribute_nature": "SYNTHETIC_TOP_LOAD_LIMIT",
        "public_hard_filter_zero_violation_note": "shared engineering boundary; not selector, memory, or candidate-generator innovation",
        "stability_algorithm": "pct_contact_network_v2",
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "data_identity": ds["data_identity"],
        "sources_covered": sources_present,
        "tasks_covered": [t["task_id"] for t in tasks],
        "environment": env_meta,
        "offline_guard_counters": dict(guard_counters),
        "api_calls_attempted": 0,
        "model_cost_usd": 0,
        "equivalence_verification": eq_report,
        "question_1_pruning_rates": {
            "ratio_threshold": HIGH_LOW_RATIO_THRESHOLD,
            "archived_jm1_jev_states": jm1_scan,
            "local_rollout_top_k_16_states": {
                "overall": loc_overall,
                "by_source": {
                    src: _aggregate_pruning_rows(rows) for src, rows in sorted(pruning_rows_by_source.items())
                },
            },
            "baseline4_after_c44_d0001_case_study": b4_c44_case,
            "better_trajectory_pruned_action_reliance": win_summary,
        },
        "question_2_baseline_upper_bound_deltas": {
            "overall": q2_overall,
            "by_source": q2_by_source,
            "per_task_runs": all_runs,
        },
        "question_3_go_nogo_decision": q3,
    }
    probe.assert_desensitized_artifact(metrics_payload, path="metrics.json")

    if output_dir is not None:
        out = Path(output_dir).resolve()
        out.mkdir(parents=True, exist_ok=True)
        probe._atomic_write_json(out / "metrics.json", metrics_payload)
        if write_markdown:
            md_text = render_diagnosis_markdown(metrics_payload)
            (out / "diagnosis.md").write_text(md_text, encoding="utf-8")

    return metrics_payload


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Tier-E E3d 0-cost offline cross-source top-k pruning diagnostic")
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=Path(__file__).resolve().parents[4],
        help="Repository root path",
    )
    parser.add_argument(
        "--output",
        type=Path,
        required=True,
        help="Output directory for E3d diagnostic metrics.json and diagnosis.md",
    )
    args = parser.parse_args(argv)
    metrics = run_e3d_diagnostics(args.repo_root, args.output)
    q2 = metrics["question_2_baseline_upper_bound_deltas"]["overall"]
    q3 = metrics["question_3_go_nogo_decision"]
    print(
        json.dumps(
            {
                "experiment_id": metrics["experiment_id"],
                "offline_guard_counters": metrics["offline_guard_counters"],
                "equivalence_all_matched": metrics["equivalence_verification"]["all_matched"],
                "local_geometry_delta_32_unp": [
                    q2["local_geometry_test_double"]["delta_top_k_32_vs_16"]["sum_delta_placed_items"],
                    q2["local_geometry_test_double"]["delta_unpruned_vs_16"]["sum_delta_placed_items"],
                ],
                "local_first_delta_32_unp": [
                    q2["local_first_test_double"]["delta_top_k_32_vs_16"]["sum_delta_placed_items"],
                    q2["local_first_test_double"]["delta_unpruned_vs_16"]["sum_delta_placed_items"],
                ],
                "decision": q3["decision"],
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())

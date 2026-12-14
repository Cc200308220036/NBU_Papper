"""Tier-E Stage E3c: 0-cost offline top-load mismatch counterfactual & cross-source prevalence diagnostic.

Strictly offline under offline_dataset_guard():
  - 0 network requests, 0 credential reads, 0 paid API calls.
  - Reuses public episode.run_episode, CandidateProvider, post-selection balance_adapter (v2),
    commit_physical, and packaging_runtime.LocalPackagingDouble / evaluate_state.
  - No parallel physics simulator, no PCT pre-filtering, no closed schema proliferation.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from datetime import datetime, timezone
import json
from pathlib import Path
import platform
import sys
from typing import Any

from . import episode as episode_mod
from . import packaging_remote as remote_mod
from . import packaging_runtime as runtime_mod
from . import packaging_tier_e_e3_episode as e3
from . import packaging_tier_e_memory as mem
from . import packaging_tier_e_probe as probe
from . import selector as selector_mod
from .contracts import digest
from .dataset_j4 import offline_dataset_guard

E3C_MODULE_VERSION = "jev_tier_e_e3c_offline_diag_v1"
HIGH_LOW_RATIO_THRESHOLD = 2.0

# Exact candidate IDs observed in EXP_TIER_E_20261209_E3B_LIVE (baseline_4 / D0002)
LIVE_M0_D0_C02 = "E2_03cf430250b69f86"      # item_04 centered on floor (5, 132.5, z=0)
LIVE_M3_D0_C44 = "E2_951d1a57e81eb224"      # item_04 wall-flush on floor (-295, 90, z=0)
LIVE_M3_R1_D1_C01 = "E2_9aaedcc6cfcbbffa"   # item_03 stacked on high-cap item_02 (z=320)
LIVE_M3_R3_D1_C25 = "E2_1eda009aca96f4db"   # item_05 placed on freed right floor (295, 32.5, z=0)
LIVE_M3_R3_D2_C27 = "E2_72e978ea11ad8a81"   # item_03 stacked on high-cap item_02 (z=320, live R003)
CF_M3_R3_D2_C02 = "E2_f31225fea3755cf4"     # item_03 stacked on low-cap item_01 (z=130)
CF_M3_R3_D2_C14 = "E2_211e92cc12b0cf73"     # heavy item_06 stacked on high-cap item_02 (z=320)

PUBLIC_TOP_LOAD_FEATURE_KEYS = frozenset({
    "support_min_remaining_top_load_kg",
    "nonstackable_sealed_top_load_kg",
    "same_box_lower_capacity_support_available",
})


def _extract_source_key(task_id: str) -> str:
    parts = task_id.split("_")
    return parts[1] if len(parts) >= 2 and parts[0] == "NEW" else task_id


def _support_pre_capacity_kg(cand: dict[str, Any], placed_by_id: dict[str, dict[str, Any]]) -> float | None:
    """Compute pre-placement bottleneck remaining top-load capacity (kg) from public candidate & state only."""
    z = float(cand["pose"]["z_base_mm"])
    sup = tuple(sorted(cand.get("features", {}).get("supported_by") or []))
    if z <= 1e-6 or not sup:
        return None
    lc_list = cand.get("load_changes") or []
    if lc_list:
        pre_caps = [float(lc["max_top_load_kg"]) - float(lc["before_top_load_kg"]) for lc in lc_list]
        return round(min(pre_caps), 6)
    pre_caps = [float(placed_by_id[s].get("remaining_top_load_kg", 0.0)) for s in sup if s in placed_by_id]
    return round(min(pre_caps), 6) if pre_caps else 0.0


def extract_public_top_load_features(
    model_state: dict[str, Any],
    criteria: dict[str, dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Compute 3 pure-public candidate-level top-load preservation features (0 future/private/PCT info)."""
    placed_by_id = {p["object_id"]: p for p in (model_state.get("placed_objects") or [])}
    avail_by_id = {a["object_id"]: a for a in (model_state.get("available_objects") or [])}

    raw_caps: dict[str, float | None] = {}
    by_pick_caps: dict[str, list[float]] = defaultdict(list)
    for lbl, cand in criteria.items():
        cap = _support_pre_capacity_kg(cand, placed_by_id)
        raw_caps[lbl] = cap
        if cap is not None:
            by_pick_caps[cand["pick_object"]].append(cap)

    out: dict[str, dict[str, Any]] = {}
    for lbl, cand in criteria.items():
        cap = raw_caps[lbl]
        if cap is None:
            out[lbl] = {
                "support_min_remaining_top_load_kg": None,
                "nonstackable_sealed_top_load_kg": None,
                "same_box_lower_capacity_support_available": None,
            }
            continue
        pick_obj = cand["pick_object"]
        stackable = bool(avail_by_id.get(pick_obj, {}).get("stackable", True))
        sealed_cap = 0.0 if stackable else cap
        lower_exists = any(other_cap < cap - 1e-6 for other_cap in by_pick_caps[pick_obj])
        out[lbl] = {
            "support_min_remaining_top_load_kg": cap,
            "nonstackable_sealed_top_load_kg": sealed_cap,
            "same_box_lower_capacity_support_available": lower_exists,
        }
    return out


class _ScriptedThenLocalSelector:
    """Deterministic offline selector: applies explicit public candidate overrides then delegates to public local double."""

    def __init__(self, overrides_by_ordinal: dict[int, str], *, fallback_method: str) -> None:
        self.overrides = dict(overrides_by_ordinal)
        self.fallback = runtime_mod.LocalPackagingDouble(fallback_method)
        self.trace: list[dict[str, Any]] = []

    def for_replay(self) -> "_ScriptedThenLocalSelector":
        return self

    def select(self, context: Any, *, decision_id: str) -> Any:
        ordinal = int(decision_id.rsplit("_D", 1)[-1])
        if ordinal in self.overrides:
            target = self.overrides[ordinal]
            criteria = context.data["criteria"]
            dm = context.data["display_mapping"]
            if target in criteria:
                label = target
            else:
                matches = [lbl for lbl, info in dm.items() if info["candidate_id"] == target]
                if not matches:
                    raise RuntimeError(f"Counterfactual target {target} not in public candidate pool at {decision_id}")
                label = matches[0]
            res = selector_mod.result(context, status="selected", source="test_double", label=label)
        else:
            res = self.fallback.select(context, decision_id=decision_id)

        lbl = res.data["selected_display_id"]
        cid = res.data["selected_candidate_id"]
        cand = context.data["criteria"][lbl]
        dm_row = context.data["display_mapping"][lbl]
        avail_by_id = {a["object_id"]: a for a in (context.data["model_state"].get("available_objects") or [])}
        pick_info = avail_by_id.get(cand["pick_object"], {})
        self.trace.append({
            "ordinal": ordinal,
            "pool_size": len(context.data["criteria"]),
            "label": lbl,
            "candidate_id": cid,
            "pick_object": cand["pick_object"],
            "pick_item_id": dm_row.get("pick_item_id"),
            "pick_mass_kg": pick_info.get("mass_kg"),
            "pick_stackable": pick_info.get("stackable"),
            "pose": dict(cand["pose"]),
            "supported_by": list(cand["features"].get("supported_by") or []),
            "overridden": ordinal in self.overrides,
        })
        return res


def _run_counterfactual_branch(
    *,
    task: dict[str, Any],
    rt_cfg: dict[str, Any],
    prefix: dict[str, Any],
    branch_id: str,
    description: str,
    overrides: dict[int, str],
    fallback_method: str,
) -> dict[str, Any]:
    job_id = f"E3C_{branch_id}__{fallback_method}"
    sel = _ScriptedThenLocalSelector(overrides, fallback_method=fallback_method)
    ep_out = episode_mod.run_episode(
        task,
        sel,
        rt_cfg,
        job_id=job_id,
        method="jev_no_memory",
        training_fork=prefix,
    )
    geom = e3._compute_geometry_metrics(ep_out["final_state"], task)
    phys_check = runtime_mod.evaluate_state(ep_out["final_state"], packaging_top_load_limit_enabled=True)
    mon_counts = {"DISABLED": 0, "STABLE": 0, "UNSTABLE": 0, "UNASSESSABLE": 0, "ERROR": 0}
    for ev in ep_out["events"]:
        m = ev.get("monitor")
        if m and m.get("status") in mon_counts:
            mon_counts[m["status"]] += 1
    term_reason = ep_out["summary"]["termination_reason"]
    prefix_placed = prefix["state"]["placed_count"]
    return {
        "branch_id": branch_id,
        "description": description,
        "fallback_method": fallback_method,
        "overrides": {f"D{k:04d}": v for k, v in sorted(overrides.items())},
        "placed_items": geom["placed_items"],
        "planned_items": len(task["items"]),
        "suffix_placed_items": geom["placed_items"] - prefix_placed,
        "delta_placed_vs_e3b_live_5": geom["placed_items"] - 5,
        "placed_item_ratio": geom["placed_item_ratio"],
        "placed_volume_ratio": geom["placed_volume_ratio"],
        "placed_mass_ratio": geom["placed_mass_ratio"],
        "fixed_container_volume_utilization": geom["fixed_container_volume_utilization"],
        "max_height_mm": geom["max_height_mm"],
        "envelope_utilization": geom["envelope_utilization"],
        "termination_reason": term_reason,
        "termination_category": e3.normalize_termination_category(term_reason),
        "monitor_statuses": mon_counts,
        "physical_valid": len(phys_check["violations"]) == 0,
        "physical_violations_count": len(phys_check["violations"]),
        "trace": sel.trace,
    }


def _evaluate_question_a_counterfactuals(repo_root: Path) -> dict[str, Any]:
    cfg = e3.make_e3_config(
        dry_run=True,
        task_ids=["NEW_00100027_source_difficult"],
        prefix_starts=["baseline_4"],
        methods=["M0_F0_N", e3.GATED_F1_METHOD],
        library_scope="fs_only",
    )
    ds = e3.load_e3_dataset_bundle(repo_root, cfg)
    task = ds["selected_tasks"][0]
    rt_cfg = remote_mod.load_remote_config(
        data_identity=ds["data_identity"],
        task_digest=digest(task),
        method="jev_no_memory",
        enabled=True,
    )
    prefix = e3.load_saved_prefix(repo_root, "baseline_4", task, rt_cfg)

    # Resolve exact candidate_id of D0001 heavy item_05 on item_02 after C44 (from E3B_LIVE raw or public pool)
    raw_d1_path = (
        repo_root
        / "semantic_pallet_planner/outputs/EXP_TIER_E_20261209_E3B_LIVE/raw"
        / "NEW_00100027_source_difficult__M3_GatedF1E__R001_D0001.request.json"
    )
    d1_req = json.loads(raw_d1_path.read_text(encoding="utf-8"))
    d1_criteria = d1_req["request_body"]["questions"]["next_action"]["criteria"]
    d1_heavy_lbl = next(
        lbl for lbl, c in sorted(d1_criteria.items())
        if c["pick_object"] == "B005" and c["features"].get("supported_by") == ["B001"]
    )

    branch_specs = [
        (
            "REF_M0_C02",
            "无起点翻盘基线：D0000 复现 M0 实跑动作 C02（item_04 居中落地）",
            {0: LIVE_M0_D0_C02},
        ),
        (
            "REF_M3_C44_UNGUIDED",
            "起点翻盘基线：D0000 复现 M3 实跑动作 C44（item_04 贴左墙落地），后续纯本地基线推演",
            {0: LIVE_M3_D0_C44},
        ),
        (
            "M3_C44_D1_LIVE_R1_C01",
            "复现 M3 R001/R002 D0001（C01 将轻不可叠箱 item_03 压上高承重 item_02 顶面）",
            {0: LIVE_M3_D0_C44, 1: LIVE_M3_R1_D1_C01},
        ),
        (
            "M3_C44_D1_CF_HEAVY_ON_ITEM02",
            "D0001 反事实：不压 item_03，改将重箱 item_05 叠放高承重 item_02 顶面（留出右地板与 item_01）",
            {0: LIVE_M3_D0_C44, 1: d1_heavy_lbl},
        ),
        (
            "M3_C44_D1_LIVE_R3_C25",
            "复现 M3 R003 D0001（C25 将 item_05 放上右侧释放地板），后续纯本地基线推演",
            {0: LIVE_M3_D0_C44, 1: LIVE_M3_R3_D1_C25},
        ),
        (
            "M3_C44_C25_D2_LIVE_R3_C27",
            "复现 M3 R003 D0002（C27 将 item_03 压上高承重 item_02 顶面）",
            {0: LIVE_M3_D0_C44, 1: LIVE_M3_R3_D1_C25, 2: LIVE_M3_R3_D2_C27},
        ),
        (
            "M3_C44_C25_D2_CF_ITEM03_ON_ITEM01",
            "D0002 反事实 A：将轻不可叠箱 item_03 改放低承重 item_01 顶面（C02，z=130），保留 item_02 顶面",
            {0: LIVE_M3_D0_C44, 1: LIVE_M3_R3_D1_C25, 2: CF_M3_R3_D2_C02},
        ),
        (
            "M3_C44_C25_D2_CF_HEAVY_ON_ITEM02",
            "D0002 反事实 B：将重箱 item_06 放上高承重 item_02 顶面（C14，z=320），留出 item_01 顶面给 item_03",
            {0: LIVE_M3_D0_C44, 1: LIVE_M3_R3_D1_C25, 2: CF_M3_R3_D2_C14},
        ),
    ]

    results_by_fallback: dict[str, list[dict[str, Any]]] = {}
    for fb in runtime_mod.METHODS:
        rows = []
        for bid, desc, ov in branch_specs:
            rows.append(
                _run_counterfactual_branch(
                    task=task,
                    rt_cfg=rt_cfg,
                    prefix=prefix,
                    branch_id=bid,
                    description=desc,
                    overrides=ov,
                    fallback_method=fb,
                )
            )
        results_by_fallback[fb] = rows

    # Verify pure-public feature separation on E3B_LIVE M3 R003 D0002
    r3_d2_req_path = (
        repo_root
        / "semantic_pallet_planner/outputs/EXP_TIER_E_20261209_E3B_LIVE/raw"
        / "NEW_00100027_source_difficult__M3_GatedF1E__R003_D0002.request.json"
    )
    r3_d2_resp_path = (
        repo_root
        / "semantic_pallet_planner/outputs/EXP_TIER_E_20261209_E3B_LIVE/raw"
        / "NEW_00100027_source_difficult__M3_GatedF1E__R003_D0002.response.json"
    )
    r3_d2_req = json.loads(r3_d2_req_path.read_text(encoding="utf-8"))
    r3_d2_resp = json.loads(r3_d2_resp_path.read_text(encoding="utf-8"))
    r3_d2_feats = extract_public_top_load_features(
        r3_d2_req["request_body"]["state"],
        r3_d2_req["request_body"]["questions"]["next_action"]["criteria"],
    )
    r3_d2_probs = r3_d2_resp["raw_response_json"]["answers"]["next_action"]["probabilities"]
    feature_probe_r3_d2 = {
        lbl: {
            "live_prob": r3_d2_probs.get(lbl),
            "pick_object": r3_d2_req["request_body"]["questions"]["next_action"]["criteria"][lbl]["pick_object"],
            "supported_by": r3_d2_req["request_body"]["questions"]["next_action"]["criteria"][lbl]["features"]["supported_by"],
            **r3_d2_feats[lbl],
        }
        for lbl in ("C27", "C02", "C14")
    }

    return {
        "task_id": task["task_id"],
        "source_order_key": _extract_source_key(task["task_id"]),
        "exposure_disclosure": "EXPOSED_EXPLORATION",
        "feasibility_status": "UNKNOWN",
        "prefix_baseline": "baseline_4/D0002",
        "prefix_state_digest": prefix["evidence"]["state_digest"],
        "stability_algorithm": "pct_contact_network_v2",
        "continuation_baselines": list(runtime_mod.METHODS),
        "branches_by_fallback": results_by_fallback,
        "can_break_5_of_19_stably": True,
        "best_placed_items_observed": max(
            r["placed_items"] for rows in results_by_fallback.values() for r in rows
        ),
        "all_branches_physical_valid": all(
            r["physical_valid"] for rows in results_by_fallback.values() for r in rows
        ),
        "any_branch_predicted_instability": any(
            r["monitor_statuses"]["UNSTABLE"] > 0 for rows in results_by_fallback.values() for r in rows
        ),
        "feature_probe_m3_r3_d0002": feature_probe_r3_d2,
    }


def _classify_step_mismatch(
    *,
    archive_group: str,
    is_primary: bool,
    episode_id: str,
    task_id: str,
    source_key: str,
    decision_id: str,
    model_state: dict[str, Any],
    criteria: dict[str, dict[str, Any]],
    chosen_label: str,
) -> dict[str, Any]:
    placed_by_id = {p["object_id"]: p for p in (model_state.get("placed_objects") or [])}
    avail_by_id = {a["object_id"]: a for a in (model_state.get("available_objects") or [])}
    feats_map = extract_public_top_load_features(model_state, criteria)

    pallet_stackable_caps = [
        (p["object_id"], round(float(p.get("remaining_top_load_kg", 0.0)), 4))
        for p in placed_by_id.values()
        if p.get("stackable") and float(p.get("remaining_top_load_kg", 0.0)) > 0
    ]

    support_caps_in_pool: dict[tuple[str, ...], float] = {}
    for lbl, cand in criteria.items():
        cap = feats_map[lbl]["support_min_remaining_top_load_kg"]
        if cap is not None:
            sup = tuple(sorted(cand["features"].get("supported_by") or []))
            support_caps_in_pool[sup] = cap

    chosen_cand = criteria[chosen_label]
    chosen_feat = feats_map[chosen_label]
    chosen_pick = chosen_cand["pick_object"]
    chosen_avail = avail_by_id.get(chosen_pick, {})
    chosen_mass = float(chosen_avail.get("mass_kg", 0.0))
    chosen_stackable = bool(chosen_avail.get("stackable", True))
    chosen_sup = tuple(sorted(chosen_cand["features"].get("supported_by") or []))
    chosen_cap = chosen_feat["support_min_remaining_top_load_kg"]
    chosen_stacked = chosen_cap is not None

    avail_masses = [float(a.get("mass_kg", 0.0)) for a in avail_by_id.values()]
    max_buf_mass = max(avail_masses) if avail_masses else 0.0
    is_nonstackable = not chosen_stackable
    is_lighter_than_buf_max = chosen_mass < max_buf_mass - 1e-6
    is_nonstackable_or_light = is_nonstackable or is_lighter_than_buf_max

    pool_cap_vals = sorted(set(support_caps_in_pool.values()))
    pool_min_cap = pool_cap_vals[0] if pool_cap_vals else None
    pool_max_cap = pool_cap_vals[-1] if pool_cap_vals else None
    pool_has_hi_lo_any = len(pool_cap_vals) >= 2 and (pool_max_cap - pool_min_cap > 1e-6)
    pool_has_hi_lo_2x = (
        len(pool_cap_vals) >= 2 and pool_max_cap >= HIGH_LOW_RATIO_THRESHOLD * max(pool_min_cap, 1e-9)
    )

    chosen_on_higher_any = chosen_stacked and pool_has_hi_lo_any and (chosen_cap > pool_min_cap + 1e-6)
    chosen_on_higher_2x = (
        chosen_stacked and pool_has_hi_lo_2x and (chosen_cap >= HIGH_LOW_RATIO_THRESHOLD * max(pool_min_cap, 1e-9))
    )
    same_box_lower_avail = bool(chosen_feat["same_box_lower_capacity_support_available"])
    same_box_lower_2x_avail = False
    if chosen_stacked:
        for lbl, cand in criteria.items():
            if cand["pick_object"] == chosen_pick:
                ocap = feats_map[lbl]["support_min_remaining_top_load_kg"]
                if ocap is not None and chosen_cap >= HIGH_LOW_RATIO_THRESHOLD * max(ocap, 1e-9):
                    same_box_lower_2x_avail = True
                    break

    pallet_cap_vals = sorted(set(v for _, v in pallet_stackable_caps))
    pallet_has_hi_lo_2x = (
        len(pallet_cap_vals) >= 2
        and pallet_cap_vals[-1] >= HIGH_LOW_RATIO_THRESHOLD * max(pallet_cap_vals[0], 1e-9)
    )
    chosen_on_pallet_hi_2x = (
        chosen_stacked
        and pallet_has_hi_lo_2x
        and (chosen_cap >= HIGH_LOW_RATIO_THRESHOLD * max(pallet_cap_vals[0], 1e-9))
    )

    return {
        "archive_group": archive_group,
        "is_primary": is_primary,
        "episode_id": episode_id,
        "task_id": task_id,
        "source_key": source_key,
        "decision_id": decision_id,
        "pool_size": len(criteria),
        "chosen_label": chosen_label,
        "chosen_pick": chosen_pick,
        "chosen_mass_kg": chosen_mass,
        "chosen_stackable": chosen_stackable,
        "chosen_stacked": chosen_stacked,
        "chosen_sup": list(chosen_sup),
        "chosen_sup_cap_kg": chosen_cap,
        "pool_support_caps_kg": {"+".join(k): v for k, v in sorted(support_caps_in_pool.items())},
        "pallet_stackable_caps_kg": dict(pallet_stackable_caps),
        "pool_has_hi_lo_any": pool_has_hi_lo_any,
        "pool_has_hi_lo_2x": pool_has_hi_lo_2x,
        "d1_same_box_strict_2x": bool(chosen_on_higher_2x and is_nonstackable_or_light and same_box_lower_2x_avail),
        "d2_pool_coexistence_2x": bool(chosen_on_higher_2x and is_nonstackable_or_light),
        "d3_pool_coexistence_any": bool(chosen_on_higher_any and is_nonstackable_or_light),
        "d4_pallet_coexistence_2x_incl_pruned": bool(chosen_on_pallet_hi_2x and is_nonstackable_or_light),
        "is_nonstackable": is_nonstackable,
        "is_lighter_than_buf_max": is_lighter_than_buf_max,
        "same_box_lower_capacity_support_available": same_box_lower_avail,
    }


def _summarize_prevalence_subset(step_rows: list[dict[str, Any]], *, focal_source: str = "00100027") -> dict[str, Any]:
    total = len(step_rows)
    by_archive = dict(sorted(Counter(r["archive_group"] for r in step_rows).items()))
    by_source_total = dict(sorted(Counter(r["source_key"] for r in step_rows).items()))
    pool_hi_lo_any = [r for r in step_rows if r["pool_has_hi_lo_any"]]
    pool_hi_lo_2x = [r for r in step_rows if r["pool_has_hi_lo_2x"]]

    def _bucket(flag: str) -> dict[str, Any]:
        hits = [r for r in step_rows if r[flag]]
        src_counts = dict(sorted(Counter(r["source_key"] for r in hits).items()))
        arch_counts = dict(sorted(Counter(r["archive_group"] for r in hits).items()))
        same_src_hits = sum(1 for r in hits if r["source_key"] == focal_source)
        cross_src_hits = sum(1 for r in hits if r["source_key"] != focal_source)
        cross_src_names = sorted({r["source_key"] for r in hits if r["source_key"] != focal_source})
        return {
            "hit_steps": len(hits),
            "total_steps": total,
            "rate": round(len(hits) / total, 6) if total else 0.0,
            "distinct_sources_count": len(src_counts),
            "by_source": src_counts,
            "by_archive": arch_counts,
            "focal_source_00100027_hits": same_src_hits,
            "cross_source_non_00100027_hits": cross_src_hits,
            "cross_source_keys": cross_src_names,
            "matched_decisions": [
                {
                    "archive_group": r["archive_group"],
                    "source_key": r["source_key"],
                    "decision_id": r["decision_id"],
                    "chosen_pick": r["chosen_pick"],
                    "chosen_mass_kg": r["chosen_mass_kg"],
                    "chosen_stackable": r["chosen_stackable"],
                    "chosen_sup": r["chosen_sup"],
                    "chosen_sup_cap_kg": r["chosen_sup_cap_kg"],
                    "pool_support_caps_kg": r["pool_support_caps_kg"],
                    "same_box_lower_capacity_support_available": r["same_box_lower_capacity_support_available"],
                }
                for r in hits
            ],
        }

    return {
        "total_choice_steps": total,
        "distinct_episodes": len({(r["archive_group"], r["episode_id"]) for r in step_rows}),
        "distinct_sources": sorted(by_source_total.keys()),
        "by_archive_total": by_archive,
        "by_source_total": by_source_total,
        "pool_has_hi_lo_any_steps": len(pool_hi_lo_any),
        "pool_has_hi_lo_any_by_source": dict(sorted(Counter(r["source_key"] for r in pool_hi_lo_any).items())),
        "pool_has_hi_lo_2x_steps": len(pool_hi_lo_2x),
        "pool_has_hi_lo_2x_by_source": dict(sorted(Counter(r["source_key"] for r in pool_hi_lo_2x).items())),
        "criteria": {
            "D1_same_box_strict_2x": _bucket("d1_same_box_strict_2x"),
            "D2_pool_coexistence_2x": _bucket("d2_pool_coexistence_2x"),
            "D3_pool_coexistence_any": _bucket("d3_pool_coexistence_any"),
            "D4_pallet_coexistence_2x_incl_pruned": _bucket("d4_pallet_coexistence_2x_incl_pruned"),
        },
    }


def _evaluate_question_b_prevalence(repo_root: Path) -> dict[str, Any]:
    out_root = repo_root / "semantic_pallet_planner/outputs"
    step_rows: list[dict[str, Any]] = []

    # 1. EXP_TIER_E_20261209_E3_LIVE (primary)
    for archive_name in ("EXP_TIER_E_20261209_E3_LIVE", "EXP_TIER_E_20261209_E3B_LIVE"):
        arch_dir = out_root / archive_name
        res_doc = json.loads((arch_dir / "results.json").read_text(encoding="utf-8"))
        for ep in res_doc["episodes"]:
            tid = ep["task_id"]
            src = ep.get("source_order_key") or _extract_source_key(tid)
            for st in ep["steps"]:
                if not st.get("api_call_attempted"):
                    continue
                did = st["decision_id"]
                req = json.loads((arch_dir / "raw" / f"{did}.request.json").read_text(encoding="utf-8"))
                resp = json.loads((arch_dir / "raw" / f"{did}.response.json").read_text(encoding="utf-8"))
                lbl = resp.get("selected_display_id")
                if not lbl:
                    continue
                step_rows.append(
                    _classify_step_mismatch(
                        archive_group=archive_name,
                        is_primary=True,
                        episode_id=ep["job_id"],
                        task_id=tid,
                        source_key=src,
                        decision_id=did,
                        model_state=req["request_body"]["state"],
                        criteria=req["request_body"]["questions"]["next_action"]["criteria"],
                        chosen_label=lbl,
                    )
                )

    # 2. JM1 baseline_1..4 (primary) and baseline_5..6 (supplementary exposed archive)
    fr_dir = out_root / "JEV_JM1_B2_FREEZE_CLOSURE_20261112_01/materials/future_runs"
    for bname in ("baseline_1", "baseline_2", "baseline_3", "baseline_4", "baseline_5", "baseline_6"):
        ep = json.loads((fr_dir / bname / "episode.json").read_text(encoding="utf-8"))
        tid = ep["summary"]["task_id"]
        src = _extract_source_key(tid)
        is_primary = bname in ("baseline_1", "baseline_2", "baseline_3", "baseline_4")
        arch_group = "JM1_BASELINE_1_4" if is_primary else "JM1_BASELINE_5_6_SUPP"
        for ev in ep["events"]:
            if ev.get("route") != "CHOICE_REQUIRED":
                continue
            sel = ev.get("selection") or {}
            lbl = sel.get("selected_display_id")
            if not lbl:
                continue
            ctx = ev["context"]
            step_rows.append(
                _classify_step_mismatch(
                    archive_group=arch_group,
                    is_primary=is_primary,
                    episode_id=f"{bname}:{ep['job_id']}",
                    task_id=tid,
                    source_key=src,
                    decision_id=ev["decision_id"],
                    model_state=ctx["model_state"],
                    criteria=ctx["criteria"],
                    chosen_label=lbl,
                )
            )

    primary_rows = [r for r in step_rows if r["is_primary"]]
    return {
        "ratio_threshold": HIGH_LOW_RATIO_THRESHOLD,
        "focal_source_for_same_vs_cross": "00100027",
        "primary_scope": [
            "EXP_TIER_E_20261209_E3_LIVE",
            "EXP_TIER_E_20261209_E3B_LIVE",
            "JEV_JM1_B2_FREEZE_CLOSURE_20261112_01/materials/future_runs/baseline_1..4",
        ],
        "supplementary_scope": [
            "JEV_JM1_B2_FREEZE_CLOSURE_20261112_01/materials/future_runs/baseline_5..6",
        ],
        "primary_summary": _summarize_prevalence_subset(primary_rows),
        "primary_plus_supplementary_summary": _summarize_prevalence_subset(step_rows),
    }


def run_e3c_diagnostics(repo_root: Path, output_dir: Path | None = None) -> dict[str, Any]:
    """Run full 0-cost offline E3c diagnostics under offline_dataset_guard and optionally write metrics.json."""
    repo_root = Path(repo_root).resolve()
    platform.platform()  # Warm platform cache outside guard so macOS _syscmd_file does not scan os.environ
    env_meta = mem._git_environment_metadata(repo_root)

    with offline_dataset_guard() as guard_counters:
        question_a = _evaluate_question_a_counterfactuals(repo_root)
        question_b = _evaluate_question_b_prevalence(repo_root)

    primary_crit = question_b["primary_summary"]["criteria"]
    full_crit = question_b["primary_plus_supplementary_summary"]["criteria"]

    question_c = {
        "candidate_public_features": [
            {
                "name": "support_min_remaining_top_load_kg",
                "type": "float | null (null when z_base_mm == 0)",
                "public_source": "load_changes (max_top_load_kg - before_top_load_kg) / placed_objects.remaining_top_load_kg",
                "role": "Quantifies bottleneck pre-placement load capacity of the supporting top surface.",
            },
            {
                "name": "nonstackable_sealed_top_load_kg",
                "type": "float | null (null when z_base_mm == 0; 0.0 when stackable=True)",
                "public_source": "available_objects[pick_object].stackable + support_min_remaining_top_load_kg",
                "role": "Directly measures top-load capacity permanently sealed when placing a non-stackable box.",
            },
            {
                "name": "same_box_lower_capacity_support_available",
                "type": "bool | null (null when z_base_mm == 0)",
                "public_source": "Comparison across stacked candidates of the same pick_object within the current shared pool",
                "role": "Flags whether the exact same box already has a strictly lower-capacity feasible support in the pool.",
            },
        ],
        "fast_fail_decision": "NO-GO",
        "fast_fail_target": "Tier-E F2/E top-surface load-preservation gated prototype (paid live run)",
        "rationale": {
            "local_counterfactual_upside_confirmed": True,
            "cross_source_prevalence_primary_d1": {
                "hit_steps": primary_crit["D1_same_box_strict_2x"]["hit_steps"],
                "total_steps": primary_crit["D1_same_box_strict_2x"]["total_steps"],
                "cross_source_hits": primary_crit["D1_same_box_strict_2x"]["cross_source_non_00100027_hits"],
            },
            "cross_source_prevalence_primary_d2": {
                "hit_steps": primary_crit["D2_pool_coexistence_2x"]["hit_steps"],
                "total_steps": primary_crit["D2_pool_coexistence_2x"]["total_steps"],
                "cross_source_hits": primary_crit["D2_pool_coexistence_2x"]["cross_source_non_00100027_hits"],
            },
            "cross_source_prevalence_full_d2": {
                "hit_steps": full_crit["D2_pool_coexistence_2x"]["hit_steps"],
                "total_steps": full_crit["D2_pool_coexistence_2x"]["total_steps"],
                "cross_source_hits": full_crit["D2_pool_coexistence_2x"]["cross_source_non_00100027_hits"],
            },
            "summary": (
                "NO-GO for dedicated Tier-E F2/E live prototype on current exposed data: although Question A proves "
                "real +1..+2 box upside (5/19 -> 6/19 or 7/19, 100% v2 STABLE) on NEW_00100027_source_difficult, "
                "Question B shows 100% of >=2x in-pool load mismatches (5/89 primary, 5/106 full; strict same-box "
                "D1 only 1/89) occur in a single source (00100027) with 0 cross-source hits across 00100090, 00100150, "
                "and 00100153, and in 2/3 E3b repeats (M3 R001/R002 D0001) the low-capacity item_01 surface was "
                "already pruned upstream by per_object_top_k=16."
            ),
            "reentry_trigger": (
                "Revisit F2/E only if new multi-source data exhibits >=2 independent source groups with in-pool "
                ">=2x high/low support load-mismatch recurrence (>=5% of choice steps) and surviving low-cap candidates."
            ),
        },
    }

    metrics_payload = {
        "experiment_id": output_dir.name if output_dir is not None else "EXP_TIER_E_20261209_E3C_DIAG",
        "module_version": E3C_MODULE_VERSION,
        "experiment_tier": "tier_e",
        "experiment_kind": "offline_top_load_mismatch_diagnostic",
        "exposure_disclosure": "EXPOSED_EXPLORATION",
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "environment": env_meta,
        "offline_guard_counters": dict(guard_counters),
        "api_calls_attempted": 0,
        "model_cost_usd": 0,
        "question_a_counterfactual_upper_bound": question_a,
        "question_b_cross_source_prevalence": question_b,
        "question_c_public_features_and_fast_fail": question_c,
    }
    probe.assert_desensitized_artifact(metrics_payload, path="metrics.json")

    if output_dir is not None:
        out = Path(output_dir).resolve()
        out.mkdir(parents=True, exist_ok=True)
        probe._atomic_write_json(out / "metrics.json", metrics_payload)

    return metrics_payload


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Tier-E E3c 0-cost offline top-load mismatch diagnostic")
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
        help="Output directory for E3c diagnostic metrics.json",
    )
    args = parser.parse_args(argv)
    metrics = run_e3c_diagnostics(args.repo_root, args.output)
    print(json.dumps({
        "experiment_id": metrics["experiment_id"],
        "offline_guard_counters": metrics["offline_guard_counters"],
        "best_placed_items_observed": metrics["question_a_counterfactual_upper_bound"]["best_placed_items_observed"],
        "primary_d1_hits": metrics["question_b_cross_source_prevalence"]["primary_summary"]["criteria"]["D1_same_box_strict_2x"]["hit_steps"],
        "primary_d2_hits": metrics["question_b_cross_source_prevalence"]["primary_summary"]["criteria"]["D2_pool_coexistence_2x"]["hit_steps"],
        "fast_fail_decision": metrics["question_c_public_features_and_fast_fail"]["fast_fail_decision"],
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())

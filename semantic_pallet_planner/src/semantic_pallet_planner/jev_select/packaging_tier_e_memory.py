"""Tier-E parameterized experience library, two-stage gated retrieval, and offline replay.

Strictly adheres to the two-tier collaboration standard (Tier-E / Tier-P) and 4 public redlines:
1. Public observable boundary only: rejects future arrivals, private task/order metadata,
   reference/witness actions, selection probabilities, outcomes, and PCT pre-assessments.
2. Full denominator & negative/counterexample retention: empty pools, singletons, neutral
   and negative archive boundaries are preserved without filtering.
3. Zero implicit retries & explicit budget ceiling: enforces max_retries == 0 and explicit
   max_sends bounds; offline replay performs 0 network calls and 0 credential reads.
4.Parameterized JSON config without closed-schema proliferation or code_snapshot/ copies.
"""
from __future__ import annotations

import argparse
import copy
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import json
import math
from pathlib import Path
import platform
import re
import subprocess
import sys
from typing import Any

from . import packaging_fs_geometry as fs_geom
from . import packaging_scenario_features as scenario
from .contracts import JevSelectError, canonical, digest

MODULE_VERSION = "jev_tier_e_gated_memory_v1"
ALIGNED_TEMPLATE = "compact_aligned_v2"
ALIGNED_FLOOR_KEYS = ("floor_fit_deficit_vs_box_best", "is_floor_fit_dominated")

PUBLIC_ONLINE_STATE_KEYS = frozenset({
    "units",
    "coordinate_convention",
    "container",
    "assumptions",
    "placed_objects",
    "available_objects",
    "buffer",
    "objective",
    "memories",
    "packaging_top_load_limit_enabled",
})
PUBLIC_ONLINE_CRITERIA_KEYS = frozenset({
    "pick_object",
    "pose",
    "oriented_size_mm",
    "features",
    "load_changes",
})
PUBLIC_SAVED_STATE_KEYS = frozenset({"container", "buffer", "placed_objects"})
PUBLIC_SAVED_OBJECT_KEYS = frozenset({
    "item_id",
    "size_mm",
    "mass_kg",
    "max_top_load_kg",
    "stackable",
    "pose",
    "oriented_size_mm",
    "area_current_top_load_kg",
    "area_remaining_top_load_kg",
})
PUBLIC_SAVED_POOL_ROW_KEYS = frozenset({
    "candidate_fingerprint",
    "candidate_id",
    "candidate_digest",
    "frozen_candidate",
    "ems",
    "geometry_score_components",
    "load",
    "oriented_size_mm",
    "physical_rejection_reasons",
    "physical_valid",
    "pick_item_id",
    "pose",
    "resulting_geometry",
    "support",
})

FORBIDDEN_PRIVATE_KEYS = frozenset({
    "task_id",
    "source_order_key",
    "source_group",
    "future_items",
    "unarrived_items",
    "items",
    "arrival_stream",
    "reference_policy",
    "reference_action",
    "alternative_action",
    "reference_after",
    "witness",
    "feasibility_status",
    "pct",
    "pct_status",
    "pct_result",
    "reaction_forces",
    "contact_network",
    "stability_label",
    "stability_result",
    "monitor_result",
    "probabilities",
    "selected_candidate_id",
    "selected_display_id",
    "outcome",
    "test_score",
    "api_key",
    "authorization",
})

LEGACY_9D_FEATURES = (
    "buffer_fill",
    "placed_fill",
    "mean_length",
    "mean_width",
    "mean_height",
    "mean_mass",
    "mean_capacity",
    "stackable_fraction",
    "candidate_height",
)

TIER_E_FEATURE_WEIGHTS: dict[str, float] = {
    "buffer_fill": 0.6,
    "placed_fill": 1.6,
    "placed_footprint_coverage": 1.4,
    "placed_height_ratio": 1.2,
    "buffer_mean_footprint_ratio": 1.4,
    "buffer_max_footprint_ratio": 1.4,
    "buffer_footprint_spread_ratio": 0.8,
    "buffer_height_spread_ratio": 0.8,
    "buffer_top_load_spread_scaled": 0.8,
    "buffer_mean_height_ratio": 1.0,
    "buffer_mean_mass_scaled": 0.8,
    "buffer_effective_top_load_scaled": 0.9,
    "buffer_stackable_fraction": 1.0,
    "candidate_floor_fraction": 0.4,
    "candidate_mean_resulting_height_ratio": 1.0,
    "placed_remaining_top_load_scaled": 0.8,
}

LEAKAGE_PATTERNS = (
    (re.compile(r"\bC\d{2,3}\b"), "HARDCODED_CXX_LABEL"),
    (re.compile(r"\bE2_[0-9a-fA-F]{6,}\b"), "INTERNAL_CANDIDATE_ID"),
    (re.compile(r"\bitem_\d+\b"), "PRIVATE_ITEM_ID"),
    (re.compile(r"\b(?:pick|choose|select)\s+(?:the\s+)?(?:first|second|third)\b", re.I), "RANK_SHORTCUT"),
    (re.compile(r"\brank\s*#?\s*[123]\b", re.I), "RANK_SHORTCUT"),
    (re.compile(r"选第[一二三123]"), "RANK_SHORTCUT"),
    (re.compile(r"\bPCT\b|pct_contact_network|pct_exact_pose|reaction_force", re.I), "PCT_DIAGNOSTIC_LEAK"),
    (re.compile(r"\(\s*-?\d+(?:\.\d+)?\s*,\s*-?\d+(?:\.\d+)?\s*\)"), "RAW_COORDINATE_TARGET"),
)

PRESET_CONFIGS: dict[str, dict[str, Any]] = {
    "G0_legacy_r0_opening": {
        "experiment_tier": "tier_e",
        "experiment_kind": "offline_retrieval_replay",
        "preset_name": "G0_legacy_r0_opening",
        "library_scope": "opening_only",
        "scoring_mode": "legacy_9d_historical_index",
        "distance_alpha": 1.0,
        "min_score": 0.50,
        "max_key_feature_gap": None,
        "enable_stage_gate": False,
        "enable_tradeoff_gate": False,
        "exclude_same_source": False,
        "top_k": 1,
        "max_injected_bytes": 16000,
        "injection_template": "legacy_verbose_json",
        "load_scale_kg": 50.0,
        "enable_fs_geometry": True,
        "max_sends": 0,
        "max_retries": 0,
        "allow_network": False,
        "redact_credentials": True,
    },
    "G1_unified_soft_086_opening": {
        "experiment_tier": "tier_e",
        "experiment_kind": "offline_retrieval_replay",
        "preset_name": "G1_unified_soft_086_opening",
        "library_scope": "opening_only",
        "scoring_mode": "legacy_9d_full_pool",
        "distance_alpha": 1.0,
        "min_score": 0.86,
        "max_key_feature_gap": None,
        "enable_stage_gate": False,
        "enable_tradeoff_gate": False,
        "exclude_same_source": False,
        "top_k": 1,
        "max_injected_bytes": 16000,
        "injection_template": "legacy_verbose_json",
        "load_scale_kg": 50.0,
        "enable_fs_geometry": True,
        "max_sends": 0,
        "max_retries": 0,
        "allow_network": False,
        "redact_credentials": True,
    },
    "G2_gated_compact_opening": {
        "experiment_tier": "tier_e",
        "experiment_kind": "offline_retrieval_replay",
        "preset_name": "G2_gated_compact_opening",
        "library_scope": "opening_only",
        "scoring_mode": "tier_e_weighted",
        "distance_alpha": 1.2,
        "min_score": 0.86,
        "max_key_feature_gap": 0.30,
        "enable_stage_gate": True,
        "enable_tradeoff_gate": True,
        "exclude_same_source": False,
        "top_k": 1,
        "max_injected_bytes": 1600,
        "injection_template": "compact_structured_v1",
        "load_scale_kg": 50.0,
        "enable_fs_geometry": True,
        "max_sends": 0,
        "max_retries": 0,
        "allow_network": False,
        "redact_credentials": True,
    },
    "G2_gated_compact_full": {
        "experiment_tier": "tier_e",
        "experiment_kind": "offline_retrieval_replay",
        "preset_name": "G2_gated_compact_full",
        "library_scope": "full_tier_e",
        "scoring_mode": "tier_e_weighted",
        "distance_alpha": 1.2,
        "min_score": 0.86,
        "max_key_feature_gap": 0.30,
        "enable_stage_gate": True,
        "enable_tradeoff_gate": True,
        "exclude_same_source": False,
        "top_k": 1,
        "max_injected_bytes": 1600,
        "injection_template": "compact_structured_v1",
        "load_scale_kg": 50.0,
        "enable_fs_geometry": True,
        "max_sends": 0,
        "max_retries": 0,
        "allow_network": False,
        "redact_credentials": True,
    },
    "G2_gated_compact_full_cross_source": {
        "experiment_tier": "tier_e",
        "experiment_kind": "offline_retrieval_replay",
        "preset_name": "G2_gated_compact_full_cross_source",
        "library_scope": "full_tier_e",
        "scoring_mode": "tier_e_weighted",
        "distance_alpha": 1.2,
        "min_score": 0.86,
        "max_key_feature_gap": 0.30,
        "enable_stage_gate": True,
        "enable_tradeoff_gate": True,
        "exclude_same_source": True,
        "top_k": 1,
        "max_injected_bytes": 1600,
        "injection_template": "compact_structured_v1",
        "load_scale_kg": 50.0,
        "enable_fs_geometry": True,
        "max_sends": 0,
        "max_retries": 0,
        "allow_network": False,
        "redact_credentials": True,
    },
    "G3_gated_pool_cue_full": {
        "experiment_tier": "tier_e",
        "experiment_kind": "offline_retrieval_replay",
        "preset_name": "G3_gated_pool_cue_full",
        "library_scope": "full_tier_e",
        "scoring_mode": "tier_e_weighted",
        "distance_alpha": 1.2,
        "min_score": 0.86,
        "max_key_feature_gap": 0.30,
        "enable_stage_gate": True,
        "enable_tradeoff_gate": True,
        "exclude_same_source": False,
        "top_k": 1,
        "max_injected_bytes": 1600,
        "injection_template": "compact_with_public_pool_cue_v1",
        "load_scale_kg": 50.0,
        "enable_fs_geometry": True,
        "max_sends": 0,
        "max_retries": 0,
        "allow_network": False,
        "redact_credentials": True,
    },
}


class TierEMemoryError(JevSelectError):
    """Deterministic refusal for public-boundary, card-hygiene, or budget violations."""


def require(condition: bool, code: str, detail: str | None = None) -> None:
    if not condition:
        raise TierEMemoryError(code, detail)


def resolve_repo_path(repo_root: Path, raw_path: str | Path) -> Path:
    """Resolve historical relative or cross-machine '/home/cyw/NBU_Papper/...' paths portably."""
    text = Path(raw_path).as_posix()
    marker = "semantic_pallet_planner/outputs/"
    if marker in text:
        return repo_root / marker / text.split(marker, 1)[1]
    p = Path(text)
    if p.is_absolute():
        return p
    return repo_root / p


def _scan_forbidden_keys(obj: Any, *, path: str = "root") -> None:
    if isinstance(obj, dict):
        for k, v in obj.items():
            key_str = str(k)
            lower = key_str.lower()
            if key_str in FORBIDDEN_PRIVATE_KEYS or any(
                tok in lower for tok in ("future_", "pct_", "witness", "api_key", "secret", "reference_action")
            ):
                raise TierEMemoryError("NONPUBLIC_INPUT_LEAKAGE", f"{path}.{key_str}")
            _scan_forbidden_keys(v, path=f"{path}.{key_str}")
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            _scan_forbidden_keys(item, path=f"{path}[{idx}]")


def assert_no_action_leakage(payload: Any) -> None:
    """Guarantee rendered experience text never leaks Cxx, internal IDs, ranks, coords, or PCT."""
    serialized = payload if isinstance(payload, str) else canonical(payload)
    for pattern, reason in LEAKAGE_PATTERNS:
        match = pattern.search(serialized)
        if match is not None:
            raise TierEMemoryError("ACTION_OR_PRIVATE_LEAKAGE_IN_EXPERIENCE", f"{reason}:{match.group(0)}")


def validate_retrieval_config(config: dict[str, Any]) -> dict[str, Any]:
    """Validate parameterized config and enforce Redline R3 (max_retries=0 & budget ceiling)."""
    require(isinstance(config, dict), "INVALID_CONFIG_TYPE")
    cfg = copy.deepcopy(config)
    require(cfg.get("experiment_tier") in ("tier_e", "tier_p"), "INVALID_EXPERIMENT_TIER")
    require(cfg.get("max_retries") == 0, "IMPLICIT_RETRY_FORBIDDEN")
    require(cfg.get("redact_credentials") is True, "CREDENTIAL_REDACTION_REQUIRED")
    max_sends = cfg.get("max_sends")
    require(type(max_sends) is int and max_sends >= 0, "INVALID_MAX_SENDS")
    if cfg["experiment_tier"] == "tier_e":
        require(max_sends <= 60, "TIER_E_BUDGET_EXCEEDS_60_CALLS")
    if cfg.get("allow_network") is False:
        require(max_sends == 0, "OFFLINE_MODE_REQUIRES_ZERO_SENDS")
    require(cfg.get("scoring_mode") in (
        "legacy_9d_historical_index",
        "legacy_9d_full_pool",
        "tier_e_weighted",
    ), "UNKNOWN_SCORING_MODE")
    min_score = cfg.get("min_score")
    require(
        type(min_score) in (int, float) and math.isfinite(min_score) and 0.0 <= min_score <= 1.0,
        "INVALID_MIN_SCORE",
    )
    gap = cfg.get("max_key_feature_gap")
    require(
        gap is None or (type(gap) in (int, float) and math.isfinite(gap) and 0.0 < gap <= 1.0),
        "INVALID_MAX_KEY_GAP",
    )
    upper_advantage = cfg.get("max_upper_geometry_advantage")
    require(upper_advantage is None or (
        type(upper_advantage) in (int, float) and math.isfinite(upper_advantage) and upper_advantage >= 0
    ), "INVALID_MAX_UPPER_GEOMETRY_ADVANTAGE")
    top_k = cfg.get("top_k", 1)
    require(type(top_k) is int and 1 <= top_k <= 3, "INVALID_TOP_K")
    require(cfg.get("injection_template") in (
        "legacy_verbose_json",
        "compact_structured_v1",
        "compact_with_public_pool_cue_v1",
        ALIGNED_TEMPLATE,
    ), "UNKNOWN_INJECTION_TEMPLATE")
    if cfg["injection_template"] == ALIGNED_TEMPLATE:
        require(cfg.get("library_scope") == "fs_only" and cfg.get("exclude_same_source") is True
                and cfg.get("max_upper_geometry_advantage") == 0.0 and cfg["min_score"] == 0.86
                and cfg.get("scoring_mode") == "tier_e_weighted"
                and cfg.get("enable_stage_gate") is True and cfg.get("enable_tradeoff_gate") is True
                and cfg.get("enable_fs_geometry") is True and cfg.get("max_injected_bytes", 1601) <= 1600,
                "ALIGNED_FLOOR_GATE_CONTRACT_REQUIRED")
    return cfg


def make_retrieval_config(preset: str = "G2_gated_compact_full", **overrides: Any) -> dict[str, Any]:
    require(preset in PRESET_CONFIGS, "UNKNOWN_CONFIG_PRESET", preset)
    merged = copy.deepcopy(PRESET_CONFIGS[preset])
    merged.update(overrides)
    return validate_retrieval_config(merged)


def _evaluate_fs_on_scenario_input(scenario_input: dict[str, Any], *, enable_fs: bool) -> dict[str, Any]:
    """Run exact rational 2D floor geometry analysis on public scenario input without private IDs."""
    pool = scenario_input["pool"] or []
    state = scenario_input["state"]
    floor_actions = [a for a in pool if a["pose"]["z_base_mm"] == 0]
    if not enable_fs or len(floor_actions) < 2 or len(state["buffer"]) < 2:
        return {
            "status": "SKIPPED" if not enable_fs else "NOT_APPLICABLE",
            "floor_candidate_count": len(floor_actions),
            "strict_pair_count": 0,
            "distinct_boxes_with_strict_fs": 0,
            "max_fit_count": 0,
            "min_dominated_fit_count": 0,
            "max_fit_gain": 0,
            "_internal_fit_counts": {},
            "_internal_dominated_ids": [],
            "_internal_dominator_ids": [],
        }
    c = state["container"]
    fs_req = {
        "version": fs_geom.JM_FS_INPUT,
        "coordinate": fs_geom.COORDINATE,
        "precision": "SAVED_LEXEMES",
        "state": {
            "container": {k: c[k] for k in ("length_mm", "width_mm", "max_height_mm")},
            "buffer": [{"item_id": o["item_id"], "size_mm": o.get("size_mm")} for o in state["buffer"]],
            "placed_objects": [
                {
                    "item_id": o["item_id"],
                    "size_mm": o.get("size_mm"),
                    "pose": o.get("pose"),
                    "oriented_size_mm": o.get("oriented_size_mm"),
                }
                for o in state["placed_objects"]
            ],
        },
        "pool": [
            {k: a[k] for k in ("candidate_id", "pick_item_id", "pose", "oriented_size_mm")}
            for a in pool
        ],
        "descriptor_scope": {"mode": "FULL_POOL", "contrast": None},
        "provenance": {"state_sha256": "0" * 64, "pool_sha256": "0" * 64},
    }
    raw = json.dumps(fs_geom.normalize(fs_req), sort_keys=True, separators=(",", ":")).encode("utf-8")
    evaluated = fs_geom.evaluate(raw, expected_sha256=fs_geom.sha(raw))["semantic"]
    if evaluated["status"] != "VALUE":
        return {
            "status": evaluated["status"],
            "floor_candidate_count": len(floor_actions),
            "strict_pair_count": 0,
            "distinct_boxes_with_strict_fs": 0,
            "max_fit_count": 0,
            "min_dominated_fit_count": 0,
            "max_fit_gain": 0,
            "_internal_fit_counts": {},
            "_internal_dominated_ids": [],
            "_internal_dominator_ids": [],
        }

    actions_by_id = {a["candidate_id"]: a for a in pool}
    fit_by_id = {
        row["candidate_id"]: set(row["fit_ids"] or [])
        for row in evaluated["actions"]
        if row["status"] == "VALUE"
    }
    strict_pairs = 0
    boxes_with_strict: set[str] = set()
    dominated_ids: set[str] = set()
    dominator_ids: set[str] = set()
    max_fit_gain = 0
    for cid_low, fit_low in fit_by_id.items():
        a_low = actions_by_id[cid_low]
        for cid_high, fit_high in fit_by_id.items():
            if cid_low == cid_high:
                continue
            a_high = actions_by_id[cid_high]
            if (
                a_low["pick_item_id"] == a_high["pick_item_id"]
                and a_low["pose"]["yaw_deg"] == a_high["pose"]["yaw_deg"]
                and a_low["pose"] != a_high["pose"]
                and fit_high > fit_low
            ):
                strict_pairs += 1
                boxes_with_strict.add(a_low["pick_item_id"])
                dominated_ids.add(cid_low)
                dominator_ids.add(cid_high)
                max_fit_gain = max(max_fit_gain, len(fit_high) - len(fit_low))

    pareto_dominators = sorted(dominator_ids - dominated_ids)
    max_fit_count = max((len(fit_by_id[cid]) for cid in dominator_ids), default=0)
    min_dom_fit = min((len(fit_by_id[cid]) for cid in dominated_ids), default=0)
    return {
        "status": "VALUE",
        "floor_candidate_count": len(fit_by_id),
        "strict_pair_count": strict_pairs,
        "distinct_boxes_with_strict_fs": len(boxes_with_strict),
        "max_fit_count": max_fit_count,
        "min_dominated_fit_count": min_dom_fit,
        "max_fit_gain": max_fit_gain,
        "_internal_fit_counts": {cid: len(f) for cid, f in sorted(fit_by_id.items())},
        "_internal_dominated_ids": sorted(dominated_ids),
        "_internal_dominator_ids": pareto_dominators,
    }


def _build_query_from_scenario_input(
    scenario_input: dict[str, Any],
    *,
    buffer_capacity: int = 3,
    route: str | None = None,
    enable_fs_geometry: bool = True,
    load_scale_kg: float = 50.0,
) -> dict[str, Any]:
    require(buffer_capacity > 0 and load_scale_kg > 0, "INVALID_QUERY_SCALE")
    pool = scenario_input["pool"] or []
    inferred_route = (
        "STOP_NO_PHYSICAL_CANDIDATE"
        if len(pool) == 0
        else "SINGLETON_BYPASS"
        if len(pool) == 1
        else "CHOICE_REQUIRED"
    )
    actual_route = inferred_route if route is None else route
    if len(pool) == 0 or not scenario_input["state"]["buffer"]:
        return {
            "version": MODULE_VERSION,
            "is_empty_pool": True,
            "route": actual_route,
            "stage": "NONEMPTY" if scenario_input["state"]["placed_objects"] else "OPENING",
            "legacy_9d": None,
            "tier_e_features": None,
            "structural_indicators": {
                "stage": "NONEMPTY" if scenario_input["state"]["placed_objects"] else "OPENING",
                "placed_count": len(scenario_input["state"]["placed_objects"]),
                "buffer_count": len(scenario_input["state"]["buffer"]),
                "candidate_count": len(pool),
                "candidate_distinct_box_count": 0,
                "has_cross_box_alternatives": False,
                "cross_box_stackable_heterogeneity": False,
                "has_same_box_floor_translation": False,
                "fs_strict_pair_count": 0,
                "fs_max_fit_gain": 0,
                "fs_max_fit_count": 0,
                "fs_min_dominated_fit_count": 0,
            },
            "fs_diagnostics": None,
        }

    sig = scenario.build_signature(scenario_input)
    feats = sig["features"]
    state = scenario_input["state"]
    c = state["container"]
    L, W, H = float(c["length_mm"]), float(c["width_mm"]), float(c["max_height_mm"])
    payload = max(float(c.get("max_payload_kg", 1000.0)), 1.0)
    container_area = L * W
    container_vol = container_area * H

    boxes = state["buffer"]
    placed = state["placed_objects"]
    n_buf = len(boxes)

    placed_vol = sum(math.prod(o["oriented_size_mm"]) for o in placed)
    placed_max_top = float(feats["placed_max_top_mm"]["value"] or 0.0)
    resulting_heights = [
        max(placed_max_top, float(cand["pose"]["z_base_mm"] + cand["oriented_size_mm"][2]))
        for cand in pool
    ]
    def _safe_effective_top_load(box: dict[str, Any]) -> float:
        raw_cap = box.get("max_top_load_kg")
        if not box.get("stackable") or raw_cap is None:
            return 0.0
        return float(raw_cap)

    eff_caps = [_safe_effective_top_load(b) for b in boxes]

    legacy_9d = {
        "buffer_fill": n_buf / float(buffer_capacity),
        "placed_fill": placed_vol / container_vol,
        "mean_length": (sum(b["size_mm"][0] for b in boxes) / n_buf) / L,
        "mean_width": (sum(b["size_mm"][1] for b in boxes) / n_buf) / W,
        "mean_height": (sum(b["size_mm"][2] for b in boxes) / n_buf) / H,
        "mean_mass": (sum(b["mass_kg"] for b in boxes) / n_buf) / payload,
        "mean_capacity": (sum(eff_caps) / n_buf) / payload,
        "stackable_fraction": sum(1.0 if b["stackable"] else 0.0 for b in boxes) / n_buf,
        "candidate_height": (sum(resulting_heights) / len(resulting_heights)) / H,
    }

    footprints = [float(b["size_mm"][0] * b["size_mm"][1]) / container_area for b in boxes]
    placed_union_ratio = float(feats["placed_projection_union_ratio"]["value"] or 0.0)
    placed_rem_load = (
        float(feats["placed_area_remaining_top_load_sum_kg"]["value"] or 0.0)
        if placed and feats["placed_area_remaining_top_load_sum_kg"]["status"] == "VALUE"
        else 0.0
    )

    heights = [float(b["size_mm"][2]) / H for b in boxes]
    tier_e_features = {
        "buffer_fill": min(1.0, n_buf / float(buffer_capacity)),
        "placed_fill": min(1.0, placed_vol / container_vol),
        "placed_footprint_coverage": min(1.0, placed_union_ratio),
        "placed_height_ratio": min(1.0, placed_max_top / H),
        "buffer_mean_footprint_ratio": sum(footprints) / n_buf,
        "buffer_max_footprint_ratio": max(footprints),
        "buffer_footprint_spread_ratio": max(footprints) - min(footprints),
        "buffer_height_spread_ratio": max(heights) - min(heights),
        "buffer_top_load_spread_scaled": min(1.0, (max(eff_caps) - min(eff_caps)) / load_scale_kg),
        "buffer_mean_height_ratio": sum(heights) / n_buf,
        "buffer_mean_mass_scaled": min(1.0, (sum(b["mass_kg"] for b in boxes) / n_buf) / load_scale_kg),
        "buffer_effective_top_load_scaled": min(1.0, (sum(eff_caps) / n_buf) / load_scale_kg),
        "buffer_stackable_fraction": legacy_9d["stackable_fraction"],
        "candidate_floor_fraction": float(feats["candidate_floor_fraction"]["value"] or 0.0),
        "candidate_mean_resulting_height_ratio": legacy_9d["candidate_height"],
        "placed_remaining_top_load_scaled": min(1.0, max(0.0, placed_rem_load) / (2.0 * load_scale_kg)),
    }

    floor_groups: dict[tuple[str, int], set[tuple[float, float]]] = {}
    clearances = []
    for cand in pool:
        p = cand["pose"]
        if p["z_base_mm"] == 0:
            key = (cand["pick_item_id"], int(p["yaw_deg"]))
            floor_groups.setdefault(key, set()).add((float(p["x_mm"]), float(p["y_mm"])))
            ox, oy, _ = cand["oriented_size_mm"]
            clearances.append((
                (p["x_mm"] - ox / 2.0) - (-L / 2.0),
                (L / 2.0) - (p["x_mm"] + ox / 2.0),
                (p["y_mm"] - oy / 2.0) - (-W / 2.0),
                (W / 2.0) - (p["y_mm"] + oy / 2.0),
            ))
    has_same_box_floor = any(len(coords) >= 2 for coords in floor_groups.values())
    distinct_boxes = int(feats["candidate_distinct_box_count"]["value"] or 0)
    cand_box_ids = {cand["pick_item_id"] for cand in pool}
    cand_box_attrs = {
        (tuple(b["size_mm"]), float(b["mass_kg"]), bool(b["stackable"]), _safe_effective_top_load(b))
        for b in boxes
        if b["item_id"] in cand_box_ids
    }
    cross_hetero = (distinct_boxes >= 2) and (len(cand_box_attrs) >= 2)

    fs_res = _evaluate_fs_on_scenario_input(
        scenario_input,
        enable_fs=enable_fs_geometry and has_same_box_floor,
    )

    public_fs_summary = {k: v for k, v in fs_res.items() if not k.startswith("_internal_")}
    structural = {
        "stage": sig["stage"],
        "placed_count": len(placed),
        "buffer_count": n_buf,
        "candidate_count": len(pool),
        "candidate_distinct_box_count": distinct_boxes,
        "has_cross_box_alternatives": distinct_boxes >= 2,
        "cross_box_stackable_heterogeneity": cross_hetero,
        "has_same_box_floor_translation": has_same_box_floor,
        "min_wall_clearance_mm": min((min(cl) for cl in clearances), default=None),
        "fs_strict_pair_count": fs_res["strict_pair_count"],
        "fs_distinct_boxes": fs_res["distinct_boxes_with_strict_fs"],
        "fs_max_fit_gain": fs_res["max_fit_gain"],
        "fs_max_fit_count": fs_res["max_fit_count"],
        "fs_min_dominated_fit_count": fs_res["min_dominated_fit_count"],
        "fs_summary": public_fs_summary,
    }
    public_query_payload = {
        "version": MODULE_VERSION,
        "is_empty_pool": False,
        "route": actual_route,
        "stage": sig["stage"],
        "legacy_9d": legacy_9d,
        "tier_e_features": tier_e_features,
        "structural_indicators": structural,
    }
    return {
        **public_query_payload,
        "query_digest": digest(public_query_payload),
        "_offline_alignment_only": {
            "fit_counts": fs_res["_internal_fit_counts"],
            "dominated_ids": fs_res["_internal_dominated_ids"],
            "dominator_ids": fs_res["_internal_dominator_ids"],
        },
    }


def query_from_online_public(
    model_state: dict[str, Any],
    criteria: dict[str, Any],
    *,
    route: str | None = None,
    enable_fs_geometry: bool = True,
    load_scale_kg: float = 50.0,
) -> dict[str, Any]:
    """Extract public query strictly from online public model_state and criteria."""
    require(isinstance(model_state, dict) and isinstance(criteria, dict), "INVALID_PUBLIC_INPUT_TYPE")
    require(set(model_state) <= PUBLIC_ONLINE_STATE_KEYS, "NONPUBLIC_STATE_FIELD")
    require(model_state.get("memories") == [], "RECURSIVE_MEMORY_IN_QUERY_FORBIDDEN")
    _scan_forbidden_keys(model_state, path="model_state")
    for label, row in criteria.items():
        require(isinstance(row, dict) and set(row) <= PUBLIC_ONLINE_CRITERIA_KEYS, "NONPUBLIC_CANDIDATE_FIELD", str(label))
    _scan_forbidden_keys(criteria, path="criteria")

    if not criteria:
        empty_state = {
            "container": copy.deepcopy(model_state["container"]),
            "buffer": [
                {
                    "item_id": o["object_id"],
                    "size_mm": [o["dimensions_mm"][k] for k in ("length", "width", "height")],
                    "mass_kg": o["mass_kg"],
                    "max_top_load_kg": float(o["max_top_load_kg"]) if o.get("max_top_load_kg") is not None else 0.0,
                    "stackable": o["stackable"],
                }
                for o in model_state.get("available_objects", [])
            ],
            "placed_objects": [
                {
                    "item_id": o["object_id"],
                    "size_mm": [o["dimensions_mm"][k] for k in ("length", "width", "height")],
                    "mass_kg": o["mass_kg"],
                    "max_top_load_kg": float(o["max_top_load_kg"]) if o.get("max_top_load_kg") is not None else 0.0,
                    "stackable": o["stackable"],
                    "pose": copy.deepcopy(o["pose"]),
                    "oriented_size_mm": list(o["oriented_size_mm"]),
                }
                for o in model_state.get("placed_objects", [])
            ],
        }
        return _build_query_from_scenario_input(
            {"state": empty_state, "pool": []},
            buffer_capacity=int(model_state["buffer"]["capacity"]),
            route=route or "STOP_NO_PHYSICAL_CANDIDATE",
            enable_fs_geometry=False,
            load_scale_kg=load_scale_kg,
        )

    scenario_state = {
        k: v for k, v in model_state.items() if k != "packaging_top_load_limit_enabled"
    }
    sc_input = scenario.from_current_public(
        scenario_state,
        criteria,
        expected_candidate_labels=list(criteria.keys()),
    )
    return _build_query_from_scenario_input(
        sc_input,
        buffer_capacity=int(model_state["buffer"]["capacity"]),
        route=route,
        enable_fs_geometry=enable_fs_geometry,
        load_scale_kg=load_scale_kg,
    )


def query_from_saved_public(
    prefix_state: dict[str, Any],
    saved_pool: list[dict[str, Any]],
    *,
    buffer_capacity: int = 3,
    route: str | None = None,
    enable_fs_geometry: bool = True,
    load_scale_kg: float = 50.0,
) -> dict[str, Any]:
    """Extract public query strictly from saved public prefix.json and pool.json."""
    require(isinstance(prefix_state, dict) and isinstance(saved_pool, list), "INVALID_PUBLIC_INPUT_TYPE")
    require(set(prefix_state) == PUBLIC_SAVED_STATE_KEYS, "NONPUBLIC_STATE_FIELD")
    for obj in prefix_state["buffer"] + prefix_state["placed_objects"]:
        require(isinstance(obj, dict) and set(obj) <= PUBLIC_SAVED_OBJECT_KEYS, "NONPUBLIC_OBJECT_FIELD")
    _scan_forbidden_keys(prefix_state, path="prefix_state")
    for idx, row in enumerate(saved_pool):
        require(isinstance(row, dict) and set(row) <= PUBLIC_SAVED_POOL_ROW_KEYS, "NONPUBLIC_CANDIDATE_FIELD", f"pool[{idx}]")
    _scan_forbidden_keys(saved_pool, path="saved_pool")
    if not saved_pool:
        return _build_query_from_scenario_input(
            {"state": copy.deepcopy(prefix_state), "pool": []},
            buffer_capacity=buffer_capacity,
            route=route or "STOP_NO_PHYSICAL_CANDIDATE",
            enable_fs_geometry=False,
            load_scale_kg=load_scale_kg,
        )
    sc_input = scenario.from_saved_public(
        prefix_state,
        saved_pool,
        expected_pool_count=len(saved_pool),
        expected_raw_pool_digest=digest(saved_pool),
    )
    return _build_query_from_scenario_input(
        sc_input,
        buffer_capacity=buffer_capacity,
        route=route,
        enable_fs_geometry=enable_fs_geometry,
        load_scale_kg=load_scale_kg,
    )


def validate_card_structure(card: dict[str, Any]) -> dict[str, Any]:
    """Ensure fact / applicability_conditions / counterexamples / provenance separation & zero leakage."""
    required_top = {
        "card_id",
        "family_id",
        "status",
        "exposure_tag",
        "facts",
        "applicability_conditions",
        "action_guidance",
        "counterexamples_and_limits",
        "index_query",
        "legacy_verbose_fragment",
        "private_provenance",
    }
    require(isinstance(card, dict) and required_top <= set(card), "INVALID_EXPERIENCE_CARD_STRUCTURE")
    require(
        card["status"] in ("EXPLORATION_ACTIVE", "COUNTEREXAMPLE_BOUNDARY_ONLY"),
        "INVALID_CARD_STATUS",
    )
    # Public fields must contain zero action IDs, Cxx labels, coordinates, or PCT terms.
    for key in ("facts", "applicability_conditions", "action_guidance", "counterexamples_and_limits"):
        assert_no_action_leakage(card[key])
    return card


def build_default_tier_e_library(repo_root: Path, *, load_scale_kg: float = 50.0) -> dict[str, Any]:
    """Construct the Tier-E structured experience library from saved repository public evidence."""
    repo_root = Path(repo_root).resolve()
    outputs = repo_root / "semantic_pallet_planner/outputs"

    # 1. Load JN2 F00 & F02 full public contexts + JN3 T/E public fragments for legacy comparison
    t_snap = json.loads((outputs / "JEV_JN3_20261104_01/trajectory_snapshot.json").read_text(encoding="utf-8"))
    f00_ctx = json.loads((outputs / "JEV_JN2_20261104_02/inputs/F00.json").read_text(encoding="utf-8"))["value"]["snapshot"]["event"]["context"]
    f02_ctx = json.loads((outputs / "JEV_JN2_20261104_02/inputs/F02.json").read_text(encoding="utf-8"))["value"]["snapshot"]["event"]["context"]

    def _clean_ms(ctx: dict[str, Any]) -> dict[str, Any]:
        ms = copy.deepcopy(ctx["model_state"])
        ms["memories"] = []
        return ms

    q_f00 = query_from_online_public(_clean_ms(f00_ctx), f00_ctx["criteria"], load_scale_kg=load_scale_kg)
    q_f02 = query_from_online_public(_clean_ms(f02_ctx), f02_ctx["criteria"], load_scale_kg=load_scale_kg)

    t_by_cid = {c["provenance"]["comparison_id"]: c for c in t_snap["cases"]}

    # 2. Load C1 saved public states for D1-P01 (baseline_1/D0001), C1-FirstPair (baseline_3/D0003), and P02 neg (baseline_2/D0003)
    c1_pub = outputs / "JEV_JM1_C1_REAL_BASELINES_20261112_01/public"
    q_p01 = query_from_saved_public(
        json.loads((c1_pub / "baseline_1/D0001/prefix.json").read_text(encoding="utf-8")),
        json.loads((c1_pub / "baseline_1/D0001/pool.json").read_text(encoding="utf-8")),
        load_scale_kg=load_scale_kg,
    )
    q_c1_b3 = query_from_saved_public(
        json.loads((c1_pub / "baseline_3/D0003/prefix.json").read_text(encoding="utf-8")),
        json.loads((c1_pub / "baseline_3/D0003/pool.json").read_text(encoding="utf-8")),
        load_scale_kg=load_scale_kg,
    )
    q_p02_neg = query_from_saved_public(
        json.loads((c1_pub / "baseline_2/D0003/prefix.json").read_text(encoding="utf-8")),
        json.loads((c1_pub / "baseline_2/D0003/pool.json").read_text(encoding="utf-8")),
        load_scale_kg=load_scale_kg,
    )

    cards = [
        {
            "card_id": "EXP_FS_FLOOR_FIT_C1_V1",
            "family_id": "F_S_FLOOR_FIT",
            "status": "EXPLORATION_ACTIVE",
            "exposure_tag": "EXPOSED_EXPLORATION",
            "facts": {
                "intervention_family": "same_box_same_yaw_floor_translation",
                "observed_stage": "NONEMPTY",
                "historical_placed_count": 3,
                "outcome_summary": (
                    "2/2 Jev pairs on exposed mid-order state: floor pose fitting 2 vs 0 remaining buffer "
                    "footprints gained +13.99 pp order volume (+2 boxes) at equal 635 mm height."
                ),
                "continuation_policy": "jev_no_memory_monitored_pct_v3",
            },
            "applicability_conditions": {
                "stages": ["NONEMPTY"],
                "placed_count_min": 1,
                "placed_count_max": 7,
                "placed_footprint_max": 0.78,
                "required_tradeoff": "fs_strict_floor_superset",
                "key_features": [
                    "placed_fill",
                    "buffer_max_footprint_ratio",
                    "buffer_mean_footprint_ratio",
                ],
            },
            "action_guidance": {
                "comparison_focus": "floor_partition_and_remaining_buffer_footprint_containment",
                "rule": (
                    "Among same-box, same-yaw floor poses (z_base_mm=0), prefer wall/neighbor-compact poses "
                    "whose contiguous free floor rectangles fit more remaining visible buffer 0/90 footprints."
                ),
            },
            "counterexamples_and_limits": {
                "counterexamples": (
                    "Inactive for z_base_mm>0 or equal buffer-footprint fit sets; 2D fit does not override top-load safety."
                ),
                "limits": (
                    "2D floor footprint fit does not guarantee 3D future packability or override mass/top-load "
                    "capacity preservation; hypothesis from exposed exploration sources only."
                ),
            },
            "index_query": {
                "legacy_9d_full_pool": q_c1_b3["legacy_9d"],
                "legacy_9d_historical": q_c1_b3["legacy_9d"],
                "tier_e_features": q_c1_b3["tier_e_features"],
            },
            "legacy_verbose_fragment": t_by_cid["F00_B02"]["public_fragment"],
            "private_provenance": {
                "artifact_dir": "semantic_pallet_planner/outputs/JEV_JM_C1_FORMAL_RESULT_QA_20261206_01",
                "state_ref": "baseline_3/D0003",
                "original_order": "00100150",
                "source_component": "b442e4ebacea46f6902a73cbabed4ba84db429dd598687c183fa7ab6abee4224",
                "source_group": "SG_00100150",
            },
        },
        {
            "card_id": "EXP_FS_FLOOR_FIT_P01_V1",
            "family_id": "F_S_FLOOR_FIT",
            "status": "EXPLORATION_ACTIVE",
            "exposure_tag": "EXPOSED_EXPLORATION",
            "facts": {
                "intervention_family": "same_box_same_yaw_floor_translation",
                "observed_stage": "NONEMPTY",
                "historical_placed_count": 1,
                "outcome_summary": (
                    "2/2 Jev pairs on exposed early-mid state: floor pose fitting 2 vs 1 remaining buffer "
                    "footprints gained +25.02 pp order volume (+4 boxes) with +240 mm height cost."
                ),
                "continuation_policy": "jev_no_memory_monitored_pct_v3",
            },
            "applicability_conditions": {
                "stages": ["NONEMPTY"],
                "placed_count_min": 1,
                "placed_count_max": 7,
                "placed_footprint_max": 0.78,
                "required_tradeoff": "fs_strict_floor_superset",
                "key_features": [
                    "placed_fill",
                    "buffer_max_footprint_ratio",
                    "buffer_mean_footprint_ratio",
                ],
            },
            "action_guidance": {
                "comparison_focus": "floor_partition_and_remaining_buffer_footprint_containment",
                "rule": (
                    "Among same-box, same-yaw floor poses (z_base_mm=0), avoid central floor splits that "
                    "fragment empty rectangles; preserve 2D floor fit for more visible buffer boxes, weighing height cost."
                ),
            },
            "counterexamples_and_limits": {
                "counterexamples": (
                    "Inactive when floor poses fit identical buffer sets or for cross-box/upper-layer choices; volume gain may add height."
                ),
                "limits": (
                    "Observed on exposed exploration state under fixed arrival stream; not a universal "
                    "coordinate shortcut."
                ),
            },
            "index_query": {
                "legacy_9d_full_pool": q_p01["legacy_9d"],
                "legacy_9d_historical": q_p01["legacy_9d"],
                "tier_e_features": q_p01["tier_e_features"],
            },
            "legacy_verbose_fragment": t_by_cid["F00_B02"]["public_fragment"],
            "private_provenance": {
                "artifact_dir": "semantic_pallet_planner/outputs/JEV_JM_D1_P01_PRODUCTION_RESULT_QA_20261203_01",
                "state_ref": "baseline_1/D0001",
                "original_order": "00100027",
                "source_component": "08457e6bc11c014e82a34eb99b913f22b6679d2c9fd82376404a33a5c3c6fb22",
                "source_group": "SG_00100027",
            },
        },
        {
            "card_id": "EXP_OPENING_CROSS_BOX_F00_V1",
            "family_id": "F_R_OPENING_CROSS_BOX",
            "status": "EXPLORATION_ACTIVE",
            "exposure_tag": "EXPOSED_EXPLORATION",
            "facts": {
                "intervention_family": "opening_cross_box_selection",
                "observed_stage": "OPENING",
                "historical_placed_count": 0,
                "outcome_summary": (
                    "Empty-pallet opening under geometry continuation: alternative cross-box base gained "
                    "+18.19 pp volume (10->13 boxes) at +10 mm height cost."
                ),
                "continuation_policy": "local_geometry_test_double",
            },
            "applicability_conditions": {
                "stages": ["OPENING"],
                "placed_count_min": 0,
                "placed_count_max": 0,
                "placed_footprint_max": 0.0,
                "required_tradeoff": "opening_cross_box_tradeoff",
                "key_features": [
                    "placed_fill",
                    "buffer_stackable_fraction",
                    "candidate_mean_resulting_height_ratio",
                ],
            },
            "action_guidance": {
                "comparison_focus": "opening_base_footprint_stackability_and_floor_reservation",
                "rule": (
                    "At placed_count=0 with heterogeneous buffer boxes, balance stackable top-load base capacity "
                    "against contiguous floor space left for other visible buffer boxes, not single-step height alone."
                ),
            },
            "counterexamples_and_limits": {
                "counterexamples": (
                    "Inapplicable once placed_count>=1 (mid-order cross-box swaps degraded -8.28 to -13.50 pp); geometry-followup hypothesis."
                ),
                "limits": (
                    "Historical outcome used local_geometry_test_double continuation; transfer to Jev continuation "
                    "is an unverified hypothesis."
                ),
            },
            "index_query": {
                "legacy_9d_full_pool": q_f00["legacy_9d"],
                "legacy_9d_historical": t_by_cid["F00_B02"]["retrieval_query"]["features"],
                "tier_e_features": q_f00["tier_e_features"],
            },
            "legacy_verbose_fragment": t_by_cid["F00_B02"]["public_fragment"],
            "private_provenance": {
                "artifact_dir": "semantic_pallet_planner/outputs/JEV_JN3_20261104_01",
                "comparison_id": "F00_B02",
                "original_order": "JN2_F00",
                "source_component": t_by_cid["F00_B02"]["provenance"]["source_group"],
                "source_group": t_by_cid["F00_B02"]["provenance"]["source_group"],
            },
        },
        {
            "card_id": "EXP_OPENING_CROSS_BOX_F02_V1",
            "family_id": "F_R_OPENING_CROSS_BOX",
            "status": "EXPLORATION_ACTIVE",
            "exposure_tag": "EXPOSED_EXPLORATION",
            "facts": {
                "intervention_family": "opening_cross_box_selection",
                "observed_stage": "OPENING",
                "historical_placed_count": 0,
                "outcome_summary": (
                    "Empty-pallet opening under geometry continuation: alternative cross-box base gained "
                    "+7.00 pp volume (5->6 boxes) at +50 mm height cost."
                ),
                "continuation_policy": "local_geometry_test_double",
            },
            "applicability_conditions": {
                "stages": ["OPENING"],
                "placed_count_min": 0,
                "placed_count_max": 0,
                "placed_footprint_max": 0.0,
                "required_tradeoff": "opening_cross_box_tradeoff",
                "key_features": [
                    "placed_fill",
                    "buffer_stackable_fraction",
                    "candidate_mean_resulting_height_ratio",
                ],
            },
            "action_guidance": {
                "comparison_focus": "opening_base_footprint_stackability_and_floor_reservation",
                "rule": (
                    "At placed_count=0 with mixed stackable/non-stackable boxes, check if corner/wall placement "
                    "preserves better floor area for stackable bases, keeping height cost in view."
                ),
            },
            "counterexamples_and_limits": {
                "counterexamples": (
                    "Never treat as 'non-stackable first' or apply when placed_count>=1; geometry-followup hypothesis."
                ),
                "limits": (
                    "Single-point opening observation under local_geometry_test_double continuation; "
                    "single-attribute causality not isolated."
                ),
            },
            "index_query": {
                "legacy_9d_full_pool": q_f02["legacy_9d"],
                "legacy_9d_historical": t_by_cid["F02_B02"]["retrieval_query"]["features"],
                "tier_e_features": q_f02["tier_e_features"],
            },
            "legacy_verbose_fragment": t_by_cid["F02_B02"]["public_fragment"],
            "private_provenance": {
                "artifact_dir": "semantic_pallet_planner/outputs/JEV_JN3_20261104_01",
                "comparison_id": "F02_B02",
                "original_order": "JN2_F02",
                "source_component": t_by_cid["F02_B02"]["provenance"]["source_group"],
                "source_group": t_by_cid["F02_B02"]["provenance"]["source_group"],
            },
        },
        {
            "card_id": "BOUNDARY_MIDGAME_CROSS_BOX_P02_V1",
            "family_id": "F_R_MIDGAME_BOUNDARY",
            "status": "COUNTEREXAMPLE_BOUNDARY_ONLY",
            "exposure_tag": "EXPOSED_EXPLORATION",
            "facts": {
                "intervention_family": "midgame_cross_box_selection",
                "observed_stage": "NONEMPTY",
                "historical_placed_count": 3,
                "outcome_summary": (
                    "Negative archive boundary: mid-order cross-box substitution on a 3-box placed layout "
                    "degraded whole-order volume ratio by -13.50 pp and -8.28 pp across 2 no-memory Jev repeats."
                ),
                "continuation_policy": "jev_no_memory_monitored_pct_v3",
            },
            "applicability_conditions": {
                "stages": ["NONEMPTY"],
                "placed_count_min": 1,
                "placed_count_max": 15,
                "placed_footprint_max": 1.0,
                "required_tradeoff": "midgame_cross_box_boundary_only",
                "key_features": ["placed_footprint_coverage", "buffer_stackable_fraction"],
            },
            "action_guidance": {
                "comparison_focus": "boundary_only_no_positive_injection",
                "rule": "Retained strictly as a negative counterexample boundary; never injected as directional advice.",
            },
            "counterexamples_and_limits": {
                "counterexamples": "Demonstrates negative transfer risk of unconditioned mid-order cross-box heuristics.",
                "limits": "Archive boundary record only.",
            },
            "index_query": {
                "legacy_9d_full_pool": q_p02_neg["legacy_9d"],
                "legacy_9d_historical": q_p02_neg["legacy_9d"],
                "tier_e_features": q_p02_neg["tier_e_features"],
            },
            "legacy_verbose_fragment": t_by_cid["F02_B02"]["public_fragment"],
            "private_provenance": {
                "artifact_dir": "semantic_pallet_planner/outputs/JEV_JM2_B1_LOCAL_REVIEW_QA_20261116_01",
                "state_ref": "baseline_2/D0003",
                "original_order": "00100090",
                "source_component": "7b8fc0387d4f5f5f28144cb49d20389bc663d08557fb9df78b7e342d1a0004ea",
                "source_group": "SG_00100090",
            },
        },
    ]

    for c in cards:
        validate_card_structure(c)

    return {
        "version": MODULE_VERSION,
        "cards": cards,
        "library_digest": digest([c["card_id"] for c in cards]),
    }


def _select_library_cards(library: dict[str, Any], scope: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    all_cards = library["cards"]
    if scope == "opening_only":
        scoped = [c for c in all_cards if c["family_id"] == "F_R_OPENING_CROSS_BOX"]
    elif scope == "fs_only":
        scoped = [c for c in all_cards if c["family_id"] in ("F_S_FLOOR_FIT", "F_R_MIDGAME_BOUNDARY")]
    elif scope == "full_tier_e":
        scoped = list(all_cards)
    else:
        raise TierEMemoryError("UNKNOWN_LIBRARY_SCOPE", scope)
    active = [c for c in scoped if c["status"] == "EXPLORATION_ACTIVE"]
    boundary = [c for c in scoped if c["status"] == "COUNTEREXAMPLE_BOUNDARY_ONLY"]
    return active, boundary


def render_injection_entry(card: dict[str, Any], query: dict[str, Any], template: str) -> dict[str, Any]:
    """Render high-SNR public injection entry without private provenance or action ID leakage."""
    if template == "legacy_verbose_json":
        return copy.deepcopy(card["legacy_verbose_fragment"])

    entry: dict[str, Any] = {
        "kind": "exp_v1",
        "family": card["family_id"],
        "scope": card["applicability_conditions"]["required_tradeoff"],
        "rule": card["action_guidance"]["rule"],
        "evidence": card["facts"]["outcome_summary"],
        "boundary": card["counterexamples_and_limits"]["counterexamples"],
    }
    if template == ALIGNED_TEMPLATE:
        require(card["family_id"] == "F_S_FLOOR_FIT", "ALIGNED_TEMPLATE_REQUIRES_FS")
        entry["rule"] = (
            "Strongly avoid floor poses with is_floor_fit_dominated=true "
            "(floor_fit_deficit_vs_box_best > 0). For comparable floor poses with "
            "is_floor_fit_dominated=false, favor higher geometry_score and shorter min_wall_clearance_mm."
        )
        entry["boundary"] = "Apply only at z_base_mm=0 with a same-box floor fit difference."
    if template == "compact_with_public_pool_cue_v1":
        ind = query["structural_indicators"]
        if card["family_id"] == "F_S_FLOOR_FIT":
            entry["pool_cue"] = (
                f"{ind['fs_distinct_boxes']} buffer box(es) have z_base_mm=0 floor poses differing in "
                f"2D remaining-buffer footprint fit (max {ind['fs_max_fit_count']} vs min {ind['fs_min_dominated_fit_count']} fit)."
            )
        else:
            entry["pool_cue"] = (
                f"Empty pallet: {ind['candidate_distinct_box_count']} distinct buffer boxes across "
                f"{ind['candidate_count']} floor candidates."
            )
    assert_no_action_leakage(entry)
    return entry


def _check_tradeoff_alignment(card: dict[str, Any], query: dict[str, Any]) -> bool:
    req = card["applicability_conditions"]["required_tradeoff"]
    ind = query["structural_indicators"]
    if req == "fs_strict_floor_superset":
        return bool(ind["has_same_box_floor_translation"] and ind["fs_strict_pair_count"] >= 1)
    if req == "opening_cross_box_tradeoff":
        return bool(
            ind["stage"] == "OPENING"
            and ind["placed_count"] == 0
            and ind["has_cross_box_alternatives"]
            and ind["cross_box_stackable_heterogeneity"]
        )
    return False


def _score_card(
    card: dict[str, Any],
    query: dict[str, Any],
    cfg: dict[str, Any],
) -> tuple[float, float, float]:
    mode = cfg["scoring_mode"]
    alpha = float(cfg.get("distance_alpha", 1.0))
    if mode in ("legacy_9d_historical_index", "legacy_9d_full_pool"):
        q_vec = query["legacy_9d"]
        c_key = "legacy_9d_historical" if mode == "legacy_9d_historical_index" else "legacy_9d_full_pool"
        c_vec = card["index_query"][c_key]
        diffs = [abs(float(q_vec[k]) - float(c_vec[k])) for k in LEGACY_9D_FEATURES]
        dist = sum(diffs) / len(LEGACY_9D_FEATURES)
        max_gap = max(diffs)
        return 1.0 / (1.0 + alpha * dist), dist, max_gap

    q_vec = query["tier_e_features"]
    c_vec = card["index_query"]["tier_e_features"]
    total_w = sum(TIER_E_FEATURE_WEIGHTS.values())
    weighted_sum = sum(
        w * abs(float(q_vec[k]) - float(c_vec[k]))
        for k, w in TIER_E_FEATURE_WEIGHTS.items()
    )
    dist = weighted_sum / total_w
    key_feats = card["applicability_conditions"]["key_features"]
    max_gap = max((abs(float(q_vec[k]) - float(c_vec[k])) for k in key_feats), default=0.0)
    return 1.0 / (1.0 + alpha * dist), dist, max_gap


def floor_geometry_competitiveness(public_criteria: dict[str, Any]) -> dict[str, Any]:
    """Read only the current public candidate heights and geometry scores."""
    maxima: dict[str, Decimal] = {}
    for candidate in public_criteria.values():
        height = candidate["pose"]["z_base_mm"]
        score = candidate["features"]["geometry_score"]
        require(
            type(height) in (int, float) and math.isfinite(height) and height >= 0
            and type(score) in (int, float) and math.isfinite(score),
            "INVALID_PUBLIC_GEOMETRY_SCORE_OR_HEIGHT",
        )
        stratum = "floor" if height == 0 else "upper"
        value = Decimal(str(score))
        maxima[stratum] = max(value, maxima.get(stratum, value))
    floor, upper = maxima.get("floor"), maxima.get("upper")
    return {
        "floor_max": float(floor) if floor is not None else None,
        "upper_max": float(upper) if upper is not None else None,
        "upper_advantage": float(upper - floor) if upper is not None and floor is not None else None,
    }


def retrieve_experience(
    query: dict[str, Any],
    library: dict[str, Any],
    config: dict[str, Any],
    *,
    excluded_sources: set[str] | list[str] | tuple[str, ...] = (),
    public_criteria: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Run parameterized two-stage gated retrieval and return (injected_entries, audit_record).

    Explicitly separates:
      - library_nonempty: active library has >= 1 card
      - retrieval_nonempty: >= 1 card passed all gates and byte budget
      - injection_nonempty: route == 'CHOICE_REQUIRED' and >= 1 entry actually injected
    """
    cfg = validate_retrieval_config(config)
    active_cards, boundary_cards = _select_library_cards(library, cfg.get("library_scope", "full_tier_e"))
    excluded_set = set(excluded_sources) if cfg.get("exclude_same_source") else set()
    route = query["route"]

    if query["is_empty_pool"]:
        return [], {
            "library_nonempty": bool(active_cards),
            "active_library_count": len(active_cards),
            "boundary_only_count": len(boundary_cards),
            "retrieval_nonempty": False,
            "injection_nonempty": False,
            "route": route,
            "gate_outcome": "REJECTED_EMPTY_POOL",
            "selected_card_ids": [],
            "selected_families": [],
            "top_score": None,
            "injected_chars": 0,
            "injected_utf8_bytes": 0,
            "candidates": [],
        }

    ind = query["structural_indicators"]
    geometry = None
    upper_limit = cfg.get("max_upper_geometry_advantage")
    if upper_limit is not None and any(
        card["family_id"] == "F_S_FLOOR_FIT" for card in active_cards
    ):
        require(isinstance(public_criteria, dict) and len(public_criteria) == ind["candidate_count"],
                "MISSING_OR_INCOMPLETE_PUBLIC_GEOMETRY_POOL")
        geometry = floor_geometry_competitiveness(public_criteria)
        geometry["passed"] = geometry["floor_max"] is not None and (
            geometry["upper_max"] is None or geometry["upper_advantage"] <= upper_limit
        )
    eval_rows = []
    for card in active_cards:
        prov = card["private_provenance"]
        card_sources = {
            prov.get("source_group", ""),
            prov.get("source_component", ""),
            prov.get("original_order", ""),
        } - {""}
        source_excluded = bool(excluded_set & card_sources)

        cond = card["applicability_conditions"]
        stage_ok = (
            ind["stage"] in cond["stages"]
            and cond["placed_count_min"] <= ind["placed_count"] <= cond["placed_count_max"]
            and query["tier_e_features"]["placed_footprint_coverage"] <= cond["placed_footprint_max"] + 1e-9
        ) if cfg["enable_stage_gate"] else True

        tradeoff_ok = _check_tradeoff_alignment(card, query) if cfg["enable_tradeoff_gate"] else True
        score, dist, max_gap = _score_card(card, query, cfg)
        gap_limit = cfg.get("max_key_feature_gap")
        gap_ok = True if gap_limit is None else (max_gap <= float(gap_limit))
        score_ok = score >= float(cfg["min_score"])

        if source_excluded:
            reject_reason = "REJECTED_SOURCE_EXCLUDED"
        elif not stage_ok:
            reject_reason = "REJECTED_STAGE_GATE"
        elif not tradeoff_ok:
            reject_reason = "REJECTED_TRADEOFF_GATE"
        elif geometry is not None and card["family_id"] == "F_S_FLOOR_FIT" and not geometry["passed"]:
            reject_reason = "REJECTED_FLOOR_GEOMETRY_GATE"
        elif not gap_ok:
            reject_reason = "REJECTED_KEY_FEATURE_GAP"
        elif not score_ok:
            reject_reason = "REJECTED_LOW_SIMILARITY"
        else:
            reject_reason = None

        eval_rows.append({
            "card_id": card["card_id"],
            "family_id": card["family_id"],
            "source_excluded": source_excluded,
            "stage_ok": stage_ok,
            "tradeoff_ok": tradeoff_ok,
            "gap_ok": gap_ok,
            "score_ok": score_ok,
            "score": round(score, 6),
            "distance": round(dist, 6),
            "max_key_gap": round(max_gap, 6),
            "qualified": reject_reason is None,
            "reject_reason": reject_reason,
        })
        if geometry is not None and card["family_id"] == "F_S_FLOOR_FIT":
            eval_rows[-1]["floor_geometry_gate_ok"] = geometry["passed"]

    eval_rows.sort(key=lambda r: (-r["score"], r["card_id"]))
    card_by_id = {c["card_id"]: c for c in active_cards}

    retrieved_entries: list[dict[str, Any]] = []
    selected_ids: list[str] = []
    selected_families: list[str] = []
    budget_rejected = False

    for row in eval_rows:
        if not row["qualified"]:
            continue
        if len(retrieved_entries) >= int(cfg["top_k"]):
            break
        rendered = render_injection_entry(card_by_id[row["card_id"]], query, cfg["injection_template"])
        trial = retrieved_entries + [rendered]
        trial_bytes = len(canonical(trial).encode("utf-8"))
        if trial_bytes <= int(cfg["max_injected_bytes"]):
            retrieved_entries.append(rendered)
            selected_ids.append(row["card_id"])
            selected_families.append(row["family_id"])
        else:
            budget_rejected = True

    retrieval_nonempty = len(retrieved_entries) > 0
    # Singleton auto-execution and stop routes never send model requests -> zero actual injection!
    injected_entries = retrieved_entries if (route == "CHOICE_REQUIRED" and retrieval_nonempty) else []
    injection_nonempty = len(injected_entries) > 0

    if injection_nonempty:
        gate_outcome = "HIT_INJECTED"
    elif retrieval_nonempty and route != "CHOICE_REQUIRED":
        gate_outcome = "HIT_SUPPRESSED_BY_ROUTE"
    elif budget_rejected:
        gate_outcome = "REJECTED_BYTE_BUDGET"
    else:
        # Report the highest-priority rejection among evaluated cards
        reasons = [r["reject_reason"] for r in eval_rows if r["reject_reason"] is not None]
        priority = (
            "REJECTED_LOW_SIMILARITY",
            "REJECTED_KEY_FEATURE_GAP",
            "REJECTED_FLOOR_GEOMETRY_GATE",
            "REJECTED_TRADEOFF_GATE",
            "REJECTED_STAGE_GATE",
            "REJECTED_SOURCE_EXCLUDED",
        )
        gate_outcome = next((p for p in priority if p in reasons), "NO_ACTIVE_CARDS")

    rendered_str = canonical(injected_entries) if injection_nonempty else ""
    return injected_entries, {
        "library_nonempty": bool(active_cards),
        "active_library_count": len(active_cards),
        "boundary_only_count": len(boundary_cards),
        "retrieval_nonempty": retrieval_nonempty,
        "injection_nonempty": injection_nonempty,
        "route": route,
        "gate_outcome": gate_outcome,
        "selected_card_ids": selected_ids if injection_nonempty else [],
        "retrieved_card_ids": selected_ids,
        "selected_families": selected_families if injection_nonempty else [],
        "top_score": eval_rows[0]["score"] if eval_rows else None,
        "injected_chars": len(rendered_str),
        "injected_utf8_bytes": len(rendered_str.encode("utf-8")),
        "candidates": eval_rows,
        **({"floor_geometry_gate": geometry} if geometry is not None else {}),
    }


DEFAULT_PACKAGING_QUESTION = (
    "Choose one complete box-and-placement action from the shared physical candidate pool. "
    "Use only currently observed boxes, their mass, capacity and cumulative top loads. "
    "Aim to place the order and preserve useful space and supporting capacity. "
    "Every action must pass the shared physical checks. No future arrivals are known."
)
DEFAULT_GEOMETRY_QUESTION = (
    "Choose one complete box-and-placement action from the shared physical candidate pool. "
    "Maximize loaded boxes and useful space using observed geometry, mass and support. "
    "Packaging top-load limits are disabled. Select a Cxx action exactly as given."
)


def inject_into_public_request_state(
    public_model_state: dict[str, Any],
    criteria: dict[str, Any],
    *,
    route: str,
    model: str,
    injected_entries: list[dict[str, Any]],
    instructions: str | None = None,
    max_request_bytes: int = 120000,
) -> dict[str, Any] | None:
    """Attach gated memory entries to a public Choice request body without mutating caller state."""
    require(set(public_model_state) <= PUBLIC_ONLINE_STATE_KEYS, "NONPUBLIC_STATE_FIELD")
    for entry in injected_entries:
        assert_no_action_leakage(entry)
    if route != "CHOICE_REQUIRED":
        return None
    state_copy = copy.deepcopy(public_model_state)
    state_copy["memories"] = copy.deepcopy(injected_entries)
    default_q = (
        DEFAULT_GEOMETRY_QUESTION
        if state_copy.get("packaging_top_load_limit_enabled") is False
        else DEFAULT_PACKAGING_QUESTION
    )
    inst = instructions or default_q
    body = {
        "model": model,
        "state": state_copy,
        "questions": {
            "next_action": {
                "type": "choice",
                "instructions": inst,
                "criteria": copy.deepcopy(criteria),
            }
        },
    }
    require(len(canonical(body).encode("utf-8")) <= max_request_bytes, "REQUEST_BODY_TOO_LARGE")
    return body


def add_public_floor_fit_relations(criteria: dict[str, Any]) -> dict[str, Any]:
    """Compare each floor pose with the best public fit count for the same box, across yaws."""
    best_by_box: dict[str, int] = {}
    floor_rows = [row for row in criteria.values() if row["pose"]["z_base_mm"] == 0]
    for row in floor_rows:
        box, count = row["pick_object"], row["features"]["visible_buffer_floor_fit_count"]
        require(type(count) is int and count >= 0, "INVALID_PUBLIC_FLOOR_FIT_COUNT")
        best_by_box[box] = max(best_by_box.get(box, 0), count)

    aligned = copy.deepcopy(criteria)
    for row in aligned.values():
        require(not set(ALIGNED_FLOOR_KEYS) & row["features"].keys(), "ALIGNED_FEATURES_ALREADY_PRESENT")
        if row["pose"]["z_base_mm"] == 0:
            deficit = best_by_box[row["pick_object"]] - row["features"]["visible_buffer_floor_fit_count"]
            row["features"].update(zip(ALIGNED_FLOOR_KEYS, (deficit, deficit > 0)))
    return aligned


def build_aligned_fs_request(
    base_body: dict[str, Any],
    library: dict[str, Any],
    config: dict[str, Any],
    *,
    excluded_sources: set[str],
    max_request_bytes: int = 120000,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Build the opt-in M3-v2 request; a gate miss returns exactly the M0 body."""
    from . import packaging_tier_e_probe as probe

    require(config.get("injection_template") == ALIGNED_TEMPLATE, "ALIGNED_TEMPLATE_OPT_IN_REQUIRED")
    require(bool(excluded_sources), "ALIGNED_SOURCE_TAGS_REQUIRED")
    state = base_body["state"]
    question = base_body["questions"]["next_action"]
    criteria = question["criteria"]
    require(not state["memories"] and question["type"] == "choice", "ALIGNED_M0_ANCHOR_REQUIRED")
    query = query_from_online_public(state, criteria, route="CHOICE_REQUIRED")
    entries, retrieval = retrieve_experience(query, library, config, excluded_sources=excluded_sources,
                                             public_criteria=criteria)
    kwargs = {"expected_criteria_labels": list(criteria), "max_request_bytes": max_request_bytes}
    if not entries:
        audit = probe.audit_request_body_zero_leakage(base_body, reference_no_memory_body=base_body, **kwargs)
        return copy.deepcopy(base_body), {"retrieval": retrieval, "leakage": audit, "relation_count": 0}

    f1 = probe.enrich_public_criteria_with_2d_floor_features(state, criteria)
    f1_anchor = copy.deepcopy(base_body)
    f1_anchor["questions"]["next_action"]["criteria"] = f1
    body = copy.deepcopy(f1_anchor)
    body["state"]["memories"] = entries
    # Keep the historical F1 auditor strict. The new fields are exclusively computed
    # from its validated public facts; caller-supplied fields never enter this path.
    audit = probe.audit_request_body_zero_leakage(
        body, reference_no_memory_body=f1_anchor, base_f0_body=base_body, **kwargs,
    )
    aligned = add_public_floor_fit_relations(f1)
    body["questions"]["next_action"]["criteria"] = aligned
    payload = canonical(body).encode("utf-8")
    require(len(payload) <= max_request_bytes, "REQUEST_BODY_TOO_LARGE")
    require(tuple(aligned) == tuple(criteria), "ALIGNED_DISPLAY_ORDER_CHANGED")
    probe.assert_desensitized_artifact(body)
    audit.update(request_body_sha256=hashlib.sha256(payload).hexdigest(), request_body_utf8_bytes=len(payload),
                 checks=[*audit["checks"], "deterministic_public_same_box_floor_fit_relations"])
    return body, {"retrieval": retrieval, "leakage": audit,
                  "relation_count": sum(row["pose"]["z_base_mm"] == 0 for row in aligned.values())}


def _git_environment_metadata(repo_root: Path) -> dict[str, Any]:
    def _cmd(*args: str) -> str:
        proc = subprocess.run(args, cwd=repo_root, text=True, capture_output=True, check=False)
        return proc.stdout.strip() if proc.returncode == 0 else "UNKNOWN"

    return {
        "git_commit": _cmd("git", "rev-parse", "HEAD"),
        "git_short_commit": _cmd("git", "rev-parse", "--short", "HEAD"),
        "git_status_sb": _cmd("git", "status", "-sb"),
        "python_version": platform.python_version(),
        "platform": platform.platform(),
        "note": "Environment metadata is informational only and never blocks cross-machine read-only analysis.",
    }


def _load_jn4_saved_corpus(repo_root: Path, *, load_scale_kg: float = 50.0) -> list[dict[str, Any]]:
    cov_path = repo_root / "semantic_pallet_planner/outputs/JEV_JN5_ANALYSIS_20261107_03/memory_coverage.json"
    cov_rows = json.loads(cov_path.read_text(encoding="utf-8"))
    te_jobs = [
        r for r in cov_rows
        if r["method_id"] in ("jev_with_trajectory", "jev_with_contrast_experience")
    ]
    records: list[dict[str, Any]] = []
    for job_meta in te_jobs:
        run_dir = resolve_repo_path(repo_root, job_meta["run"])
        cp_path = run_dir / "jobs" / job_meta["job_id"] / "checkpoint.json"
        cp = json.loads(cp_path.read_text(encoding="utf-8"))
        events = [e for e in cp["events"] if e["event"] not in ("WAIT_RECEIVE", "EOS")]
        if cp.get("pending_event") and cp["pending_event"]["event"] not in ("WAIT_RECEIVE", "EOS"):
            events.append(cp["pending_event"])
        for step_idx, ev in enumerate(events):
            ctx = ev["context"]
            ms = copy.deepcopy(ctx["model_state"])
            old_memories = ms.get("memories", [])
            old_chars = len(canonical(old_memories)) if old_memories else 0
            old_bytes = len(canonical(old_memories).encode("utf-8")) if old_memories else 0
            ms["memories"] = []
            q = query_from_online_public(
                ms,
                ctx["criteria"],
                route=ev["route"],
                enable_fs_geometry=True,
                load_scale_kg=load_scale_kg,
            )
            records.append({
                "corpus": "JN4_216_STEPS",
                "record_id": ev["decision_id"],
                "job_id": job_meta["job_id"],
                "task_id": job_meta["task_id"],
                "historical_method": job_meta["method_id"],
                "step_index": step_idx,
                "source_tags": [],  # JN4 SYN_COMBO_01..06 had empty source exclusion in JN4
                "query": q,
                "historical_old_injected": bool(old_memories) and ev["route"] == "CHOICE_REQUIRED",
                "historical_old_view_nonempty": bool(ev["context"].get("memory_view", {}).get("entries")),
                "historical_old_bytes": old_bytes if ev["route"] == "CHOICE_REQUIRED" and old_memories else 0,
                "historical_old_chars": old_chars if ev["route"] == "CHOICE_REQUIRED" and old_memories else 0,
                "offline_baseline_choice_id": None,
            })
    return records


def _load_c1_saved_corpus(repo_root: Path, *, load_scale_kg: float = 50.0) -> list[dict[str, Any]]:
    c1_root = repo_root / "semantic_pallet_planner/outputs/JEV_JM1_C1_REAL_BASELINES_20261112_01"
    diag = json.loads((c1_root / "sampling_diagnostic.json").read_text(encoding="utf-8"))
    fp = json.loads((c1_root / "fork_plan.json").read_text(encoding="utf-8"))
    order_to_comp = {}
    for pt in fp["points"]:
        did = pt["decision_id"]
        for order_code in ("00100027", "00100090", "00100150", "00100153"):
            if order_code in did:
                order_to_comp[order_code] = pt["source_component"]

    task_to_baseline: dict[str, str] = {}
    for idx in range(1, 7):
        rec = json.loads((c1_root / f"job_{idx}_receipt.json").read_text(encoding="utf-8"))
        task_to_baseline[rec["task_id"]] = f"baseline_{idx}"

    records: list[dict[str, Any]] = []
    for row in diag["rows"]:
        b_name = task_to_baseline[row["task_id"]]
        d_name = f"D{row['decision_ordinal']:04d}"
        st_dir = c1_root / "public" / b_name / d_name
        prefix = json.loads((st_dir / "prefix.json").read_text(encoding="utf-8"))
        pool = json.loads((st_dir / "pool.json").read_text(encoding="utf-8"))
        q = query_from_saved_public(
            prefix,
            pool,
            buffer_capacity=3,
            enable_fs_geometry=True,
            load_scale_kg=load_scale_kg,
        )
        orig = row["original"]
        orig_cid = orig["candidate_id"] if isinstance(orig, dict) else orig
        order_code = next((c for c in ("00100027", "00100090", "00100150", "00100153") if c in row["task_id"]), "UNKNOWN")
        comp = order_to_comp.get(order_code, "")
        records.append({
            "corpus": "C1_44_STATES",
            "record_id": f"{b_name}/{d_name}",
            "decision_id": row["decision_id"],
            "task_id": row["task_id"],
            "original_order": order_code,
            "source_tags": [t for t in (order_code, f"SG_{order_code}", comp) if t],
            "step_index": row["decision_ordinal"],
            "query": q,
            # Offline-only alignment ground truth; NEVER passed into retrieve_experience!
            "offline_baseline_choice_id": orig_cid,
        })
    records.sort(key=lambda r: r["record_id"])
    return records


def _summarize_corpus_run(
    records: list[dict[str, Any]],
    library: dict[str, Any],
    cfg: dict[str, Any],
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    step_outputs = []
    gate_counts: dict[str, int] = {}
    injected_bytes_list: list[int] = []
    injected_chars_list: list[int] = []
    cross_stage_misinjections = 0
    no_tradeoff_misinjections = 0
    aligned_hits = 0

    same_source_scores: list[float] = []
    cross_source_scores: list[float] = []

    c1_jev_dominated_on_hits = 0
    c1_jev_pareto_floor_on_hits = 0
    c1_jev_nonfloor_on_hits = 0

    active_cards, _ = _select_library_cards(library, cfg.get("library_scope", "full_tier_e"))
    card_by_id = {c["card_id"]: c for c in active_cards}

    for rec in records:
        q = rec["query"]
        entries, audit = retrieve_experience(
            q,
            library,
            cfg,
            excluded_sources=rec["source_tags"],
        )
        outcome = audit["gate_outcome"]
        gate_counts[outcome] = gate_counts.get(outcome, 0) + 1

        # Track same-source vs cross-source similarity discrimination across non-empty pools
        if not q["is_empty_pool"]:
            rec_sources = set(rec["source_tags"])
            for cand_eval in audit["candidates"]:
                card_prov = card_by_id[cand_eval["card_id"]]["private_provenance"]
                c_sources = {
                    card_prov.get("original_order", ""),
                    card_prov.get("source_component", ""),
                    card_prov.get("source_group", ""),
                } - {""}
                if rec_sources and (rec_sources & c_sources):
                    same_source_scores.append(cand_eval["score"])
                else:
                    cross_source_scores.append(cand_eval["score"])

        ind = q["structural_indicators"]
        is_cross_stage_error = False
        is_no_tradeoff_error = False
        is_aligned = False

        if audit["injection_nonempty"]:
            injected_bytes_list.append(audit["injected_utf8_bytes"])
            injected_chars_list.append(audit["injected_chars"])
            chosen_card = card_by_id[audit["selected_card_ids"][0]]
            if ind["stage"] not in chosen_card["applicability_conditions"]["stages"]:
                cross_stage_misinjections += 1
                is_cross_stage_error = True
            if not _check_tradeoff_alignment(chosen_card, q):
                no_tradeoff_misinjections += 1
                is_no_tradeoff_error = True
            if not is_cross_stage_error and not is_no_tradeoff_error:
                aligned_hits += 1

            # Offline-only alignment check for C1 states against historical no-memory Jev selection
            orig_cid = rec.get("offline_baseline_choice_id")
            if orig_cid is not None and chosen_card["family_id"] == "F_S_FLOOR_FIT":
                off_fs = q["_offline_alignment_only"]
                if orig_cid in off_fs["dominated_ids"]:
                    c1_jev_dominated_on_hits += 1
                elif orig_cid in off_fs["fit_counts"]:
                    c1_jev_pareto_floor_on_hits += 1
                else:
                    c1_jev_nonfloor_on_hits += 1

        step_outputs.append({
            "corpus": rec["corpus"],
            "record_id": rec["record_id"],
            "task_id": rec["task_id"],
            "step_index": rec["step_index"],
            "route": q["route"],
            "stage": ind["stage"],
            "placed_count": ind["placed_count"],
            "fs_strict_pair_count": ind["fs_strict_pair_count"],
            "library_nonempty": audit["library_nonempty"],
            "retrieval_nonempty": audit["retrieval_nonempty"],
            "injection_nonempty": audit["injection_nonempty"],
            "gate_outcome": outcome,
            "selected_card_ids": audit["selected_card_ids"],
            "top_score": audit["top_score"],
            "injected_utf8_bytes": audit["injected_utf8_bytes"],
            "cross_stage_mismatch": is_cross_stage_error,
            "no_tradeoff_mismatch": is_no_tradeoff_error,
            "structurally_aligned_hit": is_aligned,
        })

    total = len(records)
    choice_steps = sum(1 for r in records if r["query"]["route"] == "CHOICE_REQUIRED")
    lib_ne = sum(1 for s in step_outputs if s["library_nonempty"])
    ret_ne = sum(1 for s in step_outputs if s["retrieval_nonempty"])
    inj_ne = sum(1 for s in step_outputs if s["injection_nonempty"])

    summary = {
        "preset_name": cfg["preset_name"],
        "library_scope": cfg["library_scope"],
        "scoring_mode": cfg["scoring_mode"],
        "min_score": cfg["min_score"],
        "enable_stage_gate": cfg["enable_stage_gate"],
        "enable_tradeoff_gate": cfg["enable_tradeoff_gate"],
        "exclude_same_source": cfg["exclude_same_source"],
        "injection_template": cfg["injection_template"],
        "total_denominator_steps": total,
        "choice_required_steps": choice_steps,
        "singleton_steps": sum(1 for r in records if r["query"]["route"] == "SINGLETON_BYPASS"),
        "empty_pool_steps": sum(1 for r in records if r["query"]["route"] == "STOP_NO_PHYSICAL_CANDIDATE"),
        "library_nonempty_steps": lib_ne,
        "retrieval_nonempty_steps": ret_ne,
        "injection_nonempty_steps": inj_ne,
        "hit_rate_all_steps": round(inj_ne / total, 4) if total else 0.0,
        "hit_rate_choice_steps": round(inj_ne / choice_steps, 4) if choice_steps else 0.0,
        "gate_rejection_rate_choice_steps": round((choice_steps - inj_ne) / choice_steps, 4) if choice_steps else 0.0,
        "cross_stage_misinjections": cross_stage_misinjections,
        "no_tradeoff_misinjections": no_tradeoff_misinjections,
        "structurally_aligned_injections": aligned_hits,
        "action_tradeoff_alignment_precision": round(aligned_hits / inj_ne, 4) if inj_ne else None,
        "mean_injected_bytes_when_hit": round(sum(injected_bytes_list) / len(injected_bytes_list), 1) if injected_bytes_list else 0.0,
        "mean_injected_chars_when_hit": round(sum(injected_chars_list) / len(injected_chars_list), 1) if injected_chars_list else 0.0,
        "same_source_mean_score": round(sum(same_source_scores) / len(same_source_scores), 6) if same_source_scores else None,
        "cross_source_mean_score": round(sum(cross_source_scores) / len(cross_source_scores), 6) if cross_source_scores else None,
        "same_minus_cross_score_gap": (
            round(
                (sum(same_source_scores) / len(same_source_scores))
                - (sum(cross_source_scores) / len(cross_source_scores)),
                6,
            )
            if same_source_scores and cross_source_scores
            else None
        ),
        "c1_historical_jev_on_fs_hits": {
            "picked_strictly_dominated_floor_pose": c1_jev_dominated_on_hits,
            "picked_pareto_floor_pose": c1_jev_pareto_floor_on_hits,
            "picked_nonfloor_pose": c1_jev_nonfloor_on_hits,
        },
        "gate_outcome_breakdown": gate_counts,
    }
    return summary, step_outputs


def run_offline_replay(
    repo_root: Path,
    output_dir: Path,
    *,
    presets: list[str] | None = None,
    config_override_path: Path | None = None,
) -> dict[str, Any]:
    """Execute 0-call offline replay diagnostics under offline_dataset_guard and write Tier-E outputs."""
    from .dataset_j4 import offline_dataset_guard

    repo_root = Path(repo_root).resolve()
    output_dir = Path(output_dir).resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "raw").mkdir(parents=True, exist_ok=True)

    preset_names = presets or [
        "G0_legacy_r0_opening",
        "G1_unified_soft_086_opening",
        "G2_gated_compact_opening",
        "G2_gated_compact_full",
        "G2_gated_compact_full_cross_source",
        "G3_gated_pool_cue_full",
    ]

    configs: list[dict[str, Any]] = []
    if config_override_path is not None:
        raw_cfg = json.loads(Path(config_override_path).read_text(encoding="utf-8"))
        configs.append(validate_retrieval_config(raw_cfg))
    else:
        configs = [make_retrieval_config(name) for name in preset_names]

    with offline_dataset_guard() as guard_counters:
        library = build_default_tier_e_library(repo_root)
        jn4_records = _load_jn4_saved_corpus(repo_root)
        c1_records = _load_c1_saved_corpus(repo_root)

        jn4_summaries = {}
        c1_summaries = {}
        detailed_results = {}

        for cfg in configs:
            name = cfg["preset_name"]
            jn4_sum, jn4_steps = _summarize_corpus_run(jn4_records, library, cfg)
            c1_sum, c1_steps = _summarize_corpus_run(c1_records, library, cfg)
            jn4_summaries[name] = jn4_sum
            c1_summaries[name] = c1_sum
            detailed_results[name] = {
                "JN4_216_STEPS": jn4_steps,
                "C1_44_STATES": c1_steps,
            }

        # Sample rendered injections for audit inspection (0 API calls)
        sample_c1_hit = next(r for r in c1_records if r["record_id"] == "baseline_4/D0002")
        sample_compact, _ = retrieve_experience(
            sample_c1_hit["query"],
            library,
            make_retrieval_config("G2_gated_compact_full"),
        )
        sample_cue, _ = retrieve_experience(
            sample_c1_hit["query"],
            library,
            make_retrieval_config("G3_gated_pool_cue_full"),
        )

    env_meta = _git_environment_metadata(repo_root)
    historical_jn4_archived = {
        "total_te_decisions": len(jn4_records),
        "historical_view_nonempty": sum(1 for r in jn4_records if r["historical_old_view_nonempty"]),
        "historical_body_injected": sum(1 for r in jn4_records if r["historical_old_injected"]),
        "historical_cross_stage_misinjections": sum(
            1 for r in jn4_records
            if r["historical_old_view_nonempty"] and r["query"]["structural_indicators"]["placed_count"] > 0
        ),
        "historical_mean_injected_bytes": round(
            sum(r["historical_old_bytes"] for r in jn4_records if r["historical_old_injected"])
            / max(1, sum(1 for r in jn4_records if r["historical_old_injected"])),
            1,
        ),
    }

    config_payload = {
        "experiment_id": output_dir.name,
        "experiment_tier": "tier_e",
        "experiment_kind": "offline_zero_call_gated_retrieval_diagnostic",
        "exposure_disclosure": "EXPOSED_EXPLORATION",
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "real_api_calls_authorized": 0,
        "real_api_calls_executed": 0,
        "environment": env_meta,
        "offline_guard_counters": dict(guard_counters),
        "evaluated_configs": configs,
        "experience_library_cards": [
            {
                "card_id": c["card_id"],
                "family_id": c["family_id"],
                "status": c["status"],
                "exposure_tag": c["exposure_tag"],
                "facts": c["facts"],
                "applicability_conditions": c["applicability_conditions"],
                "action_guidance": c["action_guidance"],
                "counterexamples_and_limits": c["counterexamples_and_limits"],
                "private_provenance": c["private_provenance"],
            }
            for c in library["cards"]
        ],
        "sample_rendered_injections_on_baseline_4_D0002": {
            "compact_structured_v1": sample_compact,
            "compact_with_public_pool_cue_v1": sample_cue,
        },
        "next_round_e2_probe_preset": {
            "experiment_tier": "tier_e",
            "experiment_kind": "single_step_prompt_adherence_probe",
            "exposure_disclosure": "EXPOSED_EXPLORATION",
            "model": "jev-1.14.0",
            "max_retries": 0,
            "max_sends": 52,
            "hard_budget_ceiling": 60,
            "redact_credentials": True,
            "target_states_with_strict_fs": [
                "baseline_4/D0002",
                "baseline_3/D0005",
                "baseline_6/D0005",
                "baseline_1/D0002",
            ],
            "gated_rejection_control_state": "baseline_2/D0003",
            "conditions": [
                "N_no_memory",
                "E_compact_structured_v1",
                "E_compact_with_public_pool_cue_v1",
                "G_generic_space_reminder",
            ],
            "repeats_per_condition_on_hit_states": 3,
            "single_step_check_on_rejected_control_state": 4,
            "stop_condition": (
                "Stop immediately on any HTTP/transport error, invalid response, or when 52 single-step "
                "calls complete; zero implicit retries."
            ),
        },
    }

    metrics_payload = {
        "experiment_id": output_dir.name,
        "exposure_disclosure": "EXPOSED_EXPLORATION",
        "real_api_calls_executed": 0,
        "git_short_commit": env_meta["git_short_commit"],
        "historical_jn4_archived_baseline": historical_jn4_archived,
        "corpus_JN4_216_STEPS_summary": jn4_summaries,
        "corpus_C1_44_STATES_summary": c1_summaries,
    }

    results_payload = {
        "experiment_id": output_dir.name,
        "exposure_disclosure": "EXPOSED_EXPLORATION",
        "real_api_calls_executed": 0,
        "denominators": {
            "JN4_216_STEPS": len(jn4_records),
            "C1_44_STATES": len(c1_records),
        },
        "per_preset_records": detailed_results,
    }

    (output_dir / "config.json").write_text(
        json.dumps(config_payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    (output_dir / "metrics.json").write_text(
        json.dumps(metrics_payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    (output_dir / "results.json").write_text(
        json.dumps(results_payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    (output_dir / "raw/README.txt").write_text(
        "Offline zero-call diagnostic round (0 API requests authorized or sent; no raw HTTP payloads).\n",
        encoding="utf-8",
    )
    return metrics_payload


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Tier-E Gated Experience Retrieval & Offline Zero-Call Replay")
    sub = parser.add_subparsers(dest="command", required=True)
    replay_p = sub.add_parser("replay", help="Run 0-call offline replay on saved JN4 and C1 states")
    replay_p.add_argument(
        "--repo-root",
        type=Path,
        default=Path(__file__).resolve().parents[4],
        help="Repository root path",
    )
    replay_p.add_argument(
        "--output",
        type=Path,
        required=True,
        help="Tier-E output directory (e.g. semantic_pallet_planner/outputs/EXP_TIER_E_...)",
    )
    replay_p.add_argument(
        "--config",
        type=Path,
        default=None,
        help="Optional single custom JSON config file to evaluate",
    )
    replay_p.add_argument(
        "--presets",
        nargs="*",
        default=None,
        help="Optional subset of preset names to evaluate",
    )
    e2_p = sub.add_parser("e2-probe", help="Delegate to Tier-E Stage E2 single-step probe runner")
    e2_p.add_argument("probe_args", nargs=argparse.REMAINDER, help="Arguments forwarded to packaging_tier_e_probe")
    args = parser.parse_args(argv)
    if args.command == "replay":
        summary = run_offline_replay(
            args.repo_root,
            args.output,
            presets=args.presets,
            config_override_path=args.config,
        )
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0
    if args.command == "e2-probe":
        from . import packaging_tier_e_probe

        return packaging_tier_e_probe.main(args.probe_args)
    return 1


if __name__ == "__main__":
    sys.exit(main())

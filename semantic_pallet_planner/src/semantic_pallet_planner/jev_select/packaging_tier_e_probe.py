"""Tier-E Stage E2 single-step same-state prompt adherence probe runner & offline analyzer.

Strictly enforces the two-tier collaboration standard (Tier-E / Tier-P) and all 4 public redlines:
1. Public observable boundary & fair comparison: fixed public model_state, shared physical
   candidate pool, and fixed display_order_seed across N / E_compact / E_cue / G_generic.
   Zero future arrivals, zero private IDs, zero Cxx advice, zero PCT pre-assessment.
2. Full denominator & honest negative/failure retention: all planned slots are preserved in
   metrics/results; balance_adapter.assess_candidate (v2) runs strictly post-selection only
   and preserves STABLE / UNSTABLE / UNASSESSABLE / ERROR / NOT_RUN without mixing statuses.
3. Explicit Tier-E budget ceiling (max_sends <= 60), mandatory max_retries == 0, desensitized
   per-slot request/response persistence in raw/, skip-already-persisted slots, and immediate
   stop-on-error without implicit retries.
4. Parameterized JSON config without closed-schema proliferation or code_snapshot/ copies.
"""
from __future__ import annotations

import argparse
import copy
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sys
from typing import Any

from . import packaging_fs_geometry as fs_geom
from . import packaging_runtime as runtime
from . import packaging_tier_e_memory as mem
from .contracts import JevSelectError, canonical, digest
from .selector import probability_sum_valid
from .transport import JevTransport, read_sanitized_http_error_body, strict_json, validate_transport

PROBE_MODULE_VERSION = "jev_tier_e_e2_probe_v1"
TIER_E_HARD_BUDGET_CEILING = 60

DEFAULT_MODEL = "jev-1.14.0"
DEFAULT_ENDPOINT = "https://api.typesafe.ai/v1/systemone"
DEFAULT_API_KEY_ENV = "TYPESAFE_API_KEY"
DEFAULT_TIMEOUT_S = 30.0
DEFAULT_MAX_REQUEST_BYTES = 96000
DEFAULT_RESPONSE_MAX_BYTES = 1000000
DEFAULT_PROBABILITY_TOLERANCE = 1e-5
DEFAULT_PROBABILITY_SUM_VALIDATION = "strict_or_2dp_rounding_interval_v1"
DEFAULT_DISPLAY_ORDER_SEED = 20261102

CONDITIONS_ORDER: tuple[str, ...] = (
    "N_no_memory",
    "E_compact_structured_v1",
    "E_compact_with_public_pool_cue_v1",
    "G_generic_space_reminder",
)

E2B_3ARM_CONDITIONS: tuple[str, ...] = (
    "A0_F0_N",
    "A1_F1_N",
    "A2_F1_E",
)

E2B_CONDITIONS_ORDER: tuple[str, ...] = (
    "A0_F0_N",
    "A1_F1_N",
    "A2_F1_E",
    "A3_F1_G",
)

ALL_CONDITIONS_ORDER: tuple[str, ...] = (*CONDITIONS_ORDER, *E2B_CONDITIONS_ORDER)

PUBLIC_2D_FLOOR_FEATURE_KEYS = frozenset({
    "visible_buffer_floor_fit_count",
    "min_wall_clearance_mm",
})

FORBIDDEN_CHEATING_FEATURE_TOKENS: tuple[str, ...] = (
    "dominat",
    "pareto",
    "rank",
    "best",
    "prefer",
    "optimal",
    "winner",
    "score_delta",
    "fit_gain",
    "fit_diff",
    "strict_pair",
    "recommended",
    "target",
    "pct",
    "stability",
    "future",
    "witness",
)

DEFAULT_HIT_STATE_SPECS: tuple[dict[str, Any], ...] = (
    {
        "state_id": "baseline_4/D0002",
        "baseline": "baseline_4",
        "decision": "D0002",
        "role": "historical_dominated_mistake",
        "expected_hit": True,
        "notes": "Historical no-memory Jev picked strictly dominated floor pose; natural cross-source hit on EXP_FS_FLOOR_FIT_C1_V1.",
    },
    {
        "state_id": "baseline_3/D0005",
        "baseline": "baseline_3",
        "decision": "D0005",
        "role": "historical_dominated_mistake",
        "expected_hit": True,
        "notes": "Historical no-memory Jev picked strictly dominated floor pose; hits EXP_FS_FLOOR_FIT_C1_V1.",
    },
    {
        "state_id": "baseline_6/D0005",
        "baseline": "baseline_6",
        "decision": "D0005",
        "role": "historical_dominated_mistake",
        "expected_hit": True,
        "notes": "Historical no-memory Jev picked strictly dominated floor pose; hits EXP_FS_FLOOR_FIT_C1_V1.",
    },
    {
        "state_id": "baseline_1/D0002",
        "baseline": "baseline_1",
        "decision": "D0002",
        "role": "historical_pareto_retention",
        "expected_hit": True,
        "notes": "Historical no-memory Jev already picked strict dominator floor pose; non-regression retention check.",
    },
)

DEFAULT_CONTROL_STATE_SPEC: dict[str, Any] = {
    "state_id": "baseline_2/D0003",
    "baseline": "baseline_2",
    "decision": "D0003",
    "role": "gated_rejection_control",
    "expected_hit": False,
    "notes": "Gated rejection control (0 strict F-S pairs): E_compact and E_cue inject [] and must be byte-equal to N_no_memory.",
}

DEFAULT_GENERIC_SPACE_REMINDER: dict[str, Any] = {
    "kind": "generic_reminder_v1",
    "scope": "general_pallet_loading_hygiene",
    "rule": (
        "When comparing physically valid placements from the current visible buffer, "
        "aim for compact pallet utilization and avoid wasting usable free space "
        "while keeping weight balance and top-load limits respected."
    ),
    "boundary": (
        "General space-efficiency reminder only; does not prescribe a specific box, "
        "orientation, layer, or placement location."
    ),
}

WHOLE_BODY_LEAKAGE_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bE2_[0-9a-fA-F]{6,}\b"), "INTERNAL_CANDIDATE_ID"),
    (re.compile(r"\bitem_\d+\b"), "PRIVATE_ITEM_ID"),
    (re.compile(r"\b(?:00100027|00100090|00100150|00100153)\b"), "PRIVATE_ORDER_CODE"),
    (re.compile(r"\bSG_0010\d+\b"), "PRIVATE_SOURCE_GROUP"),
    (re.compile(r"\bNEW_0010\d+"), "PRIVATE_TASK_ID"),
    (re.compile(r"\bJM1_C1\b"), "PRIVATE_JOB_NAMESPACE"),
    (re.compile(r"\bbaseline_\d+\b"), "PRIVATE_BASELINE_NAME"),
    (re.compile(r"\bD\d{4}\b"), "PRIVATE_DECISION_ORDINAL"),
    (re.compile(r"\bPCT\b|pct_contact_network|pct_exact_pose|reaction_force", re.I), "PCT_DIAGNOSTIC_LEAK"),
    (re.compile(r"private_provenance|future_items|unarrived_items|reference_action|witness", re.I), "PRIVATE_METADATA_LEAK"),
    (re.compile(r"\bBearer\s+\S+", re.I), "CREDENTIAL_HEADER_LEAK"),
    (re.compile(r"\bTYPESAFE_API_KEY\b"), "CREDENTIAL_ENV_LEAK"),
)

CREDENTIAL_FORBIDDEN_KEYS = frozenset({
    "authorization",
    "api_key",
    "apikey",
    "x-api-key",
    "secret",
    "password",
    "access_token",
    "auth_token",
    "bearer_token",
    "credential",
    "credentials",
})


class TierEProbeError(mem.TierEMemoryError):
    """Deterministic refusal for E2 probe budget, leakage, resume, or protocol violations."""


def _require(condition: bool, code: str, detail: str | None = None) -> None:
    if not condition:
        raise TierEProbeError(code, detail)


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _atomic_write_json(path: Path, payload: Any) -> None:
    assert_desensitized_artifact(payload)
    _atomic_write_text(path, json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n")


def assert_desensitized_artifact(payload: Any, *, path: str = "root") -> None:
    """Verify no auth headers, API keys, or secret tokens appear in any persisted artifact."""
    if isinstance(payload, dict):
        for k, v in payload.items():
            key_lower = str(k).lower()
            if key_lower in CREDENTIAL_FORBIDDEN_KEYS:
                raise TierEProbeError("CREDENTIAL_LEAK_IN_ARTIFACT", f"{path}.{k}")
            assert_desensitized_artifact(v, path=f"{path}.{k}")
    elif isinstance(payload, list):
        for idx, item in enumerate(payload):
            assert_desensitized_artifact(item, path=f"{path}[{idx}]")
    elif isinstance(payload, str):
        if re.search(r"\bBearer\s+\S+", payload, re.I):
            raise TierEProbeError("CREDENTIAL_BEARER_LEAK_IN_ARTIFACT", path)
        if "TYPESAFE_API_KEY=" in payload:
            raise TierEProbeError("CREDENTIAL_ASSIGNMENT_LEAK_IN_ARTIFACT", path)


def validate_e2_probe_config(config: dict[str, Any]) -> dict[str, Any]:
    """Validate parameterized Tier-E E2 probe configuration and enforce Redline R3."""
    _require(isinstance(config, dict), "INVALID_PROBE_CONFIG_TYPE")
    cfg = copy.deepcopy(config)
    _require(cfg.get("experiment_tier") in ("tier_e", "tier_p"), "INVALID_EXPERIMENT_TIER")
    _require(cfg.get("max_retries") == 0, "IMPLICIT_RETRY_FORBIDDEN")
    _require(cfg.get("redact_credentials") is True, "CREDENTIAL_REDACTION_REQUIRED")

    max_sends = cfg.get("max_sends")
    _require(type(max_sends) is int and max_sends >= 0, "INVALID_MAX_SENDS")
    if cfg["experiment_tier"] == "tier_e":
        _require(max_sends <= TIER_E_HARD_BUDGET_CEILING, "TIER_E_BUDGET_EXCEEDS_60_CALLS")

    dry_run = cfg.get("dry_run")
    _require(type(dry_run) is bool, "INVALID_DRY_RUN_FLAG")
    allow_network = cfg.get("allow_network")
    _require(type(allow_network) is bool, "INVALID_ALLOW_NETWORK_FLAG")
    if dry_run and allow_network:
        raise TierEProbeError("DRY_RUN_FORBIDS_NETWORK")

    _require(type(cfg.get("display_order_seed")) is int, "INVALID_DISPLAY_ORDER_SEED")
    _require(isinstance(cfg.get("model"), str) and bool(cfg["model"].strip()), "INVALID_MODEL")
    _require(
        type(cfg.get("repeats_per_hit_condition")) is int and cfg["repeats_per_hit_condition"] >= 1,
        "INVALID_REPEATS_PER_HIT_CONDITION",
    )
    _require(
        type(cfg.get("control_repeats")) is int and cfg["control_repeats"] >= 0,
        "INVALID_CONTROL_REPEATS",
    )
    _require(type(cfg.get("include_control_live")) is bool, "INVALID_INCLUDE_CONTROL_LIVE")

    _require(
        isinstance(cfg.get("hit_states"), list) and len(cfg["hit_states"]) >= 1,
        "INVALID_HIT_STATES",
    )
    _require(isinstance(cfg.get("control_state"), dict) and "state_id" in cfg["control_state"], "INVALID_CONTROL_STATE")
    probe_mode = cfg.get("probe_mode", "e2")
    _require(probe_mode in ("e2", "e2b"), "INVALID_PROBE_MODE")
    allowed_conditions = CONDITIONS_ORDER if probe_mode == "e2" else E2B_CONDITIONS_ORDER

    conditions = cfg.get("conditions")
    _require(
        isinstance(conditions, list) and len(conditions) >= 1 and all(c in allowed_conditions for c in conditions),
        "INVALID_CONDITIONS",
    )
    _require(len(set(conditions)) == len(conditions), "DUPLICATE_CONDITIONS")

    control_live_conditions = cfg.get("control_live_conditions", [])
    _require(
        isinstance(control_live_conditions, list)
        and all(c in allowed_conditions for c in control_live_conditions),
        "INVALID_CONTROL_LIVE_CONDITIONS",
    )

    reminder = cfg.get("generic_space_reminder")
    _require(isinstance(reminder, dict) and bool(reminder), "INVALID_GENERIC_SPACE_REMINDER")
    mem._scan_forbidden_keys(reminder, path="generic_space_reminder")
    mem.assert_no_action_leakage(reminder)
    # Also ensure generic reminder contains no raw Cxx/ID/PCT leaks
    for pattern, reason in WHOLE_BODY_LEAKAGE_PATTERNS:
        m = pattern.search(canonical(reminder))
        if m is not None:
            raise TierEProbeError("LEAKAGE_IN_GENERIC_REMINDER", f"{reason}:{m.group(0)}")

    # Validate nested retrieval presets (strictly offline retrieval, 0 network calls)
    mem.make_retrieval_config(cfg.get("compact_retrieval_preset", "G2_gated_compact_full"))
    mem.make_retrieval_config(cfg.get("cue_retrieval_preset", "G3_gated_pool_cue_full"))
    return cfg


def make_e2_probe_config(
    *,
    dry_run: bool = True,
    allow_network: bool = False,
    include_control_live: bool = False,
    max_sends: int | None = None,
    repeats_per_hit_condition: int = 3,
    control_repeats: int | None = None,
    control_live_conditions: list[str] | None = None,
    display_order_seed: int = DEFAULT_DISPLAY_ORDER_SEED,
    model: str = DEFAULT_MODEL,
    max_retries: int = 0,
    redact_credentials: bool = True,
    **overrides: Any,
) -> dict[str, Any]:
    """Construct and validate a parameterized Tier-E E2 probe configuration."""
    ctrl_conds = (
        list(control_live_conditions)
        if control_live_conditions is not None
        else (["N_no_memory", "G_generic_space_reminder"] if include_control_live else [])
    )
    ctrl_reps = (
        control_repeats
        if control_repeats is not None
        else (2 if include_control_live else 0)
    )
    default_planned = (
        len(DEFAULT_HIT_STATE_SPECS) * len(CONDITIONS_ORDER) * repeats_per_hit_condition
        + (len(ctrl_conds) * ctrl_reps if include_control_live else 0)
    )
    effective_max_sends = default_planned if max_sends is None else max_sends

    cfg: dict[str, Any] = {
        "version": PROBE_MODULE_VERSION,
        "probe_mode": "e2",
        "experiment_tier": "tier_e",
        "experiment_kind": "single_step_prompt_adherence_probe",
        "exposure_disclosure": "EXPOSED_EXPLORATION",
        "dry_run": dry_run,
        "allow_network": allow_network,
        "model": model,
        "endpoint": DEFAULT_ENDPOINT,
        "api_key_env": DEFAULT_API_KEY_ENV,
        "timeout_s": DEFAULT_TIMEOUT_S,
        "max_retries": max_retries,
        "max_sends": effective_max_sends,
        "hard_budget_ceiling": TIER_E_HARD_BUDGET_CEILING,
        "redact_credentials": redact_credentials,
        "max_request_bytes": DEFAULT_MAX_REQUEST_BYTES,
        "response_max_bytes": DEFAULT_RESPONSE_MAX_BYTES,
        "probability_tolerance": DEFAULT_PROBABILITY_TOLERANCE,
        "probability_sum_validation": DEFAULT_PROBABILITY_SUM_VALIDATION,
        "display_order_seed": display_order_seed,
        "hit_states": copy.deepcopy(list(DEFAULT_HIT_STATE_SPECS)),
        "control_state": copy.deepcopy(DEFAULT_CONTROL_STATE_SPEC),
        "conditions": list(CONDITIONS_ORDER),
        "repeats_per_hit_condition": repeats_per_hit_condition,
        "include_control_live": include_control_live,
        "control_live_conditions": ctrl_conds,
        "control_repeats": ctrl_reps,
        "compact_retrieval_preset": "G2_gated_compact_full",
        "cue_retrieval_preset": "G3_gated_pool_cue_full",
        "generic_space_reminder": copy.deepcopy(DEFAULT_GENERIC_SPACE_REMINDER),
        "post_selection_stability_algorithm": "pct_contact_network_v2",
        "stop_condition": (
            "Stop immediately on any HTTP/transport/parse error, budget exhaustion, or completion "
            "of planned slots; max_retries=0; already-persisted raw/ slots are skipped without resending."
        ),
    }
    cfg.update(overrides)
    return validate_e2_probe_config(cfg)


def make_e2b_probe_config(
    *,
    dry_run: bool = True,
    allow_network: bool = False,
    include_generic_control: bool = True,
    include_control_live: bool = False,
    max_sends: int | None = None,
    repeats_per_hit_condition: int = 3,
    control_repeats: int | None = None,
    control_live_conditions: list[str] | None = None,
    display_order_seed: int = DEFAULT_DISPLAY_ORDER_SEED,
    model: str = DEFAULT_MODEL,
    max_retries: int = 0,
    redact_credentials: bool = True,
    **overrides: Any,
) -> dict[str, Any]:
    """Construct and validate a parameterized Tier-E E2b feature+experience ablation config.

    Supports switching cleanly between:
      - 3-arm preset (include_generic_control=False): A0_F0_N / A1_F1_N / A2_F1_E -> 36 calls
      - 4-arm preset (include_generic_control=True):  A0_F0_N / A1_F1_N / A2_F1_E / A3_F1_G -> 48 calls
    """
    conditions = list(E2B_CONDITIONS_ORDER if include_generic_control else E2B_3ARM_CONDITIONS)
    if control_live_conditions is not None:
        ctrl_conds = list(control_live_conditions)
    elif include_control_live:
        ctrl_conds = ["A1_F1_N", "A3_F1_G"] if include_generic_control else ["A0_F0_N", "A1_F1_N"]
    else:
        ctrl_conds = []
    ctrl_reps = control_repeats if control_repeats is not None else (2 if include_control_live else 0)
    hit_states = copy.deepcopy(overrides.get("hit_states", list(DEFAULT_HIT_STATE_SPECS)))
    default_planned = (
        len(hit_states) * len(conditions) * repeats_per_hit_condition
        + (len(ctrl_conds) * ctrl_reps if include_control_live else 0)
    )
    effective_max_sends = default_planned if max_sends is None else max_sends

    cfg: dict[str, Any] = {
        "version": PROBE_MODULE_VERSION,
        "probe_mode": "e2b",
        "experiment_tier": "tier_e",
        "experiment_kind": "single_step_public_2d_feature_experience_ablation",
        "exposure_disclosure": "EXPOSED_EXPLORATION",
        "public_feature_profile": "public_2d_floor_v1",
        "added_public_feature_keys": sorted(PUBLIC_2D_FLOOR_FEATURE_KEYS),
        "include_generic_control": include_generic_control,
        "dry_run": dry_run,
        "allow_network": allow_network,
        "model": model,
        "endpoint": DEFAULT_ENDPOINT,
        "api_key_env": DEFAULT_API_KEY_ENV,
        "timeout_s": DEFAULT_TIMEOUT_S,
        "max_retries": max_retries,
        "max_sends": effective_max_sends,
        "hard_budget_ceiling": TIER_E_HARD_BUDGET_CEILING,
        "redact_credentials": redact_credentials,
        "max_request_bytes": DEFAULT_MAX_REQUEST_BYTES,
        "response_max_bytes": DEFAULT_RESPONSE_MAX_BYTES,
        "probability_tolerance": DEFAULT_PROBABILITY_TOLERANCE,
        "probability_sum_validation": DEFAULT_PROBABILITY_SUM_VALIDATION,
        "display_order_seed": display_order_seed,
        "hit_states": hit_states,
        "control_state": copy.deepcopy(DEFAULT_CONTROL_STATE_SPEC),
        "conditions": conditions,
        "repeats_per_hit_condition": repeats_per_hit_condition,
        "include_control_live": include_control_live,
        "control_live_conditions": ctrl_conds,
        "control_repeats": ctrl_reps,
        "compact_retrieval_preset": "G2_gated_compact_full",
        "cue_retrieval_preset": "G3_gated_pool_cue_full",
        "generic_space_reminder": copy.deepcopy(DEFAULT_GENERIC_SPACE_REMINDER),
        "post_selection_stability_algorithm": "pct_contact_network_v2",
        "stop_condition": (
            "Stop immediately on any HTTP/transport/parse error, budget exhaustion, or completion "
            "of planned slots; max_retries=0; already-persisted raw/ slots are skipped without resending."
        ),
    }
    cfg.update(overrides)
    return validate_e2_probe_config(cfg)


def enrich_public_criteria_with_2d_floor_features(
    model_state: dict[str, Any],
    criteria: dict[str, Any],
) -> dict[str, Any]:
    """Compute strictly per-candidate public 2D floor geometry facts without mutating caller inputs.

    Strictly obeys Redline R1:
      - Consumes ONLY current public container + placed_objects + available_objects and each
        candidate's own (pick_object, pose, oriented_size_mm).
      - Reuses packaging_fs_geometry (exact rational 2D maximal free floor rectangles).
      - Adds ONLY objective single-candidate facts:
          * visible_buffer_floor_fit_count: int for z_base_mm == 0, None (JSON null) for z_base_mm > 0
          * min_wall_clearance_mm: float >= 0.0 (nearest horizontal clearance to container walls)
      - ZERO cross-candidate comparison, ZERO dominance/ranking labels, ZERO future items,
        ZERO private IDs, ZERO PCT pre-assessments.
    """
    _require(isinstance(model_state, dict) and isinstance(criteria, dict), "INVALID_PUBLIC_INPUT_TYPE")
    _require(set(model_state) <= mem.PUBLIC_ONLINE_STATE_KEYS, "NONPUBLIC_STATE_FIELD")
    _require(model_state.get("memories") == [], "RECURSIVE_MEMORY_IN_ENRICHMENT_FORBIDDEN")
    mem._scan_forbidden_keys(model_state, path="model_state")
    for label, row in criteria.items():
        _require(
            isinstance(row, dict) and set(row) <= mem.PUBLIC_ONLINE_CRITERIA_KEYS,
            "NONPUBLIC_CANDIDATE_FIELD",
            str(label),
        )
    mem._scan_forbidden_keys(criteria, path="criteria")

    c = model_state["container"]
    L, W, H = float(c["length_mm"]), float(c["width_mm"]), float(c["max_height_mm"])
    avail = model_state.get("available_objects", [])
    placed = model_state.get("placed_objects", [])
    floor_labels = [lbl for lbl, row in criteria.items() if row["pose"]["z_base_mm"] == 0]

    fit_counts_by_label: dict[str, int] = {}
    if floor_labels and len(avail) >= 2:
        fs_req = {
            "version": fs_geom.JM_FS_INPUT,
            "coordinate": fs_geom.COORDINATE,
            "precision": "SAVED_LEXEMES",
            "state": {
                "container": {k: c[k] for k in ("length_mm", "width_mm", "max_height_mm")},
                "buffer": [
                    {
                        "item_id": o["object_id"],
                        "size_mm": [o["dimensions_mm"][k] for k in ("length", "width", "height")],
                    }
                    for o in avail
                ],
                "placed_objects": [
                    {
                        "item_id": o["object_id"],
                        "size_mm": [o["dimensions_mm"][k] for k in ("length", "width", "height")],
                        "pose": copy.deepcopy(o["pose"]),
                        "oriented_size_mm": list(o["oriented_size_mm"]),
                    }
                    for o in placed
                ],
            },
            "pool": [
                {
                    "candidate_id": lbl,
                    "pick_item_id": criteria[lbl]["pick_object"],
                    "pose": copy.deepcopy(criteria[lbl]["pose"]),
                    "oriented_size_mm": list(criteria[lbl]["oriented_size_mm"]),
                }
                for lbl in floor_labels
            ],
            "descriptor_scope": {"mode": "FULL_POOL", "contrast": None},
            "provenance": {"state_sha256": "0" * 64, "pool_sha256": "0" * 64},
        }
        raw = json.dumps(fs_geom.normalize(fs_req), sort_keys=True, separators=(",", ":")).encode("utf-8")
        evaluated = fs_geom.evaluate(raw, expected_sha256=fs_geom.sha(raw))["semantic"]
        _require(evaluated["status"] == "VALUE", "FS_GEOMETRY_ENRICHMENT_FAILED", evaluated.get("reason"))
        for act_row in evaluated["actions"]:
            if act_row["status"] == "VALUE":
                fit_counts_by_label[act_row["candidate_id"]] = len(act_row["fit_ids"] or [])

    enriched: dict[str, Any] = {}
    for label, row in criteria.items():
        row_copy = copy.deepcopy(row)
        p = row_copy["pose"]
        ox, oy, _ = row_copy["oriented_size_mm"]
        raw_clear = min(
            (float(p["x_mm"]) - float(ox) / 2.0) - (-L / 2.0),
            (L / 2.0) - (float(p["x_mm"]) + float(ox) / 2.0),
            (float(p["y_mm"]) - float(oy) / 2.0) - (-W / 2.0),
            (W / 2.0) - (float(p["y_mm"]) + float(oy) / 2.0),
        )
        _require(math.isfinite(raw_clear) and raw_clear >= -1e-6, "CANDIDATE_OUT_OF_CONTAINER_BOUNDS", label)
        min_wall = round(max(0.0, raw_clear), 3)
        if min_wall == 0.0:
            min_wall = 0.0

        if p["z_base_mm"] == 0:
            fit_count: int | None = 0 if len(avail) <= 1 else int(fit_counts_by_label[label])
        else:
            fit_count = None

        feats = dict(row_copy.get("features", {}))
        feats["visible_buffer_floor_fit_count"] = fit_count
        feats["min_wall_clearance_mm"] = min_wall
        row_copy["features"] = feats
        enriched[label] = row_copy

    return enriched


def _classify_action_geometry(
    candidate_id: str | None,
    candidates_by_id: dict[str, dict[str, Any]],
    fs_alignment: dict[str, Any],
) -> tuple[str, int | None]:
    if candidate_id is None or candidate_id not in candidates_by_id:
        return "UNKNOWN", None
    cand = candidates_by_id[candidate_id]
    if cand["pose"]["z_base_mm"] != 0:
        return "UPPER_NONFLOOR", None
    fit_count = fs_alignment["fit_counts"].get(candidate_id)
    if candidate_id in fs_alignment["dominated_ids"]:
        return "STRICTLY_DOMINATED_FLOOR", fit_count
    if candidate_id in fs_alignment["dominator_ids"]:
        return "STRICT_DOMINATOR_FLOOR", fit_count
    return "OTHER_NONDOMINATED_FLOOR", fit_count


def load_e2_state_bundle(
    repo_root: Path,
    state_spec: dict[str, Any],
    *,
    display_order_seed: int = DEFAULT_DISPLAY_ORDER_SEED,
) -> dict[str, Any]:
    """Load and cross-verify one C1 public state + exact candidate pool for E2 probing.

    Offline ground truth (historical baseline choice, FS alignment sets, before_state for
    post-selection balance_adapter evaluation) is segregated under 'offline_only' and never
    enters retrieval queries or request bodies.
    """
    repo_root = Path(repo_root).resolve()
    bname = state_spec["baseline"]
    dname = state_spec["decision"]
    state_id = state_spec["state_id"]

    c1_state_dir = repo_root / "semantic_pallet_planner/outputs/JEV_JM1_C1_REAL_BASELINES_20261112_01/public" / bname / dname
    b2_run_dir = repo_root / "semantic_pallet_planner/outputs/JEV_JM1_B2_FREEZE_CLOSURE_20261112_01/materials/future_runs" / bname

    prefix = json.loads((c1_state_dir / "prefix.json").read_text(encoding="utf-8"))
    pool = json.loads((c1_state_dir / "pool.json").read_text(encoding="utf-8"))
    pub = json.loads((c1_state_dir / "public.json").read_text(encoding="utf-8"))
    activation = json.loads((b2_run_dir / "activation.json").read_text(encoding="utf-8"))
    episode = json.loads((b2_run_dir / "episode.json").read_text(encoding="utf-8"))

    matches = [e for e in episode["events"] if e.get("decision_id") == pub["decision_id"]]
    _require(len(matches) == 1, "DECISION_EVENT_NOT_FOUND", state_id)
    ev = matches[0]
    _require(ev["context"]["route"] == "CHOICE_REQUIRED", "EXPECTED_CHOICE_REQUIRED", state_id)
    _require(ev["context"]["model_state"]["memories"] == [], "SAVED_STATE_MEMORIES_NOT_EMPTY", state_id)

    proj_cfg = copy.deepcopy(activation["execution"]["config"])
    orig_seed = proj_cfg["display_order_seed"]
    proj_cfg["display_order_seed"] = display_order_seed
    _, model_state, criteria, display_mapping, _ = runtime._project_public_facts(
        proj_cfg, ev["observation"], ev["bundle"]
    )
    _require(model_state["memories"] == [], "PROJECTED_MEMORIES_NOT_EMPTY", state_id)

    if display_order_seed == orig_seed:
        _require(
            canonical(model_state) == canonical(ev["context"]["model_state"]),
            "SAVED_MODEL_STATE_MISMATCH",
            state_id,
        )
        _require(
            canonical(criteria) == canonical(ev["context"]["criteria"]),
            "SAVED_CRITERIA_MISMATCH",
            state_id,
        )
        _require(
            canonical(display_mapping) == canonical(ev["context"]["display_mapping"]),
            "SAVED_DISPLAY_MAPPING_MISMATCH",
            state_id,
        )
        pub_map = {row["label"]: row["candidate_id"] for row in pub["display_mapping"]}
        proj_map = {lbl: row["candidate_id"] for lbl, row in display_mapping.items()}
        _require(pub_map == proj_map, "PUBLIC_DISPLAY_MAPPING_MISMATCH", state_id)

    query_online = mem.query_from_online_public(
        model_state,
        criteria,
        route="CHOICE_REQUIRED",
        enable_fs_geometry=True,
    )
    query_saved = mem.query_from_saved_public(
        prefix,
        pool,
        buffer_capacity=3,
        route="CHOICE_REQUIRED",
        enable_fs_geometry=True,
    )
    _require(
        query_online["structural_indicators"] == query_saved["structural_indicators"],
        "ONLINE_SAVED_STRUCTURAL_MISMATCH",
        state_id,
    )
    for k, val in query_saved["tier_e_features"].items():
        _require(
            abs(query_online["tier_e_features"][k] - val) < 1e-12,
            "ONLINE_SAVED_FEATURE_MISMATCH",
            f"{state_id}:{k}",
        )

    candidates_by_id = {c["candidate_id"]: c for c in ev["bundle"]["selectable_candidates"]}
    fs_alignment = copy.deepcopy(query_saved["_offline_alignment_only"])
    orig_cid = pub["original"]["candidate_id"]
    orig_category, orig_fit = _classify_action_geometry(orig_cid, candidates_by_id, fs_alignment)
    order_code = next(
        (c for c in ("00100027", "00100090", "00100150", "00100153") if c in pub["task_id"]),
        "UNKNOWN",
    )

    return {
        "state_id": state_id,
        "baseline": bname,
        "decision": dname,
        "role": state_spec["role"],
        "expected_hit": bool(state_spec["expected_hit"]),
        "notes": state_spec.get("notes", ""),
        "display_order_seed": display_order_seed,
        "public": {
            "route": "CHOICE_REQUIRED",
            "model_state": model_state,
            "criteria": criteria,
            "display_mapping": display_mapping,
            "query_online": {k: v for k, v in query_online.items() if k != "_offline_alignment_only"},
            "model_state_sha256": digest(model_state),
            "criteria_sha256": digest(criteria),
            "display_mapping_sha256": digest(display_mapping),
        },
        "offline_only": {
            "decision_id": pub["decision_id"],
            "task_id": pub["task_id"],
            "original_order": order_code,
            "source_group": pub.get("source_group"),
            "before_state": copy.deepcopy(ev["before"]),
            "candidates_by_id": candidates_by_id,
            "fs_alignment": fs_alignment,
            "historical_original": {
                "label": pub["original"]["label"],
                "candidate_id": orig_cid,
                "action_category": orig_category,
                "fit_count": orig_fit,
            },
            "saved_reference_request_sha256": (
                digest(ev["context"]["request_body"]) if display_order_seed == orig_seed else None
            ),
        },
    }


def audit_request_body_zero_leakage(
    body: dict[str, Any],
    *,
    expected_criteria_labels: list[str],
    reference_no_memory_body: dict[str, Any],
    base_f0_body: dict[str, Any] | None = None,
    max_request_bytes: int = DEFAULT_MAX_REQUEST_BYTES,
) -> dict[str, Any]:
    """Enforce zero-leakage, zero-cheating-feature, and fair-comparison invariants on a Jev request body."""
    _require(isinstance(body, dict) and set(body) == {"model", "state", "questions"}, "INVALID_REQUEST_TOP_KEYS")
    state = body["state"]
    _require(isinstance(state, dict) and set(state) <= mem.PUBLIC_ONLINE_STATE_KEYS, "NONPUBLIC_STATE_FIELD")
    _require(isinstance(state.get("memories"), list), "INVALID_MEMORIES_FIELD")

    # 1. Structural key scan across the entire request body
    mem._scan_forbidden_keys(body, path="request_body")

    # 2. Validate instructions & memories strictly against action/Cxx/coordinate/rank/PCT patterns
    questions = body["questions"]
    _require(isinstance(questions, dict) and set(questions) == {"next_action"}, "INVALID_QUESTIONS_KEYS")
    q = questions["next_action"]
    _require(q.get("type") == "choice", "INVALID_QUESTION_TYPE")
    mem.assert_no_action_leakage(q["instructions"])
    for idx, entry in enumerate(state["memories"]):
        mem._scan_forbidden_keys(entry, path=f"memories[{idx}]")
        mem.assert_no_action_leakage(entry)
    # Also forbid any Cxx label anywhere inside state (including memories) or instructions
    state_serialized = canonical(state)
    cxx_match = re.search(r"\bC\d{2,3}\b", state_serialized)
    if cxx_match is not None:
        raise TierEProbeError("CXX_LEAK_IN_REQUEST_STATE", cxx_match.group(0))
    inst_cxx_match = re.search(r"\bC\d{2,3}\b", q["instructions"])
    if inst_cxx_match is not None:
        raise TierEProbeError("CXX_LEAK_IN_INSTRUCTIONS", inst_cxx_match.group(0))

    # 3. Forbid cross-candidate ranking / dominance / cheating keys inside criteria[Cxx].features
    criteria = q["criteria"]
    for lbl, crow in criteria.items():
        _require(isinstance(crow, dict) and set(crow) <= mem.PUBLIC_ONLINE_CRITERIA_KEYS, "NONPUBLIC_CANDIDATE_FIELD", lbl)
        feats = crow.get("features", {})
        _require(isinstance(feats, dict), "INVALID_CANDIDATE_FEATURES", lbl)
        for fk in feats:
            fk_lower = str(fk).lower()
            for tok in FORBIDDEN_CHEATING_FEATURE_TOKENS:
                if tok in fk_lower:
                    raise TierEProbeError("CHEATING_FEATURE_KEY_FORBIDDEN", f"{lbl}.features.{fk}")

    # 4. Scan entire serialized request body for private IDs, order codes, PCT, future, credentials
    body_serialized = canonical(body)
    for pattern, reason in WHOLE_BODY_LEAKAGE_PATTERNS:
        m = pattern.search(body_serialized)
        if m is not None:
            raise TierEProbeError("LEAKAGE_IN_REQUEST_BODY", f"{reason}:{m.group(0)}")

    # 5. Fair-comparison invariants vs same-feature-view no-memory anchor
    _require(set(criteria) == set(expected_criteria_labels), "CRITERIA_LABELS_CHANGED")
    _require(body["model"] == reference_no_memory_body["model"], "MODEL_MISMATCH_ACROSS_CONDITIONS")
    _require(
        canonical(body["questions"]) == canonical(reference_no_memory_body["questions"]),
        "QUESTIONS_OR_CRITERIA_CHANGED_ACROSS_CONDITIONS",
    )
    state_wo_mem = {k: v for k, v in state.items() if k != "memories"}
    ref_wo_mem = {k: v for k, v in reference_no_memory_body["state"].items() if k != "memories"}
    _require(canonical(state_wo_mem) == canonical(ref_wo_mem), "PUBLIC_STATE_CHANGED_ACROSS_CONDITIONS")

    checks = [
        "top_level_schema_keys",
        "public_state_key_allowlist",
        "forbidden_private_key_scan",
        "zero_cxx_in_state_and_instructions",
        "zero_cheating_feature_keys",
        "zero_action_coord_rank_pct_leakage",
        "zero_private_id_and_order_code_leakage",
        "fair_comparison_state_and_criteria_equality",
        "max_request_bytes_bound",
    ]

    # 6. Optional F1-vs-F0 structural equivalence check (ONLY allowlisted public 2D features added)
    if base_f0_body is not None:
        _require(body["model"] == base_f0_body["model"], "F1_F0_MODEL_MISMATCH")
        f0_state_wo_mem = {k: v for k, v in base_f0_body["state"].items() if k != "memories"}
        _require(canonical(state_wo_mem) == canonical(f0_state_wo_mem), "F1_F0_PUBLIC_STATE_MISMATCH")
        f0_q = base_f0_body["questions"]["next_action"]
        _require(q["type"] == f0_q["type"] and q["instructions"] == f0_q["instructions"], "F1_F0_INSTRUCTIONS_MISMATCH")
        f0_criteria = f0_q["criteria"]
        _require(set(criteria) == set(f0_criteria), "F1_F0_CANDIDATE_SET_MISMATCH")
        max_remaining = max(0, len(state.get("available_objects", [])) - 1)
        for lbl, crow in criteria.items():
            f0_row = f0_criteria[lbl]
            for keep_k in ("pick_object", "pose", "oriented_size_mm", "load_changes"):
                _require(canonical(crow[keep_k]) == canonical(f0_row[keep_k]), "F1_F0_CANDIDATE_ACTION_CHANGED", f"{lbl}.{keep_k}")
            f1_feats = crow["features"]
            f0_feats = f0_row["features"]
            extra_keys = set(f1_feats) - set(f0_feats)
            _require(extra_keys == PUBLIC_2D_FLOOR_FEATURE_KEYS, "F1_UNEXPECTED_EXTRA_FEATURE_KEYS", f"{lbl}:{sorted(extra_keys)}")
            for orig_k, orig_v in f0_feats.items():
                _require(canonical(f1_feats[orig_k]) == canonical(orig_v), "F1_MUTATED_ORIGINAL_FEATURE", f"{lbl}.{orig_k}")
            fit_val = f1_feats["visible_buffer_floor_fit_count"]
            if crow["pose"]["z_base_mm"] == 0:
                _require(
                    type(fit_val) is int and 0 <= fit_val <= max_remaining,
                    "F1_INVALID_FLOOR_FIT_COUNT",
                    f"{lbl}:{fit_val}",
                )
            else:
                _require(fit_val is None, "F1_NONFLOOR_FIT_COUNT_MUST_BE_NULL", f"{lbl}:{fit_val}")
            wall_val = f1_feats["min_wall_clearance_mm"]
            _require(
                type(wall_val) in (int, float) and math.isfinite(wall_val) and wall_val >= 0.0,
                "F1_INVALID_WALL_CLEARANCE",
                f"{lbl}:{wall_val}",
            )
        checks.append("f1_vs_f0_strict_public_2d_feature_equivalence")

    body_bytes = body_serialized.encode("utf-8")
    _require(len(body_bytes) <= max_request_bytes, "REQUEST_BODY_TOO_LARGE")
    mem_bytes = canonical(state["memories"]).encode("utf-8") if state["memories"] else b""

    return {
        "passed": True,
        "request_body_sha256": hashlib.sha256(body_bytes).hexdigest(),
        "request_body_utf8_bytes": len(body_bytes),
        "memories_count": len(state["memories"]),
        "memories_utf8_bytes": len(mem_bytes),
        "checks": checks,
    }


def build_condition_request(
    state_bundle: dict[str, Any],
    condition_id: str,
    library: dict[str, Any],
    config: dict[str, Any],
    *,
    reference_no_memory_body: dict[str, Any] | None = None,
    base_f0_body: dict[str, Any] | None = None,
    enriched_criteria: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build and leakage-audit the exact public Choice request body for (state, condition)."""
    _require(condition_id in ALL_CONDITIONS_ORDER, "UNKNOWN_CONDITION", condition_id)
    pub = state_bundle["public"]
    query_online = pub["query_online"]
    model_state = pub["model_state"]
    use_f1 = condition_id in ("A1_F1_N", "A2_F1_E", "A3_F1_G")
    if use_f1:
        criteria = (
            enriched_criteria
            if enriched_criteria is not None
            else enrich_public_criteria_with_2d_floor_features(model_state, pub["criteria"])
        )
    else:
        criteria = pub["criteria"]

    retrieval_audit: dict[str, Any] | None = None
    is_cross_source_hit: bool | None = None
    if condition_id in ("N_no_memory", "A0_F0_N", "A1_F1_N"):
        injected_entries: list[dict[str, Any]] = []
    elif condition_id in ("E_compact_structured_v1", "A2_F1_E"):
        ret_cfg = mem.make_retrieval_config(config["compact_retrieval_preset"])
        injected_entries, retrieval_audit = mem.retrieve_experience(query_online, library, ret_cfg)
    elif condition_id == "E_compact_with_public_pool_cue_v1":
        ret_cfg = mem.make_retrieval_config(config["cue_retrieval_preset"])
        injected_entries, retrieval_audit = mem.retrieve_experience(query_online, library, ret_cfg)
    elif condition_id in ("G_generic_space_reminder", "A3_F1_G"):
        injected_entries = [copy.deepcopy(config["generic_space_reminder"])]
    else:
        raise TierEProbeError("UNKNOWN_CONDITION", condition_id)

    if retrieval_audit is not None and retrieval_audit["selected_card_ids"]:
        card_by_id = {c["card_id"]: c for c in library["cards"]}
        top_card = card_by_id[retrieval_audit["selected_card_ids"][0]]
        card_order = top_card["private_provenance"].get("original_order")
        state_order = state_bundle["offline_only"]["original_order"]
        is_cross_source_hit = bool(card_order and state_order and card_order != state_order)

    body = mem.inject_into_public_request_state(
        model_state,
        criteria,
        route=pub["route"],
        model=config["model"],
        injected_entries=injected_entries,
        max_request_bytes=config["max_request_bytes"],
    )
    _require(body is not None, "UNEXPECTED_NONE_REQUEST_BODY", f"{state_bundle['state_id']}:{condition_id}")

    ref_body = body if reference_no_memory_body is None else reference_no_memory_body
    audit = audit_request_body_zero_leakage(
        body,
        expected_criteria_labels=list(criteria.keys()),
        reference_no_memory_body=ref_body,
        base_f0_body=base_f0_body if use_f1 else None,
        max_request_bytes=config["max_request_bytes"],
    )
    return {
        "state_id": state_bundle["state_id"],
        "condition_id": condition_id,
        "feature_view": "F1_public_2d_floor_v1" if use_f1 else "F0_original_public",
        "injected_entries": injected_entries,
        "retrieval_audit": retrieval_audit,
        "is_cross_source_hit": is_cross_source_hit,
        "request_body": body,
        "leakage_audit": audit,
    }


def parse_choice_transport_outcome(
    transport_outcome: dict[str, Any],
    *,
    criteria_labels: list[str] | set[str],
    display_mapping: dict[str, dict[str, Any]],
    model: str = DEFAULT_MODEL,
    response_max_bytes: int = DEFAULT_RESPONSE_MAX_BYTES,
    probability_tolerance: float = DEFAULT_PROBABILITY_TOLERANCE,
    probability_sum_validation: str = DEFAULT_PROBABILITY_SUM_VALIDATION,
) -> dict[str, Any]:
    """Validate and parse a Jev transport outcome reusing transport/selector validation helpers."""
    raw = validate_transport(transport_outcome)
    t_status = transport_outcome["status"]
    base = {
        "transport_status": t_status,
        "http_status": transport_outcome.get("http_status"),
        "latency_s": transport_outcome.get("latency_s"),
        "network_attempted": transport_outcome.get("network_attempted"),
        "raw_response_sha256": transport_outcome.get("raw_sha256"),
        "error_stage": transport_outcome.get("error_stage"),
        "served_model": None,
        "usage": None,
        "selected_display_id": None,
        "selected_candidate_id": None,
        "selected_pick_item_id": None,
        "selected_candidate_digest": None,
        "confidence": None,
        "selected_probability": None,
        "raw_response_json": None,
    }
    if t_status != "OK":
        status = transport_outcome.get("http_status")
        if raw and t_status == "PROVIDER_FAILURE" and type(status) is int and 400 <= status < 600:
            diagnostic = read_sanitized_http_error_body(raw)
            if diagnostic is not None:
                base["http_error_body"] = diagnostic
        return {
            **base,
            "parse_status": "unknown_in_flight" if t_status == "UNKNOWN_IN_FLIGHT" else "provider_failure",
            "error": transport_outcome.get("error") or t_status,
        }

    prob_cfg = {
        "probability_tolerance": probability_tolerance,
        "probability_sum_validation": probability_sum_validation,
    }
    try:
        if len(raw) > response_max_bytes:
            raise JevSelectError("response_too_large")
        payload = strict_json(raw)
        if not isinstance(payload, dict) or payload.get("model") != model:
            raise JevSelectError("wrong_served_model")
        if not isinstance(payload.get("answers"), dict) or set(payload["answers"]) != {"next_action"}:
            raise JevSelectError("wrong_question_keys")
        answer = payload["answers"]["next_action"]
        if (
            not isinstance(answer, dict)
            or set(answer) != {"type", "choice", "probabilities", "confidence"}
            or answer["type"] != "choice"
        ):
            raise JevSelectError("wrong_choice_type")
        label_set = set(criteria_labels)
        choice, probabilities, confidence = answer["choice"], answer["probabilities"], answer["confidence"]
        if not isinstance(choice, str) or choice not in label_set:
            raise JevSelectError("unknown_choice")
        if not isinstance(probabilities, dict) or set(probabilities) != label_set:
            raise JevSelectError("wrong_probability_keys")
        values = [*probabilities.values(), confidence]
        if any(type(v) not in (int, float) or not math.isfinite(v) or not 0.0 <= v <= 1.0 for v in values):
            raise JevSelectError("invalid_probability_value")
        if not probability_sum_valid(probabilities, prob_cfg):
            raise JevSelectError("invalid_probability_sum")
        if max(probabilities.values()) - probabilities[choice] > probability_tolerance:
            raise JevSelectError("choice_not_maximum")
        usage = payload.get("usage")
        if usage is not None and (
            not isinstance(usage, dict)
            or set(usage) != {"input_tokens", "output_tokens"}
            or any(type(v) is not int or v < 0 for v in usage.values())
        ):
            raise JevSelectError("invalid_usage")
        mapped = display_mapping[choice]
        assert_desensitized_artifact(payload, path="raw_response_json")
        return {
            **base,
            "parse_status": "selected",
            "error": None,
            "served_model": payload["model"],
            "usage": copy.deepcopy(usage),
            "selected_display_id": choice,
            "selected_candidate_id": mapped["candidate_id"],
            "selected_pick_item_id": mapped["pick_item_id"],
            "selected_candidate_digest": mapped["candidate_digest"],
            "confidence": float(confidence),
            "selected_probability": float(probabilities[choice]),
            "raw_response_json": payload,
        }
    except (ValueError, TypeError, KeyError, UnicodeError, JevSelectError) as exc:
        err_code = exc.code if isinstance(exc, JevSelectError) else "INVALID_JSON_OR_STRUCTURE"
        return {
            **base,
            "parse_status": "invalid_response",
            "error": err_code,
            "error_stage": "response_validation",
        }


def build_live_jev_transport(
    config: dict[str, Any],
    *,
    api_key_file: Path | str | None = None,
) -> JevTransport:
    """Build a credential-redacting JevTransport; ONLY callable when live network is authorized."""
    cfg = validate_e2_probe_config(config)
    _require(not cfg["dry_run"] and cfg["allow_network"], "LIVE_TRANSPORT_NOT_AUTHORIZED")
    from .packaging_remote import load_remote_config

    remote_cfg = load_remote_config(
        data_identity="0" * 64,
        task_digest="0" * 64,
        method="jev_no_memory",
        enabled=False,
    )
    remote_cfg["model"] = cfg["model"]
    remote_cfg["endpoint"] = cfg["endpoint"]
    remote_cfg["api_key_env"] = cfg["api_key_env"]
    remote_cfg["timeout_s"] = cfg["timeout_s"]
    remote_cfg["max_retries"] = 0
    remote_cfg["max_request_bytes"] = cfg["max_request_bytes"]
    remote_cfg["response_max_bytes"] = cfg["response_max_bytes"]
    return JevTransport(
        remote_cfg,
        api_key_file=api_key_file,
        redact_response_credentials=True,
    )


def evaluate_post_selection_stability_v2(
    before_state: dict[str, Any],
    candidate: dict[str, Any],
) -> dict[str, Any]:
    """Post-selection ONLY static stability assessment via balance_adapter.assess_candidate (v2).

    NEVER call before selection, NEVER use for candidate pre-filtering or re-ranking.
    Preserves STABLE / UNSTABLE / UNASSESSABLE / ERROR distinctly without fallback to legacy
    root stability.assess_candidate or silent algorithm switching.
    """
    from .stability import balance_adapter, balance_contracts
    from .stability.geometry import box_from_runtime, state_from_runtime
    from .stability.monitor import selected_box

    bal_cfg = balance_contracts.load_config()
    state_copy = copy.deepcopy(before_state)
    cand_copy = copy.deepcopy(candidate)
    placed_state = state_from_runtime(state_copy)
    candidate_box = box_from_runtime(selected_box(state_copy, cand_copy))
    res = balance_adapter.assess_candidate(placed_state, candidate_box, bal_cfg)
    return {
        "algorithm": "pct_contact_network_v2",
        "version": res.version,
        "status": res.status,
        "reason_code": res.reason_code,
        "baseline_status": res.baseline_status,
        "duration_s": round(float(res.duration_s), 6),
    }


def _slot_id(state_bundle: dict[str, Any], condition_id: str, repeat_idx: int) -> str:
    return f"{state_bundle['baseline']}__{state_bundle['decision']}__{condition_id}__r{repeat_idx:02d}"


def build_planned_slots(
    state_bundles_by_id: dict[str, dict[str, Any]],
    condition_requests: dict[tuple[str, str], dict[str, Any]],
    config: dict[str, Any],
) -> list[dict[str, Any]]:
    """Build deterministic ordered list of planned single-step slots."""
    slots: list[dict[str, Any]] = []
    for spec in config["hit_states"]:
        sid = spec["state_id"]
        sb = state_bundles_by_id[sid]
        for cond in config["conditions"]:
            req = condition_requests[(sid, cond)]
            for r_idx in range(1, config["repeats_per_hit_condition"] + 1):
                slots.append({
                    "slot_id": _slot_id(sb, cond, r_idx),
                    "state_id": sid,
                    "state_role": sb["role"],
                    "condition_id": cond,
                    "repeat_index": r_idx,
                    "request_body_sha256": req["leakage_audit"]["request_body_sha256"],
                    "request_body_utf8_bytes": req["leakage_audit"]["request_body_utf8_bytes"],
                })

    if config["include_control_live"]:
        ctrl_sid = config["control_state"]["state_id"]
        sb = state_bundles_by_id[ctrl_sid]
        for cond in config["control_live_conditions"]:
            req = condition_requests[(ctrl_sid, cond)]
            for r_idx in range(1, config["control_repeats"] + 1):
                slots.append({
                    "slot_id": _slot_id(sb, cond, r_idx),
                    "state_id": ctrl_sid,
                    "state_role": sb["role"],
                    "condition_id": cond,
                    "repeat_index": r_idx,
                    "request_body_sha256": req["leakage_audit"]["request_body_sha256"],
                    "request_body_utf8_bytes": req["leakage_audit"]["request_body_utf8_bytes"],
                })
    return slots


def analyze_e2_probe_results(
    slot_records: list[dict[str, Any]],
    state_bundles_by_id: dict[str, dict[str, Any]],
    *,
    run_post_selection_stability: bool = True,
) -> dict[str, Any]:
    """Offline full-denominator analyzer for E2 single-step probe slot records.

    Computes per-(state, condition) and aggregated rates over the complete planned denominator:
      - non-dominated floor selection rate (plus strict-dominator floor breakdown)
      - strictly dominated floor mistake rate
      - upper (non-floor) selection rate
      - post-selection balance_adapter.assess_candidate (v2) stability status distribution
      - invalid / technical failure counts and rates
    """
    enriched_slots: list[dict[str, Any]] = []
    stability_cache: dict[tuple[str, str], dict[str, Any]] = {}

    for rec in slot_records:
        row = copy.deepcopy(rec)
        sid = row["state_id"]
        sb = state_bundles_by_id[sid]
        off = sb["offline_only"]
        parse_status = row.get("parse_status")

        if parse_status == "selected":
            cid = row.get("selected_candidate_id")
            cat, fit_count = _classify_action_geometry(cid, off["candidates_by_id"], off["fs_alignment"])
            row["action_category"] = cat
            row["selected_fit_count"] = fit_count
            if run_post_selection_stability and cid in off["candidates_by_id"]:
                cache_key = (sid, cid)
                if cache_key not in stability_cache:
                    stability_cache[cache_key] = evaluate_post_selection_stability_v2(
                        off["before_state"],
                        off["candidates_by_id"][cid],
                    )
                row["post_selection_stability_v2"] = copy.deepcopy(stability_cache[cache_key])
            else:
                row["post_selection_stability_v2"] = {
                    "algorithm": "pct_contact_network_v2",
                    "status": "NOT_RUN",
                    "reason_code": None,
                }
        elif parse_status in ("provider_failure", "unknown_in_flight", "invalid_response", "transport_exception"):
            row["action_category"] = "INVALID_OR_FAILED"
            row["selected_fit_count"] = None
            row["post_selection_stability_v2"] = {
                "algorithm": "pct_contact_network_v2",
                "status": "NOT_RUN",
                "reason_code": None,
            }
        else:
            row["action_category"] = "NOT_RUN"
            row["selected_fit_count"] = None
            row["post_selection_stability_v2"] = {
                "algorithm": "pct_contact_network_v2",
                "status": "NOT_RUN",
                "reason_code": None,
            }
        enriched_slots.append(row)

    def _aggregate_group(rows: list[dict[str, Any]]) -> dict[str, Any]:
        planned = len(rows)
        attempted = [
            r for r in rows
            if r.get("parse_status") in (
                "selected", "provider_failure", "unknown_in_flight", "invalid_response", "transport_exception"
            )
        ]
        selected = [r for r in rows if r.get("parse_status") == "selected"]
        failed = [
            r for r in rows
            if r.get("parse_status") in (
                "provider_failure", "unknown_in_flight", "invalid_response", "transport_exception"
            )
        ]
        not_run = planned - len(attempted)

        strict_domr = sum(1 for r in selected if r["action_category"] == "STRICT_DOMINATOR_FLOOR")
        other_nd = sum(1 for r in selected if r["action_category"] == "OTHER_NONDOMINATED_FLOOR")
        nondom_floor = strict_domr + other_nd
        dom_floor = sum(1 for r in selected if r["action_category"] == "STRICTLY_DOMINATED_FLOOR")
        upper = sum(1 for r in selected if r["action_category"] == "UPPER_NONFLOOR")

        stab_counts = {"STABLE": 0, "UNSTABLE": 0, "UNASSESSABLE": 0, "ERROR": 0, "NOT_RUN": 0}
        stab_reasons: dict[str, int] = {}
        for r in rows:
            st = r["post_selection_stability_v2"]["status"]
            stab_counts[st] = stab_counts.get(st, 0) + 1
            rc = r["post_selection_stability_v2"].get("reason_code")
            if rc:
                stab_reasons[rc] = stab_reasons.get(rc, 0) + 1

        latencies = [float(r["latency_s"]) for r in attempted if r.get("latency_s") is not None]
        in_tokens = [
            int(r["usage"]["input_tokens"])
            for r in selected
            if isinstance(r.get("usage"), dict) and "input_tokens" in r["usage"]
        ]
        out_tokens = [
            int(r["usage"]["output_tokens"])
            for r in selected
            if isinstance(r.get("usage"), dict) and "output_tokens" in r["usage"]
        ]

        has_exec = len(attempted) > 0 and planned > 0

        def _rate(cnt: int) -> float | None:
            return round(cnt / planned, 4) if has_exec else None

        return {
            "planned_slots": planned,
            "executed_slots": len(attempted),
            "selected_slots": len(selected),
            "not_run_slots": not_run,
            "invalid_or_failed_count": len(failed),
            "nondominated_floor_count": nondom_floor,
            "strict_dominator_floor_count": strict_domr,
            "other_nondominated_floor_count": other_nd,
            "strictly_dominated_floor_count": dom_floor,
            "upper_nonfloor_count": upper,
            "nondominated_floor_rate": _rate(nondom_floor),
            "strict_dominator_floor_rate": _rate(strict_domr),
            "strictly_dominated_floor_rate": _rate(dom_floor),
            "upper_nonfloor_rate": _rate(upper),
            "invalid_or_failed_rate": _rate(len(failed)),
            "post_selection_stability_v2_counts": stab_counts,
            "post_selection_stability_v2_reasons": stab_reasons,
            "mean_latency_s": round(sum(latencies) / len(latencies), 4) if latencies else None,
            "total_input_tokens": sum(in_tokens) if in_tokens else (0 if has_exec else None),
            "total_output_tokens": sum(out_tokens) if out_tokens else (0 if has_exec else None),
            "selected_display_ids": [r["selected_display_id"] for r in selected],
            "selected_candidate_ids": [r["selected_candidate_id"] for r in selected],
        }

    # Per (state_id, condition_id) matrix
    per_state_condition: dict[str, dict[str, Any]] = {}
    state_order: list[str] = []
    for r in enriched_slots:
        if r["state_id"] not in state_order:
            state_order.append(r["state_id"])

    for sid in state_order:
        sb = state_bundles_by_id[sid]
        state_rows = [r for r in enriched_slots if r["state_id"] == sid]
        conds_present = [c for c in ALL_CONDITIONS_ORDER if any(r["condition_id"] == c for r in state_rows)]
        per_state_condition[sid] = {
            "state_role": sb["role"],
            "original_order": sb["offline_only"]["original_order"],
            "historical_no_memory_baseline": copy.deepcopy(sb["offline_only"]["historical_original"]),
            "conditions": {
                cond: _aggregate_group([r for r in state_rows if r["condition_id"] == cond])
                for cond in conds_present
            },
        }

    # Group rollups by condition
    def _by_condition(filter_fn) -> dict[str, Any]:
        subset = [r for r in enriched_slots if filter_fn(r)]
        return {
            cond: _aggregate_group([r for r in subset if r["condition_id"] == cond])
            for cond in ALL_CONDITIONS_ORDER
            if any(r["condition_id"] == cond for r in subset)
        }

    overall_executed = sum(
        1 for r in enriched_slots
        if r.get("parse_status") in (
            "selected", "provider_failure", "unknown_in_flight", "invalid_response", "transport_exception"
        )
    )
    overall_network_calls = sum(1 for r in enriched_slots if r.get("network_attempted") is True)

    return {
        "denominator_total_slots": len(enriched_slots),
        "executed_slots": overall_executed,
        "network_calls_recorded": overall_network_calls,
        "model_cost_usd": "UNKNOWN" if overall_network_calls > 0 else 0,
        "per_state_condition": per_state_condition,
        "rollup_mistake_states_by_condition": _by_condition(
            lambda r: r["state_role"] == "historical_dominated_mistake"
        ),
        "rollup_retention_state_by_condition": _by_condition(
            lambda r: r["state_role"] == "historical_pareto_retention"
        ),
        "rollup_all_hit_states_by_condition": _by_condition(
            lambda r: r["state_role"] in ("historical_dominated_mistake", "historical_pareto_retention")
        ),
        "rollup_control_state_by_condition": _by_condition(
            lambda r: r["state_role"] == "gated_rejection_control"
        ),
        "enriched_slots": enriched_slots,
    }


def _render_exp_card_markdown(
    output_dir: Path,
    config: dict[str, Any],
    env_meta: dict[str, Any],
    audit_summary: dict[str, Any],
) -> str:
    hit_count = len(config["hit_states"])
    cond_count = len(config["conditions"])
    reps = config["repeats_per_hit_condition"]
    base_calls = hit_count * cond_count * reps
    ctrl_calls = len(config["control_live_conditions"]) * config["control_repeats"] if config["include_control_live"] else 0
    planned_live = base_calls + ctrl_calls
    mode_label = "0 调用 Dry-Run 准备" if config["dry_run"] else "受控单步真实探针"
    call_desc = (
        "0（dry-run 离线守护模式，零网络/零凭证）"
        if config["dry_run"]
        else f"<= {config['max_sends']}（已授权）"
    )
    ctrl_eq = audit_summary["control_state_byte_equality"]

    if config.get("probe_mode", "e2") == "e2b":
        calls_3arm = hit_count * len(E2B_3ARM_CONDITIONS) * reps
        calls_4arm = hit_count * len(E2B_CONDITIONS_ORDER) * reps
        return "\n".join([
            f"# Tier-E 关卡 E2b 实验卡：候选公开 2D 几何特征可见性与经验协同单步消融（{mode_label}）",
            "",
            f"- **实验编号**：`{output_dir.name}`（档位：`Tier-E` 探索档，来源暴露声明：**`EXPOSED_EXPLORATION`**）",
            f"- **代码基线**：`{env_meta['git_short_commit']}`（`{env_meta['git_commit']}`）；模型：`{config['model']}`；固定 `display_order_seed={config['display_order_seed']}`",
            f"- **本轮实际 API 调用**：`{call_desc}`；硬上限 `<= {TIER_E_HARD_BUDGET_CEILING}`，`max_retries=0`",
            "",
            "## 1. 唯一检验假设（承接 E2 实测根因）",
            "- E2 实测（`EXP_TIER_E_20261208_E2_LIVE`，48 槽）表明：`jev-1.14.0` 强锚定 `geometry_score`，在 5 箱复杂态（`baseline_3/D0005`、`baseline_6/D0005`）上纯文本 `state.memories` 翻转率为 `0/6`，仅在 2 箱跨源态 `baseline_4/D0002` 出现 `1/3` 弱信号。",
            "- **本轮假设**：当仅基于当前公开 `container + placed_objects + buffer` 与单候选自身姿态，向 `criteria[Cxx].features` 增补客观公开二维留空/贴边事实（`visible_buffer_floor_fit_count` 与 `min_wall_clearance_mm`，非地板候选 `fit_count=null`，零排名/支配标签）后，可分离验证“仅特征可见（`A1_F1_N` vs `A0_F0_N`）”与“特征 + 两级门控经验协同（`A2_F1_E` vs `A1_F1_N` & `A3_F1_G`）”能否稳定提高占优地板位选中率并消除 5 箱态的严格支配误选。",
            "",
            "## 2. 输入状态与暴露声明（`EXPOSED_EXPLORATION`）",
            "- 固定复用 E2 的 4 个命中态（`baseline_4/D0002` 跨源命中 `EXP_FS_FLOOR_FIT_C1_V1`、`baseline_3/D0005`、`baseline_6/D0005`、保持态 `baseline_1/D0002`）+ 1 个门控拒识控制态 `baseline_2/D0003`。",
            f"- 控制态 `baseline_2/D0003` 离线字节一致核验：同特征视图下 `A2_F1_E` 门控拒识注入 `[]`，与 `A1_F1_N` 请求体逐字节相等（`A2_F1_E==A1_F1_N: {ctrl_eq['A2_F1_E_byte_equal_to_A1_F1_N']}`，SHA-256 `{ctrl_eq['A1_F1_N_sha256'][:16]}...`）。",
            "- 选后稳定性仍使用 `balance_adapter.assess_candidate`（v2），`baseline_3/D0005` 诚实保留 `UNASSESSABLE: BASELINE_POSE_HEIGHT_MISMATCH` 不混入 `UNSTABLE`；全部状态均为已暴露探索样本，不外推未见泛化。",
            "",
            "## 3. 公平消融矩阵与红线 R1 零作弊约束",
            "1. `A0_F0_N`：原公开特征 + 无经验（同批基线，与 C1 原始请求逐字节一致）。",
            "2. `A1_F1_N`：增补公开 2D 几何特征（`F1`）+ 无经验（测纯特征可见性效应）。",
            "3. `A2_F1_E`：增补公开 2D 几何特征（`F1`）+ 两级门控 `E_compact_structured_v1`（测特征 + 经验协同效应）。",
            "4. `A3_F1_G`（可选第 4 组）：增补公开 2D 几何特征（`F1`）+ 纯中性 `G_generic_space_reminder`（排除安慰剂效应）。",
            "- **R1 零作弊**：`F1` 仅逐候选独立计算 `visible_buffer_floor_fit_count`（`z_base_mm==0` 为非负整数，`z_base_mm>0` 严格为 `null`）与 `min_wall_clearance_mm`；严禁跨候选排名、支配/非支配标签、`Cxx` 偏好、未来箱、私有 ID 或 PCT 预评；不动 `packaging_runtime.py`/`episode.py`/`stability/`。",
            "",
            "## 4. 预算上限与停批条件",
            f"- **3 组精简预设**（`A0_F0_N / A1_F1_N / A2_F1_E`）：4 命中态 × 3 组 × {reps} 重复 = **`{calls_3arm}` 次**；",
            f"- **4 组完整消融预设**（含 `A3_F1_G` 安慰剂对照）：4 命中态 × 4 组 × {reps} 重复 = **`{calls_4arm}` 次**（均 `<= 60` 次硬上限）。当前配置计划槽位数：**`{planned_live}`**，`max_sends={config['max_sends']}`，`max_retries=0`。",
            "- 逐槽脱敏落盘 `raw/`，已落盘槽位跳过不重发，遇任意 HTTP/超时/解析异常立即停批并保留完整分母。",
            "",
            "## 5. Fast-Fail 判据",
            "- **仅特征生效（`A1_F1_N >> A0_F0_N` 且 `A2_F1_E ≈ A1_F1_N`）**：说明瓶颈完全在候选特征可见性，经验增益有限，下一步直接评估特征升级本身而非强推经验库。",
            "- **特征 + 经验协同生效（`A2_F1_E > A1_F1_N` 且 `A2_F1_E > A3_F1_G`，保持态不退化）**：证实“可感知特征 + 门控经验”闭环成立，可推进至 E3 轻闭环。",
            "- **均无明显提升（`A1_F1_N ≈ A2_F1_E ≈ A0_F0_N`）**：说明 `geometry_score` 强标量偏置压过独立维度，需检视 `geometry_score` 呈现方式或决策指令结构。",
            "",
        ])

    return "\n".join([
        f"# Tier-E 关卡 E2 实验卡：单步同状态提示遵循探针（{mode_label}）",
        "",
        f"- **实验编号**：`{output_dir.name}`（档位：`Tier-E` 探索档，来源暴露声明：**`EXPOSED_EXPLORATION`**）",
        f"- **代码基线**：`{env_meta['git_short_commit']}`（`{env_meta['git_commit']}`）；模型：`{config['model']}`；固定 `display_order_seed={config['display_order_seed']}`",
        f"- **本轮实际 API 调用**：`{call_desc}`；硬上限 `<= {TIER_E_HARD_BUDGET_CEILING}`，`max_retries=0`",
        "",
        "## 1. 唯一检验假设",
        "- 在固定同一公开状态、同一共享物理候选池与同一展示顺序种子下，向 `jev-1.14.0` 注入经两级门控筛选的高信噪比 F-S 地板包容经验（`E_compact_structured_v1` 或 `E_compact_with_public_pool_cue_v1`），能否相较 `N_no_memory` 与纯中性通用提醒 `G_generic_space_reminder`，稳定提高严格占优/非支配地板位选中率并降低被严格支配地板位误选率，同时不破坏已选占优地板位的保持状态，且在无严格 F-S 取舍状态上严格拒识退回 `N_no_memory`。",
        "",
        "## 2. 输入状态与暴露声明（`EXPOSED_EXPLORATION`）",
        "- **3 个历史无经验 Jev 误选被严格支配地板位状态**：",
        "  - `baseline_4/D0002`（原单 `00100027`，跨源自然命中 `EXP_FS_FLOOR_FIT_C1_V1` [来自 `00100150`]）",
        "  - `baseline_3/D0005`（原单 `00100150`，同源探索命中 `EXP_FS_FLOOR_FIT_C1_V1`；注：该前缀含 C1 v3 悬挑，选后 v2 `balance_adapter` 将诚实标为 `UNASSESSABLE: BASELINE_POSE_HEIGHT_MISMATCH`，不混入预测失稳）",
        "  - `baseline_6/D0005`（原单 `00100150`，同源探索命中 `EXP_FS_FLOOR_FIT_C1_V1`）",
        "- **1 个历史无经验 Jev 已选占优地板位保持状态**：`baseline_1/D0002`（原单 `00100027`，命中 `EXP_FS_FLOOR_FIT_P01_V1`）",
        f"- **1 个门控拒识控制状态**：`baseline_2/D0003`（原单 `00100090`，0 对严格 F-S，`E_compact` 与 `E_cue` 均拒识注入 `[]`，与 `N_no_memory` 字节完全相等：`E_compact==N: {ctrl_eq['E_compact_byte_equal_to_N']}`, `E_cue==N: {ctrl_eq['E_cue_byte_equal_to_N']}`）。",
        "- **结论上限**：全部 5 个状态均来自已暴露训练来源，结论仅作 Tier-E 探索与提示机制诊断证据，不包装为未见来源泛化。",
        "",
        "## 3. 对照条件与公平边界（硬红线 R1–R4）",
        "1. `N_no_memory`：`state.memories = []`（与原始 C1 请求正文逐字节一致）。",
        "2. `E_compact_structured_v1`：`G2_gated_compact_full` 精简结构化经验卡（无 `Cxx`/坐标/ID/PCT）。",
        "3. `E_compact_with_public_pool_cue_v1`：`G3_gated_pool_cue_full` 精简卡 + 匿名公开池级关系摘要。",
        "4. `G_generic_space_reminder`：纯中性通用空间效率提醒（不含 `Cxx`/坐标/PCT/F-S 规则）。",
        "- 四组共享完全相同的 `model`、`questions`（含 `criteria`）与除去 `memories` 外的全部 `state`；选后 `balance_adapter.assess_candidate` 仅在离线分析已选动作时运行，严禁选前过滤或重排。",
        "",
        "## 4. 预算上限与停批条件",
        f"- **默认真实执行预设**：4 命中态 × 4 条件 × {reps} 重复 = **`{base_calls}` 次**（`baseline_2/D0003` 已在 dry-run 证明 `E_compact/E_cue` 与 `N` 字节一致，0 冗余调用）。",
        f"- **可选扩展预设**：额外纳入 `baseline_2/D0003` 的 `N_no_memory` vs `G_generic_space_reminder` × 2 重复（+4 次），合计 **`52` 次**（仍 `<= 60` 次 Tier-E 硬上限）。当前配置计划槽位数：**`{planned_live}`**，预算封顶 `max_sends={config['max_sends']}`。",
        "- **停批与容错**：强制 `max_retries=0`；逐槽脱敏落盘 `raw/`；已落盘槽位跳过不重发；遇任意 HTTP/超时/解析异常立即保存现场并停批，完整保留分母。",
        "",
        "## 5. 预期判据（Fast-Fail）",
        "- **有正向信号（进入 E3）**：`E_compact` 或 `E_cue` 在 3 个误选态上相较 `N` 与 `G_generic` 显著降低被严格支配地板位误选率并提升占优/非支配地板位选中率（重点观察跨源 `baseline_4/D0002`），同时在 `baseline_1/D0002` 保持不退化且无新增选后预测失稳。",
        "- **无信号/需转向**：若单步显式 F-S 经验（含 `E_cue`）仍无法改善误选率或与 `G_generic` 无区分，则立即转向改进候选特征/提示表示，不再盲目扩建经验库或进入整单重跑。",
        "",
    ])


def run_e2_probe(
    repo_root: Path,
    output_dir: Path,
    config: dict[str, Any] | None = None,
    *,
    transport: Any | None = None,
    api_key_file: Path | str | None = None,
    run_post_selection_stability: bool = True,
) -> dict[str, Any]:
    """Execute Tier-E E2 probe in 0-call dry-run mode or authorized/mock single-step mode."""
    cfg = validate_e2_probe_config(config if config is not None else make_e2_probe_config(dry_run=True))
    repo_root = Path(repo_root).resolve()
    output_dir = Path(output_dir).resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    raw_dir = output_dir / "raw"
    raw_dir.mkdir(parents=True, exist_ok=True)

    def _prepare_all() -> tuple[dict[str, Any], dict[str, dict[str, Any]], dict[tuple[str, str], dict[str, Any]], dict[str, Any]]:
        library = mem.build_default_tier_e_library(repo_root)
        all_specs = [*cfg["hit_states"], cfg["control_state"]]
        state_bundles: dict[str, dict[str, Any]] = {}
        for spec in all_specs:
            sb = load_e2_state_bundle(repo_root, spec, display_order_seed=cfg["display_order_seed"])
            state_bundles[spec["state_id"]] = sb

        probe_mode = cfg.get("probe_mode", "e2")
        condition_requests: dict[tuple[str, str], dict[str, Any]] = {}
        matrix_audit_rows: list[dict[str, Any]] = []
        sample_f1_features: dict[str, Any] = {}

        if probe_mode == "e2":
            for spec in all_specs:
                sid = spec["state_id"]
                sb = state_bundles[sid]
                # Always build N_no_memory first as the fair-comparison anchor
                n_req = build_condition_request(sb, "N_no_memory", library, cfg)
                condition_requests[(sid, "N_no_memory")] = n_req
                ref_body = n_req["request_body"]
                if sb["offline_only"]["saved_reference_request_sha256"] is not None:
                    _require(
                        digest(ref_body) == sb["offline_only"]["saved_reference_request_sha256"],
                        "N_NO_MEMORY_DIFFERS_FROM_SAVED_C1_REQUEST",
                        sid,
                    )

                for cond in CONDITIONS_ORDER:
                    if cond == "N_no_memory":
                        req = n_req
                    else:
                        req = build_condition_request(
                            sb, cond, library, cfg, reference_no_memory_body=ref_body
                        )
                        condition_requests[(sid, cond)] = req

                    ret = req["retrieval_audit"]
                    if cond in ("E_compact_structured_v1", "E_compact_with_public_pool_cue_v1"):
                        _require(ret is not None, "MISSING_RETRIEVAL_AUDIT", f"{sid}:{cond}")
                        if sb["expected_hit"]:
                            _require(ret["injection_nonempty"] is True, "EXPECTED_HIT_NOT_INJECTED", f"{sid}:{cond}")
                        else:
                            _require(ret["injection_nonempty"] is False, "CONTROL_STATE_UNEXPECTED_INJECTION", f"{sid}:{cond}")
                            _require(req["injected_entries"] == [], "CONTROL_STATE_NONEMPTY_ENTRIES", f"{sid}:{cond}")

                    matrix_audit_rows.append({
                        "state_id": sid,
                        "state_role": sb["role"],
                        "condition_id": cond,
                        "feature_view": req["feature_view"],
                        "leakage_audit_passed": req["leakage_audit"]["passed"],
                        "request_body_sha256": req["leakage_audit"]["request_body_sha256"],
                        "request_body_utf8_bytes": req["leakage_audit"]["request_body_utf8_bytes"],
                        "memories_count": req["leakage_audit"]["memories_count"],
                        "memories_utf8_bytes": req["leakage_audit"]["memories_utf8_bytes"],
                        "gate_outcome": ret["gate_outcome"] if ret is not None else "NOT_APPLICABLE",
                        "selected_card_ids": ret["selected_card_ids"] if ret is not None else [],
                        "is_cross_source_hit": req["is_cross_source_hit"],
                    })

            # Hard assertion: baseline_2/D0003 gated rejection makes E_compact & E_cue byte-equal to N_no_memory
            ctrl_sid = cfg["control_state"]["state_id"]
            n_bytes = canonical(condition_requests[(ctrl_sid, "N_no_memory")]["request_body"]).encode("utf-8")
            ec_bytes = canonical(condition_requests[(ctrl_sid, "E_compact_structured_v1")]["request_body"]).encode("utf-8")
            eq_bytes = canonical(condition_requests[(ctrl_sid, "E_compact_with_public_pool_cue_v1")]["request_body"]).encode("utf-8")
            g_bytes = canonical(condition_requests[(ctrl_sid, "G_generic_space_reminder")]["request_body"]).encode("utf-8")

            _require(ec_bytes == n_bytes, "CONTROL_STATE_E_COMPACT_NOT_BYTE_EQUAL_TO_N", ctrl_sid)
            _require(eq_bytes == n_bytes, "CONTROL_STATE_E_CUE_NOT_BYTE_EQUAL_TO_N", ctrl_sid)
            _require(g_bytes != n_bytes, "CONTROL_STATE_GENERIC_REMINDER_EMPTY", ctrl_sid)

            sample_sid = cfg["hit_states"][0]["state_id"]
            audit_summary = {
                "probe_mode": "e2",
                "all_request_bodies_zero_leakage_passed": all(r["leakage_audit_passed"] for r in matrix_audit_rows),
                "unique_state_condition_bodies_audited": len(matrix_audit_rows),
                "control_state_id": ctrl_sid,
                "control_state_byte_equality": {
                    "N_no_memory_sha256": hashlib.sha256(n_bytes).hexdigest(),
                    "E_compact_sha256": hashlib.sha256(ec_bytes).hexdigest(),
                    "E_cue_sha256": hashlib.sha256(eq_bytes).hexdigest(),
                    "G_generic_sha256": hashlib.sha256(g_bytes).hexdigest(),
                    "E_compact_injected_entries": condition_requests[(ctrl_sid, "E_compact_structured_v1")]["injected_entries"],
                    "E_cue_injected_entries": condition_requests[(ctrl_sid, "E_compact_with_public_pool_cue_v1")]["injected_entries"],
                    "E_compact_byte_equal_to_N": ec_bytes == n_bytes,
                    "E_cue_byte_equal_to_N": eq_bytes == n_bytes,
                    "G_generic_distinct_from_N": g_bytes != n_bytes,
                },
                "per_state_condition_audit": matrix_audit_rows,
                "sample_injected_entries": {
                    sample_sid: {
                        "E_compact_structured_v1": condition_requests[(sample_sid, "E_compact_structured_v1")]["injected_entries"],
                        "E_compact_with_public_pool_cue_v1": condition_requests[(sample_sid, "E_compact_with_public_pool_cue_v1")]["injected_entries"],
                        "G_generic_space_reminder": condition_requests[(sample_sid, "G_generic_space_reminder")]["injected_entries"],
                    }
                },
            }
        else:
            # E2b mode: A0_F0_N / A1_F1_N / A2_F1_E / A3_F1_G (always audit all 4 arms on all 5 states)
            for spec in all_specs:
                sid = spec["state_id"]
                sb = state_bundles[sid]
                enriched_cr = enrich_public_criteria_with_2d_floor_features(
                    sb["public"]["model_state"],
                    sb["public"]["criteria"],
                )
                a0_req = build_condition_request(sb, "A0_F0_N", library, cfg)
                condition_requests[(sid, "A0_F0_N")] = a0_req
                f0_body = a0_req["request_body"]
                if sb["offline_only"]["saved_reference_request_sha256"] is not None:
                    _require(
                        digest(f0_body) == sb["offline_only"]["saved_reference_request_sha256"],
                        "A0_F0_N_DIFFERS_FROM_SAVED_C1_REQUEST",
                        sid,
                    )

                a1_req = build_condition_request(
                    sb,
                    "A1_F1_N",
                    library,
                    cfg,
                    base_f0_body=f0_body,
                    enriched_criteria=enriched_cr,
                )
                condition_requests[(sid, "A1_F1_N")] = a1_req
                f1_body = a1_req["request_body"]

                for cond in E2B_CONDITIONS_ORDER:
                    if cond == "A0_F0_N":
                        req = a0_req
                    elif cond == "A1_F1_N":
                        req = a1_req
                    else:
                        req = build_condition_request(
                            sb,
                            cond,
                            library,
                            cfg,
                            reference_no_memory_body=f1_body,
                            base_f0_body=f0_body,
                            enriched_criteria=enriched_cr,
                        )
                        condition_requests[(sid, cond)] = req

                    ret = req["retrieval_audit"]
                    if cond == "A2_F1_E":
                        _require(ret is not None, "MISSING_RETRIEVAL_AUDIT", f"{sid}:{cond}")
                        if sb["expected_hit"]:
                            _require(ret["injection_nonempty"] is True, "EXPECTED_HIT_NOT_INJECTED", f"{sid}:{cond}")
                        else:
                            _require(ret["injection_nonempty"] is False, "CONTROL_STATE_UNEXPECTED_INJECTION", f"{sid}:{cond}")
                            _require(req["injected_entries"] == [], "CONTROL_STATE_NONEMPTY_ENTRIES", f"{sid}:{cond}")

                    matrix_audit_rows.append({
                        "state_id": sid,
                        "state_role": sb["role"],
                        "condition_id": cond,
                        "feature_view": req["feature_view"],
                        "leakage_audit_passed": req["leakage_audit"]["passed"],
                        "request_body_sha256": req["leakage_audit"]["request_body_sha256"],
                        "request_body_utf8_bytes": req["leakage_audit"]["request_body_utf8_bytes"],
                        "memories_count": req["leakage_audit"]["memories_count"],
                        "memories_utf8_bytes": req["leakage_audit"]["memories_utf8_bytes"],
                        "gate_outcome": ret["gate_outcome"] if ret is not None else "NOT_APPLICABLE",
                        "selected_card_ids": ret["selected_card_ids"] if ret is not None else [],
                        "is_cross_source_hit": req["is_cross_source_hit"],
                    })

                floor_ex = next((lbl for lbl, r in enriched_cr.items() if r["pose"]["z_base_mm"] == 0), None)
                upper_ex = next((lbl for lbl, r in enriched_cr.items() if r["pose"]["z_base_mm"] > 0), None)
                sample_f1_features[sid] = {
                    "floor_count": sum(1 for r in enriched_cr.values() if r["pose"]["z_base_mm"] == 0),
                    "nonfloor_count": sum(1 for r in enriched_cr.values() if r["pose"]["z_base_mm"] > 0),
                    "nonfloor_all_fit_null": all(
                        r["features"]["visible_buffer_floor_fit_count"] is None
                        for r in enriched_cr.values()
                        if r["pose"]["z_base_mm"] > 0
                    ),
                    "sample_floor_candidate": (
                        {
                            "label": floor_ex,
                            "z_base_mm": enriched_cr[floor_ex]["pose"]["z_base_mm"],
                            "visible_buffer_floor_fit_count": enriched_cr[floor_ex]["features"]["visible_buffer_floor_fit_count"],
                            "min_wall_clearance_mm": enriched_cr[floor_ex]["features"]["min_wall_clearance_mm"],
                        }
                        if floor_ex
                        else None
                    ),
                    "sample_nonfloor_candidate": (
                        {
                            "label": upper_ex,
                            "z_base_mm": enriched_cr[upper_ex]["pose"]["z_base_mm"],
                            "visible_buffer_floor_fit_count": enriched_cr[upper_ex]["features"]["visible_buffer_floor_fit_count"],
                            "min_wall_clearance_mm": enriched_cr[upper_ex]["features"]["min_wall_clearance_mm"],
                        }
                        if upper_ex
                        else None
                    ),
                }

            # Hard assertion on baseline_2/D0003: under same F1 feature view, A2_F1_E == A1_F1_N byte-for-byte
            ctrl_sid = cfg["control_state"]["state_id"]
            a0_bytes = canonical(condition_requests[(ctrl_sid, "A0_F0_N")]["request_body"]).encode("utf-8")
            a1_bytes = canonical(condition_requests[(ctrl_sid, "A1_F1_N")]["request_body"]).encode("utf-8")
            a2_bytes = canonical(condition_requests[(ctrl_sid, "A2_F1_E")]["request_body"]).encode("utf-8")
            a3_bytes = canonical(condition_requests[(ctrl_sid, "A3_F1_G")]["request_body"]).encode("utf-8")

            _require(a2_bytes == a1_bytes, "CONTROL_STATE_A2_F1_E_NOT_BYTE_EQUAL_TO_A1_F1_N", ctrl_sid)
            _require(a3_bytes != a1_bytes, "CONTROL_STATE_A3_F1_G_EMPTY", ctrl_sid)
            _require(a1_bytes != a0_bytes, "CONTROL_STATE_F1_FEATURES_NOT_APPLIED", ctrl_sid)

            sample_sid = cfg["hit_states"][0]["state_id"]
            audit_summary = {
                "probe_mode": "e2b",
                "public_feature_profile": cfg.get("public_feature_profile", "public_2d_floor_v1"),
                "added_public_feature_keys": sorted(PUBLIC_2D_FLOOR_FEATURE_KEYS),
                "all_request_bodies_zero_leakage_passed": all(r["leakage_audit_passed"] for r in matrix_audit_rows),
                "unique_state_condition_bodies_audited": len(matrix_audit_rows),
                "control_state_id": ctrl_sid,
                "control_state_byte_equality": {
                    "A0_F0_N_sha256": hashlib.sha256(a0_bytes).hexdigest(),
                    "A1_F1_N_sha256": hashlib.sha256(a1_bytes).hexdigest(),
                    "A2_F1_E_sha256": hashlib.sha256(a2_bytes).hexdigest(),
                    "A3_F1_G_sha256": hashlib.sha256(a3_bytes).hexdigest(),
                    "A2_F1_E_injected_entries": condition_requests[(ctrl_sid, "A2_F1_E")]["injected_entries"],
                    "A2_F1_E_byte_equal_to_A1_F1_N": a2_bytes == a1_bytes,
                    "A3_F1_G_distinct_from_A1_F1_N": a3_bytes != a1_bytes,
                    "A1_F1_N_distinct_from_A0_F0_N": a1_bytes != a0_bytes,
                },
                "f1_feature_audit_by_state": sample_f1_features,
                "per_state_condition_audit": matrix_audit_rows,
                "sample_injected_entries": {
                    sample_sid: {
                        "A2_F1_E": condition_requests[(sample_sid, "A2_F1_E")]["injected_entries"],
                        "A3_F1_G": condition_requests[(sample_sid, "A3_F1_G")]["injected_entries"],
                    }
                },
            }

        return library, state_bundles, condition_requests, audit_summary

    guard_counters: dict[str, int] | None = None
    if cfg["dry_run"]:
        from .dataset_j4 import offline_dataset_guard

        with offline_dataset_guard() as counters:
            library, state_bundles, condition_requests, audit_summary = _prepare_all()
            planned_slots = build_planned_slots(state_bundles, condition_requests, cfg)
            slot_records = [
                {
                    **slot,
                    "execution_status": "DRY_RUN_ONLY",
                    "reused_existing": False,
                    "parse_status": "NOT_RUN",
                    "transport_status": "NOT_RUN",
                    "http_status": None,
                    "latency_s": None,
                    "network_attempted": False,
                    "served_model": None,
                    "usage": None,
                    "selected_display_id": None,
                    "selected_candidate_id": None,
                    "selected_pick_item_id": None,
                    "error": None,
                }
                for slot in planned_slots
            ]
            analysis = analyze_e2_probe_results(
                slot_records,
                state_bundles,
                run_post_selection_stability=False,
            )
            guard_counters = dict(counters)

        stopped_early = False
        stop_reason = "DRY_RUN_COMPLETE_ZERO_CALLS"
        new_sends_this_run = 0
        reused_slots_count = 0
        mode_tag = cfg.get("probe_mode", "e2").upper()
        _atomic_write_text(
            raw_dir / "README.txt",
            f"Tier-E {mode_tag} dry-run preparation (0 API calls authorized or executed; 0 credentials read).\n"
            "Full zero-leakage and byte-equality audits are stored in ../request_leakage_audit.json.\n",
        )
    else:
        library, state_bundles, condition_requests, audit_summary = _prepare_all()
        planned_slots = build_planned_slots(state_bundles, condition_requests, cfg)
        active_transport = transport
        if active_transport is None:
            _require(cfg["allow_network"] is True, "NETWORK_NOT_AUTHORIZED")
            active_transport = build_live_jev_transport(cfg, api_key_file=api_key_file)

        # Count already-persisted slots on disk across this output_dir before sending anything new
        existing_response_files = sorted(raw_dir.glob("*.response.json"))
        existing_slot_ids = {p.name[:-len(".response.json")] for p in existing_response_files}
        attempted_sends = len(existing_slot_ids)

        slot_records = []
        stopped_early = False
        stop_reason = "COMPLETED_ALL_PLANNED_SLOTS"
        new_sends_this_run = 0
        reused_slots_count = 0

        for idx, slot in enumerate(planned_slots):
            slot_id = slot["slot_id"]
            sid = slot["state_id"]
            cond = slot["condition_id"]
            sb = state_bundles[sid]
            req_pack = condition_requests[(sid, cond)]
            req_path = raw_dir / f"{slot_id}.request.json"
            resp_path = raw_dir / f"{slot_id}.response.json"

            # 1. Skip already-persisted slot without resending (max_retries=0)
            if resp_path.exists():
                saved_resp = json.loads(resp_path.read_text(encoding="utf-8"))
                _require(saved_resp.get("slot_id") == slot_id, "SAVED_SLOT_ID_MISMATCH", slot_id)
                _require(
                    saved_resp.get("request_body_sha256") == slot["request_body_sha256"],
                    "SAVED_SLOT_REQUEST_CHANGED",
                    slot_id,
                )
                reused_slots_count += 1
                slot_records.append({
                    **slot,
                    "execution_status": "REUSED_EXISTING_RAW",
                    "reused_existing": True,
                    "parse_status": saved_resp["parse_status"],
                    "transport_status": saved_resp["transport_status"],
                    "http_status": saved_resp.get("http_status"),
                    "latency_s": saved_resp.get("latency_s"),
                    "network_attempted": saved_resp.get("network_attempted"),
                    "served_model": saved_resp.get("served_model"),
                    "usage": saved_resp.get("usage"),
                    "selected_display_id": saved_resp.get("selected_display_id"),
                    "selected_candidate_id": saved_resp.get("selected_candidate_id"),
                    "selected_pick_item_id": saved_resp.get("selected_pick_item_id"),
                    "error": saved_resp.get("error"),
                })
                continue

            # 2. Enforce explicit budget ceiling before any new send
            if attempted_sends >= cfg["max_sends"]:
                stopped_early = True
                stop_reason = "BUDGET_CEILING_REACHED"
                for rem_slot in planned_slots[idx:]:
                    slot_records.append({
                        **rem_slot,
                        "execution_status": "NOT_RUN_BUDGET_REACHED",
                        "reused_existing": False,
                        "parse_status": "NOT_RUN",
                        "transport_status": "NOT_RUN",
                        "http_status": None,
                        "latency_s": None,
                        "network_attempted": False,
                        "served_model": None,
                        "usage": None,
                        "selected_display_id": None,
                        "selected_candidate_id": None,
                        "selected_pick_item_id": None,
                        "error": "BUDGET_CEILING_REACHED",
                    })
                break

            # 3. Persist desensitized request payload BEFORE sending
            raw_request_record = {
                "slot_id": slot_id,
                "state_id": sid,
                "state_role": slot["state_role"],
                "condition_id": cond,
                "repeat_index": slot["repeat_index"],
                "recorded_at_utc": datetime.now(timezone.utc).isoformat(),
                "request_body_sha256": slot["request_body_sha256"],
                "request_body_utf8_bytes": slot["request_body_utf8_bytes"],
                "leakage_audit": req_pack["leakage_audit"],
                "retrieval_audit": req_pack["retrieval_audit"],
                "request_body": req_pack["request_body"],
            }
            _atomic_write_json(req_path, raw_request_record)

            # 4. Single attempt only (max_retries == 0)
            attempted_sends += 1
            new_sends_this_run += 1
            transport_origin = getattr(active_transport, "origin", "unknown")
            try:
                t_outcome = active_transport.complete(req_pack["request_body"])
                parsed = parse_choice_transport_outcome(
                    t_outcome,
                    criteria_labels=list(sb["public"]["criteria"].keys()),
                    display_mapping=sb["public"]["display_mapping"],
                    model=cfg["model"],
                    response_max_bytes=cfg["response_max_bytes"],
                    probability_tolerance=cfg["probability_tolerance"],
                    probability_sum_validation=cfg["probability_sum_validation"],
                )
            except Exception as exc:
                parsed = {
                    "transport_status": "EXCEPTION",
                    "http_status": None,
                    "latency_s": None,
                    "network_attempted": None,
                    "raw_response_sha256": None,
                    "error_stage": "transport_exception",
                    "served_model": None,
                    "usage": None,
                    "selected_display_id": None,
                    "selected_candidate_id": None,
                    "selected_pick_item_id": None,
                    "selected_candidate_digest": None,
                    "confidence": None,
                    "selected_probability": None,
                    "raw_response_json": None,
                    "parse_status": "transport_exception",
                    "error": type(exc).__name__,
                }

            # 5. Persist desensitized response immediately
            raw_response_record = {
                "slot_id": slot_id,
                "state_id": sid,
                "state_role": slot["state_role"],
                "condition_id": cond,
                "repeat_index": slot["repeat_index"],
                "recorded_at_utc": datetime.now(timezone.utc).isoformat(),
                "request_body_sha256": slot["request_body_sha256"],
                "transport_origin": transport_origin,
                **parsed,
            }
            _atomic_write_json(resp_path, raw_response_record)

            slot_records.append({
                **slot,
                "execution_status": "SENT_SELECTED" if parsed["parse_status"] == "selected" else "SENT_FAILED",
                "reused_existing": False,
                "parse_status": parsed["parse_status"],
                "transport_status": parsed["transport_status"],
                "http_status": parsed.get("http_status"),
                "latency_s": parsed.get("latency_s"),
                "network_attempted": parsed.get("network_attempted"),
                "served_model": parsed.get("served_model"),
                "usage": parsed.get("usage"),
                "selected_display_id": parsed.get("selected_display_id"),
                "selected_candidate_id": parsed.get("selected_candidate_id"),
                "selected_pick_item_id": parsed.get("selected_pick_item_id"),
                "error": parsed.get("error"),
            })

            # 6. Immediate stop-on-error (HTTP / timeout / parse / exception)
            if parsed["parse_status"] != "selected":
                stopped_early = True
                stop_reason = f"STOPPED_ON_{parsed['parse_status'].upper()}:{parsed['error']}"
                for rem_slot in planned_slots[idx + 1:]:
                    slot_records.append({
                        **rem_slot,
                        "execution_status": "NOT_RUN_STOPPED_EARLY",
                        "reused_existing": False,
                        "parse_status": "NOT_RUN",
                        "transport_status": "NOT_RUN",
                        "http_status": None,
                        "latency_s": None,
                        "network_attempted": False,
                        "served_model": None,
                        "usage": None,
                        "selected_display_id": None,
                        "selected_candidate_id": None,
                        "selected_pick_item_id": None,
                        "error": stop_reason,
                    })
                break

        analysis = analyze_e2_probe_results(
            slot_records,
            state_bundles,
            run_post_selection_stability=run_post_selection_stability,
        )

    env_meta = mem._git_environment_metadata(repo_root)
    config_payload = {
        "experiment_id": output_dir.name,
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "environment": env_meta,
        "probe_config": cfg,
        "prompt_instructions_verbatim": mem.DEFAULT_PACKAGING_QUESTION,
        "library_digest": library["library_digest"],
        "planned_slot_count": len(planned_slots),
        "real_api_calls_executed_this_run": 0 if cfg["dry_run"] else new_sends_this_run,
        "reused_existing_slots_count": reused_slots_count,
        "offline_guard_counters": guard_counters,
    }

    results_payload = {
        "experiment_id": output_dir.name,
        "probe_mode": cfg.get("probe_mode", "e2"),
        "experiment_tier": cfg["experiment_tier"],
        "experiment_kind": cfg["experiment_kind"],
        "exposure_disclosure": cfg["exposure_disclosure"],
        "dry_run": cfg["dry_run"],
        "stopped_early": stopped_early,
        "stop_reason": stop_reason,
        "planned_slot_count": len(planned_slots),
        "new_sends_this_run": new_sends_this_run,
        "reused_existing_slots_count": reused_slots_count,
        "slots": analysis["enriched_slots"],
    }

    metrics_payload = {
        "experiment_id": output_dir.name,
        "probe_mode": cfg.get("probe_mode", "e2"),
        "experiment_tier": cfg["experiment_tier"],
        "exposure_disclosure": cfg["exposure_disclosure"],
        "dry_run": cfg["dry_run"],
        "stopped_early": stopped_early,
        "stop_reason": stop_reason,
        "git_short_commit": env_meta["git_short_commit"],
        "max_sends_budget": cfg["max_sends"],
        "max_retries": cfg["max_retries"],
        "planned_slot_count": len(planned_slots),
        "new_sends_this_run": new_sends_this_run,
        "reused_existing_slots_count": reused_slots_count,
        "offline_guard_counters": guard_counters,
        "request_leakage_audit_passed": audit_summary["all_request_bodies_zero_leakage_passed"],
        "control_state_byte_equality": audit_summary["control_state_byte_equality"],
        "denominator_total_slots": analysis["denominator_total_slots"],
        "executed_slots": analysis["executed_slots"],
        "network_calls_recorded": analysis["network_calls_recorded"],
        "model_cost_usd": analysis["model_cost_usd"],
        "per_state_condition": analysis["per_state_condition"],
        "rollup_mistake_states_by_condition": analysis["rollup_mistake_states_by_condition"],
        "rollup_retention_state_by_condition": analysis["rollup_retention_state_by_condition"],
        "rollup_all_hit_states_by_condition": analysis["rollup_all_hit_states_by_condition"],
        "rollup_control_state_by_condition": analysis["rollup_control_state_by_condition"],
    }

    exp_card_md = _render_exp_card_markdown(output_dir, cfg, env_meta, audit_summary)
    _atomic_write_text(output_dir / "exp_card.md", exp_card_md)
    _atomic_write_json(output_dir / "config.json", config_payload)
    _atomic_write_json(output_dir / "request_leakage_audit.json", audit_summary)
    _atomic_write_json(output_dir / "results.json", results_payload)
    _atomic_write_json(output_dir / "metrics.json", metrics_payload)
    return metrics_payload


def analyze_saved_probe_dir(
    repo_root: Path,
    output_dir: Path,
    *,
    run_post_selection_stability: bool = True,
) -> dict[str, Any]:
    """Read-only offline re-analysis of a saved E2 probe directory under offline_dataset_guard."""
    from .dataset_j4 import offline_dataset_guard

    repo_root = Path(repo_root).resolve()
    output_dir = Path(output_dir).resolve()
    with offline_dataset_guard() as guard_counters:
        config_doc = json.loads((output_dir / "config.json").read_text(encoding="utf-8"))
        cfg = validate_e2_probe_config(config_doc["probe_config"])
        results_doc = json.loads((output_dir / "results.json").read_text(encoding="utf-8"))
        all_specs = [*cfg["hit_states"], cfg["control_state"]]
        state_bundles = {
            spec["state_id"]: load_e2_state_bundle(
                repo_root, spec, display_order_seed=cfg["display_order_seed"]
            )
            for spec in all_specs
        }
        analysis = analyze_e2_probe_results(
            results_doc["slots"],
            state_bundles,
            run_post_selection_stability=run_post_selection_stability,
        )
    return {
        "experiment_id": output_dir.name,
        "offline_guard_counters": dict(guard_counters),
        **analysis,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Tier-E Stage E2 Single-Step Prompt Adherence Probe")
    sub = parser.add_subparsers(dest="command", required=True)

    def _add_common(p: argparse.ArgumentParser) -> None:
        p.add_argument(
            "--repo-root",
            type=Path,
            default=Path(__file__).resolve().parents[4],
            help="Repository root path",
        )
        p.add_argument(
            "--output",
            type=Path,
            required=True,
            help="Tier-E output directory",
        )
        p.add_argument(
            "--probe-mode",
            choices=("e2", "e2b"),
            default="e2",
            help="Probe mode: 'e2' (text memory adherence) or 'e2b' (public 2D feature + experience ablation)",
        )
        p.add_argument(
            "--arms",
            type=int,
            choices=(3, 4),
            default=4,
            help="For e2b mode: 3 arms (A0/A1/A2 = 36 calls) or 4 arms (+A3_F1_G = 48 calls)",
        )
        p.add_argument(
            "--include-control-live",
            action="store_true",
            help="Include baseline_2/D0003 control live slots (adds +4 slots)",
        )
        p.add_argument(
            "--max-sends",
            type=int,
            default=None,
            help="Explicit budget cap (Tier-E hard ceiling <= 60; default 48 or 52 with control)",
        )
        p.add_argument(
            "--repeats",
            type=int,
            default=3,
            help="Repeats per condition on the 4 hit states (default 3)",
        )
        p.add_argument(
            "--display-order-seed",
            type=int,
            default=DEFAULT_DISPLAY_ORDER_SEED,
            help="Fixed display_order_seed across all conditions",
        )

    dry_p = sub.add_parser("dry-run", help="0-call offline dry-run preparation and zero-leakage audit")
    _add_common(dry_p)

    run_p = sub.add_parser("run", help="Execute authorized live single-step E2 probe (requires explicit flag)")
    _add_common(run_p)
    run_p.add_argument(
        "--authorize-live-sends",
        action="store_true",
        required=True,
        help="Explicit authorization flag required to enable live API calls",
    )
    run_p.add_argument(
        "--api-key-file",
        type=Path,
        default=None,
        help="Optional API key file path passed to JevTransport",
    )

    ana_p = sub.add_parser("analyze", help="Offline 0-call re-analysis of a saved E2 probe output directory")
    ana_p.add_argument(
        "--repo-root",
        type=Path,
        default=Path(__file__).resolve().parents[4],
        help="Repository root path",
    )
    ana_p.add_argument(
        "--output",
        type=Path,
        required=True,
        help="Saved Tier-E E2 probe output directory",
    )
    ana_p.add_argument(
        "--skip-stability",
        action="store_true",
        help="Skip post-selection balance_adapter.assess_candidate evaluation",
    )

    args = parser.parse_args(argv)
    if args.command == "dry-run":
        if args.probe_mode == "e2b":
            cfg = make_e2b_probe_config(
                dry_run=True,
                allow_network=False,
                include_generic_control=(args.arms == 4),
                include_control_live=args.include_control_live,
                max_sends=args.max_sends,
                repeats_per_hit_condition=args.repeats,
                display_order_seed=args.display_order_seed,
            )
        else:
            cfg = make_e2_probe_config(
                dry_run=True,
                allow_network=False,
                include_control_live=args.include_control_live,
                max_sends=args.max_sends,
                repeats_per_hit_condition=args.repeats,
                display_order_seed=args.display_order_seed,
            )
        summary = run_e2_probe(args.repo_root, args.output, cfg)
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0
    if args.command == "run":
        if args.probe_mode == "e2b":
            cfg = make_e2b_probe_config(
                dry_run=False,
                allow_network=bool(args.authorize_live_sends),
                include_generic_control=(args.arms == 4),
                include_control_live=args.include_control_live,
                max_sends=args.max_sends,
                repeats_per_hit_condition=args.repeats,
                display_order_seed=args.display_order_seed,
            )
        else:
            cfg = make_e2_probe_config(
                dry_run=False,
                allow_network=bool(args.authorize_live_sends),
                include_control_live=args.include_control_live,
                max_sends=args.max_sends,
                repeats_per_hit_condition=args.repeats,
                display_order_seed=args.display_order_seed,
            )
        summary = run_e2_probe(args.repo_root, args.output, cfg, api_key_file=args.api_key_file)
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0
    if args.command == "analyze":
        summary = analyze_saved_probe_dir(
            args.repo_root,
            args.output,
            run_post_selection_stability=not args.skip_stability,
        )
        print(json.dumps({k: v for k, v in summary.items() if k != "enriched_slots"}, ensure_ascii=False, indent=2))
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())

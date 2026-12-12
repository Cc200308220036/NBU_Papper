"""Public-only 2D floor features, zero-leakage request auditing, and compact wire views."""
from __future__ import annotations

import copy
import hashlib
import json
import math
import re
from typing import Any, Mapping, Sequence

from .. import packaging_fs_geometry as fs_geom
from ..contracts import JevSelectError, canonical
from ..packaging_tier_e_request_view import ANCESTORS as COMPACT_ANCESTORS
from ..packaging_tier_e_request_view import SUMMARY as COMPACT_SUMMARY
from ..packaging_tier_e_request_view import request_view as render_wire_request

DEFAULT_MAX_REQUEST_BYTES = 262_144
PUBLIC_2D_FLOOR_FEATURE_KEYS = frozenset({"visible_buffer_floor_fit_count", "min_wall_clearance_mm"})
PUBLIC_ONLINE_STATE_KEYS = frozenset({
    "units", "coordinate_convention", "container", "assumptions", "placed_objects",
    "available_objects", "buffer", "objective", "memories", "packaging_top_load_limit_enabled",
})
PUBLIC_ONLINE_CRITERIA_KEYS = frozenset({"pick_object", "pose", "oriented_size_mm", "features", "load_changes"})
FORBIDDEN_PRIVATE_KEYS = frozenset({
    "task_id", "source_order_key", "source_group", "future_items", "unarrived_items", "items",
    "arrival_stream", "reference_policy", "reference_action", "alternative_action", "reference_after",
    "witness", "feasibility_status", "pct", "pct_status", "pct_result", "reaction_forces",
    "contact_network", "stability_label", "stability_result", "monitor_result", "probabilities",
    "selected_candidate_id", "selected_display_id", "outcome", "test_score", "api_key", "authorization",
})
FORBIDDEN_CHEATING_FEATURE_TOKENS = (
    "dominat", "pareto", "rank", "best", "prefer", "optimal", "winner", "score_delta", "fit_gain",
    "fit_diff", "strict_pair", "recommended", "target", "pct", "stability", "future", "witness",
)
ACTION_LEAKAGE_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bC\d{2,3}\b"), "HARDCODED_CXX_LABEL"),
    (re.compile(r"\bE2_[0-9a-fA-F]{6,}\b"), "INTERNAL_CANDIDATE_ID"),
    (re.compile(r"\bitem_\d+\b"), "PRIVATE_ITEM_ID"),
    (re.compile(r"\b(?:pick|choose|select)\s+(?:the\s+)?(?:first|second|third)\b|\brank\s*#?\s*[123]\b|选第[一二三123]", re.I), "RANK_SHORTCUT"),
    (re.compile(r"\bPCT\b|pct_contact_network|pct_exact_pose|reaction_force", re.I), "PCT_DIAGNOSTIC_LEAK"),
    (re.compile(r"\(\s*-?\d+(?:\.\d+)?\s*,\s*-?\d+(?:\.\d+)?\s*\)"), "RAW_COORDINATE_TARGET"),
)
WHOLE_BODY_LEAKAGE_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bE2_[0-9a-fA-F]{6,}\b|\bitem_\d+\b"), "PRIVATE_OR_INTERNAL_ID"),
    (re.compile(r"\b(?:00100027|00100090|00100150|00100153)\b|\bSG_0010\d+\b|\bNEW_0010\d+"), "PRIVATE_ORDER_OR_GROUP"),
    (re.compile(r"\bJM1_C1\b|\bbaseline_\d+\b|\bD\d{4}\b"), "PRIVATE_NAMESPACE_OR_ORDINAL"),
    (re.compile(r"\bPCT\b|pct_contact_network|pct_exact_pose|reaction_force", re.I), "PCT_DIAGNOSTIC_LEAK"),
    (re.compile(r"private_provenance|future_items|unarrived_items|reference_action|witness", re.I), "PRIVATE_METADATA_LEAK"),
    (re.compile(r"\bBearer\s+\S+|\bTYPESAFE_API_KEY\b", re.I), "CREDENTIAL_LEAK"),
)


def _require(condition: bool, code: str, detail: str = "") -> None:
    if not condition:
        raise JevSelectError(code, detail)


def scan_forbidden_keys(obj: Any, *, path: str = "root") -> None:
    """Recursively reject non-public, PCT, future-order, or credential keys."""
    if isinstance(obj, Mapping):
        for key, value in obj.items():
            k, low = str(key), str(key).lower()
            if k in FORBIDDEN_PRIVATE_KEYS or any(t in low for t in ("future_", "pct_", "witness", "api_key", "secret", "reference_action")):
                raise JevSelectError("NONPUBLIC_INPUT_LEAKAGE", f"{path}.{k}")
            scan_forbidden_keys(value, path=f"{path}.{k}")
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            scan_forbidden_keys(item, path=f"{path}[{idx}]")


def assert_no_action_leakage(payload: Any) -> None:
    """Ensure instructions or memories never leak Cxx labels, coords, ranks, or PCT."""
    text = payload if isinstance(payload, str) else canonical(payload)
    for pattern, reason in ACTION_LEAKAGE_PATTERNS:
        match = pattern.search(text)
        if match is not None:
            raise JevSelectError("ACTION_OR_PRIVATE_LEAKAGE", f"{reason}:{match.group(0)}")


def _evaluate_floor_fit_counts(model_state: dict[str, Any], criteria: dict[str, Any], floor_labels: list[str]) -> dict[str, int]:
    c = model_state["container"]
    fs_req = {
        "version": fs_geom.JM_FS_INPUT, "coordinate": fs_geom.COORDINATE, "precision": "SAVED_LEXEMES",
        "state": {
            "container": {k: c[k] for k in ("length_mm", "width_mm", "max_height_mm")},
            "buffer": [{"item_id": o["object_id"], "size_mm": [o["dimensions_mm"][k] for k in ("length", "width", "height")]} for o in model_state.get("available_objects", [])],
            "placed_objects": [{"item_id": o["object_id"], "size_mm": [o["dimensions_mm"][k] for k in ("length", "width", "height")], "pose": copy.deepcopy(o["pose"]), "oriented_size_mm": list(o["oriented_size_mm"])} for o in model_state.get("placed_objects", [])],
        },
        "pool": [{"candidate_id": lbl, "pick_item_id": criteria[lbl]["pick_object"], "pose": copy.deepcopy(criteria[lbl]["pose"]), "oriented_size_mm": list(criteria[lbl]["oriented_size_mm"])} for lbl in floor_labels],
        "descriptor_scope": {"mode": "FULL_POOL", "contrast": None},
        "provenance": {"state_sha256": "0" * 64, "pool_sha256": "0" * 64},
    }
    raw = json.dumps(fs_geom.normalize(fs_req), sort_keys=True, separators=(",", ":")).encode("utf-8")
    evaluated = fs_geom.evaluate(raw, expected_sha256=fs_geom.sha(raw))["semantic"]
    _require(evaluated["status"] == "VALUE", "FS_GEOMETRY_ENRICHMENT_FAILED", str(evaluated.get("reason", "")))
    return {row["candidate_id"]: len(row["fit_ids"] or []) for row in evaluated["actions"] if row["status"] == "VALUE"}


def enrich_public_criteria_2d_floor(model_state: dict[str, Any], criteria: dict[str, Any]) -> dict[str, Any]:
    """Attach strictly per-candidate public 2D floor facts without mutating caller inputs."""
    _require(isinstance(model_state, dict) and isinstance(criteria, dict), "INVALID_PUBLIC_INPUT_TYPE")
    _require(set(model_state) <= PUBLIC_ONLINE_STATE_KEYS, "NONPUBLIC_STATE_FIELD")
    _require(model_state.get("memories") == [], "RECURSIVE_MEMORY_IN_ENRICHMENT_FORBIDDEN")
    scan_forbidden_keys(model_state, path="model_state")
    for label, row in criteria.items():
        _require(isinstance(row, dict) and set(row) <= PUBLIC_ONLINE_CRITERIA_KEYS, "NONPUBLIC_CANDIDATE_FIELD", str(label))
    scan_forbidden_keys(criteria, path="criteria")
    length_mm, width_mm = float(model_state["container"]["length_mm"]), float(model_state["container"]["width_mm"])
    avail = model_state.get("available_objects", [])
    floor_labels = [lbl for lbl, row in criteria.items() if row["pose"]["z_base_mm"] == 0]
    fit_counts = _evaluate_floor_fit_counts(model_state, criteria, floor_labels) if (floor_labels and len(avail) >= 2) else {}
    enriched: dict[str, Any] = {}
    for label, row in criteria.items():
        row_copy = copy.deepcopy(row)
        pose, (ox, oy, _) = row_copy["pose"], row_copy["oriented_size_mm"]
        raw_clear = min(
            (float(pose["x_mm"]) - float(ox) / 2.0) + length_mm / 2.0,
            length_mm / 2.0 - (float(pose["x_mm"]) + float(ox) / 2.0),
            (float(pose["y_mm"]) - float(oy) / 2.0) + width_mm / 2.0,
            width_mm / 2.0 - (float(pose["y_mm"]) + float(oy) / 2.0),
        )
        _require(math.isfinite(raw_clear) and raw_clear >= -1e-6, "CANDIDATE_OUT_OF_CONTAINER_BOUNDS", label)
        min_wall = round(max(0.0, raw_clear), 3)
        fit_count = (0 if len(avail) <= 1 else int(fit_counts[label])) if pose["z_base_mm"] == 0 else None
        feats = dict(row_copy.get("features", {}))
        feats["visible_buffer_floor_fit_count"] = fit_count
        feats["min_wall_clearance_mm"] = 0.0 if min_wall == 0.0 else min_wall
        row_copy["features"] = feats
        enriched[label] = row_copy
    return enriched


def _audit_f1_vs_f0(body: dict[str, Any], base_f0_body: dict[str, Any]) -> None:
    _require(body["model"] == base_f0_body["model"], "F1_F0_MODEL_MISMATCH")
    _require(
        canonical({k: v for k, v in body["state"].items() if k != "memories"})
        == canonical({k: v for k, v in base_f0_body["state"].items() if k != "memories"}),
        "F1_F0_PUBLIC_STATE_MISMATCH",
    )
    q, f0_q = body["questions"]["next_action"], base_f0_body["questions"]["next_action"]
    _require(q["type"] == f0_q["type"] and q["instructions"] == f0_q["instructions"], "F1_F0_INSTRUCTIONS_MISMATCH")
    criteria, f0_criteria = q["criteria"], f0_q["criteria"]
    _require(set(criteria) == set(f0_criteria), "F1_F0_CANDIDATE_SET_MISMATCH")
    max_rem = max(0, len(body["state"].get("available_objects", [])) - 1)
    for lbl, crow in criteria.items():
        f0_row = f0_criteria[lbl]
        for keep_k in ("pick_object", "pose", "oriented_size_mm", "load_changes"):
            _require(canonical(crow[keep_k]) == canonical(f0_row[keep_k]), "F1_F0_CANDIDATE_ACTION_CHANGED", f"{lbl}.{keep_k}")
        extra = set(crow["features"]) - set(f0_row["features"])
        _require(extra == PUBLIC_2D_FLOOR_FEATURE_KEYS, "F1_UNEXPECTED_EXTRA_FEATURE_KEYS", f"{lbl}:{sorted(extra)}")
        for orig_k, orig_v in f0_row["features"].items():
            _require(canonical(crow["features"][orig_k]) == canonical(orig_v), "F1_MUTATED_ORIGINAL_FEATURE", f"{lbl}.{orig_k}")
        fit_val, wall_val = crow["features"]["visible_buffer_floor_fit_count"], crow["features"]["min_wall_clearance_mm"]
        if crow["pose"]["z_base_mm"] == 0:
            _require(type(fit_val) is int and 0 <= fit_val <= max_rem, "F1_INVALID_FLOOR_FIT_COUNT", f"{lbl}:{fit_val}")
        else:
            _require(fit_val is None, "F1_NONFLOOR_FIT_COUNT_MUST_BE_NULL", f"{lbl}:{fit_val}")
        _require(type(wall_val) in (int, float) and math.isfinite(wall_val) and wall_val >= 0.0, "F1_INVALID_WALL_CLEARANCE", f"{lbl}:{wall_val}")


def audit_request_body_zero_leakage(
    body: dict[str, Any], *, expected_criteria_labels: Sequence[str], reference_no_memory_body: dict[str, Any],
    base_f0_body: dict[str, Any] | None = None, max_request_bytes: int = DEFAULT_MAX_REQUEST_BYTES,
) -> dict[str, Any]:
    """Enforce zero-leakage, zero-cheating-feature, and fair-comparison invariants."""
    _require(isinstance(body, dict) and set(body) == {"model", "state", "questions"}, "INVALID_REQUEST_TOP_KEYS")
    state = body["state"]
    _require(isinstance(state, dict) and set(state) <= PUBLIC_ONLINE_STATE_KEYS, "NONPUBLIC_STATE_FIELD")
    _require(isinstance(state.get("memories"), list), "INVALID_MEMORIES_FIELD")
    scan_forbidden_keys(body, path="request_body")
    _require(isinstance(body["questions"], dict) and set(body["questions"]) == {"next_action"}, "INVALID_QUESTIONS_KEYS")
    q = body["questions"]["next_action"]
    _require(q.get("type") == "choice", "INVALID_QUESTION_TYPE")
    assert_no_action_leakage(q["instructions"])
    for idx, entry in enumerate(state["memories"]):
        scan_forbidden_keys(entry, path=f"memories[{idx}]")
        assert_no_action_leakage(entry)
    _require(re.search(r"\bC\d{2,3}\b", canonical(state)) is None, "CXX_LEAK_IN_REQUEST_STATE")
    _require(re.search(r"\bC\d{2,3}\b", q["instructions"]) is None, "CXX_LEAK_IN_INSTRUCTIONS")
    criteria = q["criteria"]
    for lbl, crow in criteria.items():
        _require(isinstance(crow, dict) and set(crow) <= PUBLIC_ONLINE_CRITERIA_KEYS, "NONPUBLIC_CANDIDATE_FIELD", lbl)
        feats = crow.get("features", {})
        _require(isinstance(feats, dict), "INVALID_CANDIDATE_FEATURES", lbl)
        for fk in feats:
            if any(tok in str(fk).lower() for tok in FORBIDDEN_CHEATING_FEATURE_TOKENS):
                raise JevSelectError("CHEATING_FEATURE_KEY_FORBIDDEN", f"{lbl}.features.{fk}")
    body_text = canonical(body)
    for pattern, reason in WHOLE_BODY_LEAKAGE_PATTERNS:
        match = pattern.search(body_text)
        if match is not None:
            raise JevSelectError("LEAKAGE_IN_REQUEST_BODY", f"{reason}:{match.group(0)}")
    _require(set(criteria) == set(expected_criteria_labels), "CRITERIA_LABELS_CHANGED")
    _require(body["model"] == reference_no_memory_body["model"], "MODEL_MISMATCH_ACROSS_CONDITIONS")
    _require(canonical(body["questions"]) == canonical(reference_no_memory_body["questions"]), "QUESTIONS_OR_CRITERIA_CHANGED")
    _require(
        canonical({k: v for k, v in state.items() if k != "memories"})
        == canonical({k: v for k, v in reference_no_memory_body["state"].items() if k != "memories"}),
        "PUBLIC_STATE_CHANGED_ACROSS_CONDITIONS",
    )
    checks = ["public_allowlist", "forbidden_keys", "zero_action_and_cxx_leak", "zero_cheating_features", "fair_comparison", "max_request_bytes"]
    if base_f0_body is not None:
        _audit_f1_vs_f0(body, base_f0_body)
        checks.append("f1_vs_f0_public_2d_equivalence")
    body_bytes = body_text.encode("utf-8")
    _require(len(body_bytes) <= max_request_bytes, "REQUEST_BODY_TOO_LARGE")
    mem_bytes = canonical(state["memories"]).encode("utf-8") if state["memories"] else b""
    return {
        "passed": True, "request_body_sha256": hashlib.sha256(body_bytes).hexdigest(),
        "request_body_utf8_bytes": len(body_bytes), "memories_count": len(state["memories"]),
        "memories_utf8_bytes": len(mem_bytes), "checks": checks,
    }


__all__ = [
    "COMPACT_ANCESTORS", "COMPACT_SUMMARY", "DEFAULT_MAX_REQUEST_BYTES", "PUBLIC_2D_FLOOR_FEATURE_KEYS",
    "PUBLIC_ONLINE_CRITERIA_KEYS", "PUBLIC_ONLINE_STATE_KEYS", "assert_no_action_leakage",
    "audit_request_body_zero_leakage", "enrich_public_criteria_2d_floor", "render_wire_request", "scan_forbidden_keys",
]

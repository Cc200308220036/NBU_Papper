"""Opt-in wire representations for Tier-E choice requests."""
from __future__ import annotations

from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR

from .contracts import JevSelectError

ANCESTORS = "compact_ancestors_v1"
SUMMARY = "compact_load_summary_v1"
MODES = (ANCESTORS, SUMMARY)
_MILLI_KG = Decimal("0.001")


def _kg(value, rounding):
    return float(Decimal(str(value)).quantize(_MILLI_KG, rounding=rounding))


def _rounded(value, key=""):
    if isinstance(value, dict):
        return {name: _rounded(item, name) for name, item in value.items()}
    if isinstance(value, list):
        return [_rounded(item, key) for item in value]
    if type(value) not in (int, float):
        return value
    if key == "remaining_top_load_kg":
        return _kg(value, ROUND_FLOOR)
    if key.endswith("_kg"):
        return round(value, 3)
    if any(fragment in key for fragment in ("fraction", "ratio", "score", "utilization")):
        return round(value, 5)
    return value


def _loads(changes, mode):
    if mode == ANCESTORS:
        return [{"object_id": item["object_id"],
                 "inc_kg": _kg(item["increment_top_load_kg"], ROUND_CEILING),
                 "rem_kg": _kg(item["remaining_top_load_kg"], ROUND_FLOOR)}
                for item in changes]
    tightest = min(changes, key=lambda item: (item["remaining_top_load_kg"], item["object_id"]), default=None)
    return {"affected_ancestors": len(changes),
            "min_remaining_top_load_kg": _kg(tightest["remaining_top_load_kg"], ROUND_FLOOR) if tightest else None,
            "tightest_ancestor_id": tightest["object_id"] if tightest else None,
            "max_increment_kg": _kg(max((item["increment_top_load_kg"] for item in changes), default=0),
                                     ROUND_CEILING)}


def request_view(body, mode=None):
    """Format the wire copy only. All geometry and selection gates retain the original context."""
    if mode is None:
        return body
    if mode not in MODES:
        raise JevSelectError("unknown_compact_request_mode")
    original = body["questions"]["next_action"]
    if original["type"] != "choice":
        raise JevSelectError("compact_request_requires_choice")
    rendered = _rounded(body)
    criteria = rendered["questions"]["next_action"]["criteria"]
    for label, row in original["criteria"].items():
        criteria[label]["load_changes"] = _loads(row["load_changes"], mode)
    return rendered

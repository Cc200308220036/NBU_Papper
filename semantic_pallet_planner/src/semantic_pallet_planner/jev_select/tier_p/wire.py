"""Single wire protocol for Tier-P, with an empirical joint context guard."""
from copy import deepcopy
from decimal import Decimal, ROUND_CEILING

from ..contracts import canonical, digest
from ..tier_e import COMPACT_ANCESTORS, audit_request_body_zero_leakage, enrich_public_criteria_2d_floor, render_wire_request
from ..tier_e.posterior import RELATIONS, aligned_floor_features
from .manifest import require
from .retrieval import render_entry

M0 = "M0_F0_N"
M3V1 = "M3_v1_GatedProse"
M3V2 = "M3_v2_GatedAligned"
M4 = "M4_StratumProj_SameObj"
LOCAL = ("local_first", "local_geometry")
REMOTE = (M0, M3V1, M3V2, M4)
CAP = 32000
OUTPUT_RESERVE = 4096
INPUT_FACTOR = Decimal("0.701310")  # E3o observed maximum times 1.10, rounded upward.


def labels(body):
    return body["questions"]["next_action"]["criteria"]


def audit_body(body, base, *, align=False):
    reference = deepcopy(body)
    reference["state"]["memories"] = []
    cleaned = deepcopy(body)
    if align:
        plain = deepcopy(labels(cleaned))
        for row in plain.values():
            for key in RELATIONS:
                row["features"].pop(key, None)
        require(aligned_floor_features(plain) == labels(body), "TIER_P_UNVERIFIED_ALIGNED_FEATURE")
        cleaned["questions"]["next_action"]["criteria"] = plain
        reference["questions"]["next_action"]["criteria"] = deepcopy(plain)
    require(tuple(labels(body)) == tuple(labels(base)), "TIER_P_LABEL_ORDER_CHANGED")
    return audit_request_body_zero_leakage(cleaned, expected_criteria_labels=list(labels(base)),
                                           reference_no_memory_body=reference, base_f0_body=base)


def wire_request(native, arm, gate, excluded_sources):
    """Return wire body plus audit and internal projection criteria."""
    require(arm in REMOTE and native["state"]["memories"] == [], "TIER_P_NATIVE_REQUEST_MISMATCH")
    card, reason = gate.choose(native["state"], labels(native), excluded_sources) if arm != M0 else (None, "NOT_APPLICABLE")
    body = deepcopy(native)
    aligned = None
    if card is not None:
        enriched = enrich_public_criteria_2d_floor(body["state"], labels(body))
        if arm in (M3V2, M4):
            aligned = aligned_floor_features(enriched)
        if arm in (M3V1, M3V2):
            body["state"]["memories"] = [render_entry(card, arm == M3V2)]
            body["questions"]["next_action"]["criteria"] = aligned if arm == M3V2 else enriched
    base_wire = render_wire_request(native, COMPACT_ANCESTORS)
    wire = render_wire_request(body, COMPACT_ANCESTORS)
    enriched_wire = card is not None and arm in (M3V1, M3V2)
    audit = audit_body(wire, base_wire, align=arm == M3V2) if enriched_wire else (
        audit_request_body_zero_leakage(wire, expected_criteria_labels=list(labels(native)), reference_no_memory_body=base_wire)
    )
    require(tuple(labels(wire)) == tuple(labels(native))
            and tuple(labels(wire)) == tuple(labels(base_wire)), "TIER_P_COMPACT_LABEL_ORDER_CHANGED")
    size = len(canonical(wire).encode("utf-8"))
    estimate = int((size * INPUT_FACTOR).to_integral_value(rounding=ROUND_CEILING))
    return wire, {"format": COMPACT_ANCESTORS, "gate": reason, "gate_hit": card is not None,
                  "card_id": card["card_id"] if card else None, "wire_digest": digest(wire), "bytes": size,
                  "candidate_label_order_digest": digest(list(labels(wire))), "input_token_estimate": estimate,
                  "joint_token_estimate": estimate + OUTPUT_RESERVE, "eligible": estimate + OUTPUT_RESERVE <= CAP,
                  "extra_bytes_vs_native_compact": size - len(canonical(base_wire).encode("utf-8")),
                  "audit_checks": audit["checks"]}, aligned

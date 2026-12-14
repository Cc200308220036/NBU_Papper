"""Pool-2 paired ablation, archive replay, and semantic wire load audit."""
from decimal import ROUND_CEILING

from semantic_pallet_planner.jev_select.contracts import canonical
from semantic_pallet_planner.jev_select.ebank import (
    EBankCalibratedSelector, FAMILIES, PublicAtoms, public_binding, retrieve, semantic_memories,
)
from semantic_pallet_planner.jev_select.ebank.calibrator import uniform, weak
from semantic_pallet_planner.jev_select.ebank.pool_train import require
from semantic_pallet_planner.jev_select.tier_e.features import (
    COMPACT_ANCESTORS, audit_request_body_zero_leakage, render_wire_request,
)
from semantic_pallet_planner.jev_select.tier_p.manifest import BANDS
from semantic_pallet_planner.jev_select.tier_p.wire import CAP, INPUT_FACTOR, OUTPUT_RESERVE

from e5a_archive import compare
from e5a_runtime import TEACHER, Continuations, decisions, outcome, play

RAW_CAP = 96_000


def provider(kind):
    def get(context, _):
        label, p = weak(context) if kind == "WeakPrior" else uniform(context.data["criteria"])
        return label, p, public_binding(context)
    return get


def arm(task, config, generator, kind, cards):
    policy = EBankCalibratedSelector(cards, generator, task["source_group_id"], provider(kind))
    run = play(task, config, policy)
    return outcome(run) | {"audits": policy.audits, "choice_steps": sum(
        e["route"] == "CHOICE_REQUIRED" for e in decisions(run))}


def wire_event(event, cards, generator, source_group):
    context = event["context"]
    if not context or not context["request_body"]:
        return {"decision_id": event["decision_id"], "route": event["route"]}
    state, criteria = context["model_state"], context["criteria"]
    hits = retrieve(cards, PublicAtoms(state, criteria, generator), source_group)
    original = context["request_body"]
    require(not original["state"]["memories"], "Reference wire contains memory")
    body = original | {"state": original["state"] | {"memories": semantic_memories(hits)}}
    compact, compact_ref = (render_wire_request(p, COMPACT_ANCESTORS) for p in (body, original))
    labels = list(original["questions"]["next_action"]["criteria"])
    raw_audit = audit_request_body_zero_leakage(body, expected_criteria_labels=labels,
                                               reference_no_memory_body=original, max_request_bytes=10**9)
    compact_audit = audit_request_body_zero_leakage(compact, expected_criteria_labels=labels,
                                                   reference_no_memory_body=compact_ref, max_request_bytes=10**9)
    size = len(canonical(compact).encode("utf-8"))
    n = int((size * INPUT_FACTOR).to_integral_value(rounding=ROUND_CEILING)) + OUTPUT_RESERVE
    return {"decision_id": event["decision_id"], "route": event["route"], "cards": [c["card_id"] for c, _ in hits],
            "families": [c["family_id"] for c, _ in hits], "injected": compact_audit["memories_count"],
            "raw_bytes": raw_audit["request_body_utf8_bytes"], "compact_bytes": size, "joint_tokens": n,
            "over_raw": raw_audit["request_body_utf8_bytes"] > RAW_CAP, "over_joint": n > CAP,
            "request_digest": compact_audit["request_body_sha256"], "checks": compact_audit["checks"]}


def evaluate(task, config, entry, cards, archive):
    cid = entry["component_id"]
    engine = Continuations(task, config)
    teacher, run, _ = engine.baseline(TEACHER)
    reference = next(r for r in archive["equivalence"] if r["cid"] == cid and r["arm"] == TEACHER)
    require(all(teacher[k] == reference[k] for k in ("placed_items", "stop")), "M5f dev reference differs")
    refs = [r for r in archive["equivalence"] if r["cid"] == cid]
    baseline = [wire_event(event, cards, engine.generator, task["source_group_id"]) for event in decisions(run)]
    matrix = {}
    for kind in ("WeakPrior", "Uniform"):
        for level in range(6):
            subset = [card for card in cards if card["family_id"] in FAMILIES[:level]]
            matrix[f"{kind}_{level}"] = arm(task, config, engine.generator, kind, subset)
    slots = compare(task, config, cid, archive, cards)
    band = next([lo, hi] for lo, hi in BANDS if lo <= entry["items"] <= hi)
    return {"planned_items": entry["items"], "band": band, "matrix": matrix, "m5f": teacher,
            "archived_references": refs, "wire": baseline, "m0": slots}

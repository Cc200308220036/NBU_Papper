"""Evaluate the frozen v3 calibration on the complete developmental matrix."""
from decimal import ROUND_CEILING
from time import perf_counter

from semantic_pallet_planner.jev_select.ebank import (
    EBankCalibratedSelector, FAMILIES, PublicAtoms, public_binding, retrieve, semantic_memories,
)
from semantic_pallet_planner.jev_select.ebank.calibration_v2 import TEMPERATURE
from semantic_pallet_planner.jev_select.ebank.calibration_v3 import VERSION
from semantic_pallet_planner.jev_select.ebank.calibrator import uniform, weak
from semantic_pallet_planner.jev_select.ebank.pool_train import require
from semantic_pallet_planner.jev_select.contracts import canonical
from semantic_pallet_planner.jev_select.tier_e.features import (
    COMPACT_ANCESTORS, audit_request_body_zero_leakage, render_wire_request,
)
from semantic_pallet_planner.jev_select.tier_p.manifest import BANDS
from semantic_pallet_planner.jev_select.tier_p.wire import CAP, INPUT_FACTOR, OUTPUT_RESERVE

from e5a_archive import HistoricalTop2, prefix, raw, verify
from e5a_runtime import TEACHER, Continuations, decisions, outcome, play, start_key


RAW_CAP = 96_000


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


def run_arm(task, config, generator, kind, cards, gamma):
    def prior(context, _):
        label, p = weak(context, temperature=TEMPERATURE) if kind == "WeakPrior" else uniform(context.data["criteria"])
        return label, p, public_binding(context)

    policy = EBankCalibratedSelector(cards, generator, task["source_group_id"], prior, version=VERSION, gamma=gamma)
    run = play(task, config, policy)
    choice_steps = sum(e["route"] == "CHOICE_REQUIRED" for e in decisions(run))
    require(len(policy.audits) == choice_steps, "Missing developmental choice audit")
    return outcome(run) | {"audits": policy.audits, "choice_steps": choice_steps}


def timing_m5(run, engine):
    # Measure the same M5 choices once per context, timed outside the
    # continuation cache. These reference states may differ from trial states.
    timings = []
    for event in decisions(run):
        if event["route"] != "CHOICE_REQUIRED":
            continue
        data = event["context"]
        start = perf_counter()
        label = engine.teacher.choose(data["model_state"], data["criteria"])
        elapsed = (perf_counter() - start) * 1e3
        require(label == event["selection"]["selected_display_id"], "M5f timing replay label differs")
        timings.append({"decision_id": event["decision_id"], "elapsed_ms": elapsed,
                        "public_binding": public_binding_from_data(data),
                        "probes": engine.teacher.audit["probes"]})
    return timings


def public_binding_from_data(data):
    from semantic_pallet_planner.jev_select.contracts import digest

    return digest([data["model_state"], data["display_mapping"], data["criteria"]])


def compare_slots(task, config, cid, archive, cards, gamma):
    rows = [r for r in archive["m0_slots"] if r["cid"] == cid]
    selected = [r for r in rows if r["status"] == "selected"]
    evidence = {r["slot"]: raw(r) for r in selected}
    engine = Continuations(task, config)
    policy = EBankCalibratedSelector(cards, engine.generator, task["source_group_id"], None,
                                     archived=True, version=VERSION, gamma=gamma)
    targets, result = {}, []
    for row in rows:
        if row["status"] != "selected":
            result.append(row)
            continue
        prior = {r["ordinal"]: r for r in selected if row["archive"] in {"E3M", "E3O"} and
                 r["archive"] == row["archive"] and r["repeat"] == row["repeat"] and r["ordinal"] < row["ordinal"]}
        key = (row["archive"], row["ordinal"], row["state"], tuple((n, evidence[r["slot"]][1])
                                                                  for n, r in sorted(prior.items())))
        if key not in targets:
            targets[key] = prefix(task, config, row, prior, evidence)
        event, checkpoint, context = targets[key]
        verify(row, evidence[row["slot"]], event)
        _, native, p, _ = evidence[row["slot"]]
        result.append(slot_branches(row, event, checkpoint, context, native, p, engine, policy))
    return result


def slot_branches(row, event, checkpoint, context, native, p, engine, policy):
    state, criteria = context.data["model_state"], context.data["criteria"]
    calibrated, audit = policy.choose(context, native, p)
    uniform_calibrated, uniform_audit = policy.choose(context, *uniform(criteria))
    historic = HistoricalTop2(engine.generator, p).choose(state, criteria)
    pure = engine.label(TEACHER, context)
    labels = {"native_argmax": native, "top2_m5f": historic, "pure_m5f": pure,
              "calibrated_m0": calibrated, "calibrated_uniform": uniform_calibrated}
    arms = {arm: engine.branch(event, checkpoint, label, TEACHER) | {"label": label}
            for arm, label in labels.items()}
    for arm, saved in row["arms"].items():
        require(all(arms[arm][k] == saved[k] for k in ("placed_items", "stop", "label")),
                f"E4e branch reference changed {row['slot']} {arm}")
    return row | {"arms": arms, "audit": audit, "uniform_audit": uniform_audit,
                  "probabilities": p, "public_binding": public_binding(context), "full_root": start_key(event)}


def evaluate(task, config, entry, cards, archive, gamma):
    cid = entry["component_id"]
    engine = Continuations(task, config)
    teacher, run, _ = engine.baseline(TEACHER)
    refs = [r for r in archive["equivalence"] if r["cid"] == cid]
    reference = next(r for r in refs if r["arm"] == TEACHER)
    require(all(teacher[k] == reference[k] for k in ("placed_items", "stop")), "M5f dev reference differs")
    baseline = [wire_event(event, cards, engine.generator, task["source_group_id"]) for event in decisions(run)]
    matrix = {}
    for kind in ("WeakPrior", "Uniform"):
        for level in range(6):
            subset = [card for card in cards if card["family_id"] in FAMILIES[:level]]
            matrix[f"{kind}_{level}"] = run_arm(task, config, engine.generator, kind, subset, gamma)
    slots = compare_slots(task, config, cid, archive, cards, gamma)
    band = next([lo, hi] for lo, hi in BANDS if lo <= entry["items"] <= hi)
    return {"planned_items": entry["items"], "band": band, "matrix": matrix, "m5f": teacher,
            "archived_references": refs, "wire": baseline, "m0": slots, "m5f_timings": timing_m5(run, engine)}

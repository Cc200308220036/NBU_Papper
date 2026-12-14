"""Evaluate the frozen v2 calibration on the complete developmental matrix."""
from time import perf_counter

from semantic_pallet_planner.jev_select.ebank import EBankCalibratedSelector, FAMILIES, public_binding
from semantic_pallet_planner.jev_select.ebank.calibration_v2 import TEMPERATURE, VERSION
from semantic_pallet_planner.jev_select.ebank.calibrator import uniform, weak
from semantic_pallet_planner.jev_select.ebank.pool_train import require
from semantic_pallet_planner.jev_select.tier_p.manifest import BANDS

from e5a_archive import HistoricalTop2, prefix, raw, verify
from e5a_eval import wire_event
from e5a_runtime import TEACHER, Continuations, decisions, outcome, play, start_key


def run_arm(task, config, generator, kind, cards):
    def prior(context, _):
        label, p = weak(context, temperature=TEMPERATURE) if kind == "WeakPrior" else uniform(context.data["criteria"])
        return label, p, public_binding(context)

    policy = EBankCalibratedSelector(cards, generator, task["source_group_id"], prior, version=VERSION)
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


def compare_slots(task, config, cid, archive, cards):
    rows = [r for r in archive["m0_slots"] if r["cid"] == cid]
    selected = [r for r in rows if r["status"] == "selected"]
    evidence = {r["slot"]: raw(r) for r in selected}
    engine = Continuations(task, config)
    policy = EBankCalibratedSelector(cards, engine.generator, task["source_group_id"], None,
                                     archived=True, version=VERSION)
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


def evaluate(task, config, entry, cards, archive):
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
            matrix[f"{kind}_{level}"] = run_arm(task, config, engine.generator, kind, subset)
    slots = compare_slots(task, config, cid, archive, cards)
    band = next([lo, hi] for lo, hi in BANDS if lo <= entry["items"] <= hi)
    return {"planned_items": entry["items"], "band": band, "matrix": matrix, "m5f": teacher,
            "archived_references": refs, "wire": baseline, "m0": slots, "m5f_timings": timing_m5(run, engine)}

"""Rebind sealed E4e receipts to locally reconstructed public decision contexts."""
from collections import defaultdict

from semantic_pallet_planner.jev_select.contracts import digest
from semantic_pallet_planner.jev_select.ebank import EBankCalibratedSelector, public_binding
from semantic_pallet_planner.jev_select.ebank.calibrator import uniform, validate_prior
from semantic_pallet_planner.jev_select.ebank.pool_train import read, require
from semantic_pallet_planner.jev_select.tier_e.features import COMPACT_ANCESTORS, render_wire_request
from semantic_pallet_planner.jev_select.tier_e.m5_policy import M5Policy, ROOTS_PER_BOX, TWO, strata

from e5a_runtime import ROOT, TEACHER, Choice, Continuations, ordinal, play, start_key

ARCHIVES = {
    "E3I": "20261210_E3I_POOL2_STEP_LIVE", "E3K": "20261211_E3K_M3V2_ABLATION_LIVE",
    "E3M": "20261211_E3M_M4_POOL2_CLOSED_LOOP_LIVE", "E3O": "20261211_E3O_M4_COMPACT_CLOSED_LOOP_LIVE",
}


class PrefixCaptured(Exception):
    pass


class HistoricalTop2(M5Policy):
    def __init__(self, generator, probabilities):
        super().__init__(TWO, generator)
        self.probabilities = probabilities

    def root_groups(self, labels, criteria, occluded):
        full = defaultdict(list)
        for label in labels:
            full[criteria[label]["pick_object"]].append(label)
        groups = strata(labels, criteria)
        for box, roots in full.items():
            top = set(sorted(roots, key=lambda label: (-self.probabilities[label], label))[:ROOTS_PER_BOX])
            ranked = [label for label in roots if label in top]
            if any(not occluded[label] for label in roots) and all(occluded[label] for label in ranked):
                continue
            groups[box] = ranked
        return groups


def raw(row):
    directory = ROOT / f"EXP_TIER_E_{ARCHIVES[row['archive']]}" / "raw"
    request = read(directory / f"{row['slot']}.request.json")
    response = read(directory / f"{row['slot']}.response.json")
    body, payload = request["request_body"], response["raw_response_json"]
    require(digest(body) == row["request_digest"] == request["request_body_sha256"] ==
            response["request_body_sha256"] and digest(payload) == row["archived_parsed_response_digest"] and
            response["raw_response_sha256"] == row["archived_http_response_sha256"] and
            payload["model"] == body["model"] == response["served_model"] == "jev-1.14.0" and
            response["http_status"] == 200 and response["network_attempted"] and
            response["parse_status"] == "selected" and response["transport_origin"] == "jev",
            f"Unverified E4e response {row['slot']}")
    answer = payload["answers"]["next_action"]
    label, probs = answer["choice"], answer["probabilities"]
    require(label == response["selected_display_id"] == row["arms"]["native_argmax"]["label"] and
            probs[label] == response["selected_probability"], "Archive native choice changed")
    validate_prior(body["questions"]["next_action"]["criteria"], label, probs, archived=True)
    return body, label, probs, response["selected_candidate_id"]


def verify(receipt, evidence, event):
    body, label, _, candidate = evidence
    context = event["context"]
    local = context["request_body"]
    if receipt["archive"] == "E3O":
        local = render_wire_request(local, COMPACT_ANCESTORS)
    require(event["route"] == "CHOICE_REQUIRED" and digest(event["before"]) == receipt["state"] and
            event["bundle"]["selectable_digest"] == receipt["pool"] and
            digest(context["display_mapping"]) == receipt["mapping"] and
            context["display_mapping"][label]["candidate_id"] == candidate and
            local["state"] == body["state"] and not body["state"]["memories"] and
            local["questions"]["next_action"]["criteria"] == body["questions"]["next_action"]["criteria"],
            f"E4e archived state/pool/display mismatch {receipt['slot']}")


def prefix(task, config, receipt, prior, evidence):
    from semantic_pallet_planner.jev_select.contracts import DecisionContext

    latest, target = None, None

    def hook(phase, event):
        nonlocal latest, target
        if phase == "after_checkpoint":
            latest = event
        if phase != "decision_ready":
            return
        index = ordinal(event["decision_id"])
        if index in prior:
            verify(prior[index], evidence[prior[index]["slot"]], event)
        if index == receipt["ordinal"]:
            verify(receipt, evidence[receipt["slot"]], event)
            target = event, latest
            raise PrefixCaptured

    def choose(context, did):
        row = prior.get(ordinal(did))
        return evidence[row["slot"]][1] if row else min(context.data["criteria"])

    try:
        play(task, config, Choice(choose), hook=hook)
    except PrefixCaptured:
        pass
    require(target and target[1]["state"] == target[0]["before"], "Binding was not reached")
    return target[0], target[1], DecisionContext.from_dict(target[0]["context"])


def compare(task, config, group, archive, cards):
    rows = [r for r in archive["m0_slots"] if r["cid"] == group]
    selected = [r for r in rows if r["status"] == "selected"]
    evidence = {r["slot"]: raw(r) for r in selected}
    engine = Continuations(task, config)
    cal = EBankCalibratedSelector(cards, engine.generator, task["source_group_id"], None, archived=True)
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
        state, criteria = context.data["model_state"], context.data["criteria"]
        calibrated, audit = cal.choose(context, native, p)
        ulabel, up = uniform(criteria)
        uniform_calibrated, uniform_audit = cal.choose(context, ulabel, up)
        historic = HistoricalTop2(engine.generator, p).choose(state, criteria)
        pure = engine.label(TEACHER, context)
        labels = {"native_argmax": native, "top2_m5f": historic, "pure_m5f": pure,
                  "calibrated_m0": calibrated, "calibrated_uniform": uniform_calibrated}
        arms = {arm: engine.branch(event, checkpoint, label, TEACHER) | {"label": label}
                for arm, label in labels.items()}
        for arm, saved in row["arms"].items():
            require(all(arms[arm][k] == saved[k] for k in ("placed_items", "stop", "label")),
                    f"E4e branch reference changed {row['slot']} {arm}")
        result.append(row | {"arms": arms, "audit": audit, "uniform_audit": uniform_audit,
                             "probabilities": p, "public_binding": public_binding(context),
                             "full_root": start_key(event)})
    return result

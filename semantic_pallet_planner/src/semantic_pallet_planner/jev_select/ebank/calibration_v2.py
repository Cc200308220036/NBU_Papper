"""Versioned E5a-v2 calibration using only the current public decision."""
from math import exp, log
from time import perf_counter

from ..tier_e.m5_policy import COVERAGE_WEIGHT, SUCCESSOR_LIMIT, evaluate_root, strata
from ..tier_e.m5_scoring import SupportCritic, clip
from ..tier_e.m5_shadow import root_case, shadow_case
from .atoms import FAMILIES, OPERATORS, PublicAtoms
from .calibrator import tie_key, validate_prior
from .retrieval import retrieve

VERSION = "ebank_v2_calibration_v2"
TEMPERATURE = 0.25
SMOOTHING = 0.05
DELTA_MAX = 2.5


def conditional_prior(probabilities, legal):
    mass = sum(probabilities[label] for label in legal)
    uniform = 1 / len(legal)
    return {label: (1 - SMOOTHING) * (probabilities[label] / mass if mass else uniform)
            + SMOOTHING * uniform for label in legal}


def posterior(scores, criteria):
    peak = max(scores.values())
    weights = {label: exp(score - peak) for label, score in scores.items()}
    total = sum(weights.values())
    return {label: weights.get(label, 0.0) / total for label in criteria}


def f5_adjustments(atoms, scores):
    start = perf_counter()
    criteria, state = atoms.criteria, atoms.state
    ranked = sorted(scores, key=lambda label: (-scores[label], tie_key(criteria, label)))
    groups = strata(ranked, criteria)
    earlier = {box: [criteria[label]["pose"] for label in labels] for box, labels in groups.items()}
    critic = SupportCritic(state, criteria)
    case = root_case(state)
    config = atoms.generator | {"container": case["container"]}
    values, probes = {}, {}
    for labels in groups.values():
        for label in labels:
            root = criteria[label]
            base = critic.value(root)
            score, info = evaluate_root(state, shadow_case(case, root), root, base, earlier, config)
            values[label] = clip((score - base) / (SUCCESSOR_LIMIT + COVERAGE_WEIGHT), -1, 1)
            probes[label] = info
    return values, {"roots": len(probes), "attempts": sum(p["attempts"] for p in probes.values()),
                    "occluded_probes": sum(p["occluded_probes"] for p in probes.values()),
                    "strata": {box: len(labels) for box, labels in groups.items()},
                    "probes": probes, "elapsed_ms": (perf_counter() - start) * 1e3}


def scoped_f1(cards, atoms, source):
    return any(card["family_id"] == FAMILIES[0] and card["status"] == "ACTIVE"
               and source not in card["evidence_ledger"]["source_groups"]
               and card["trigger_signature"]["placed_count_range"][0] <= atoms.count
               <= card["trigger_signature"]["placed_count_range"][1] for card in cards)


def correction(card, similarity, atoms, legal, logprior, previous, audit):
    family, predicate = card["family_id"], card["predicate_layer"]
    if (predicate["operator_id"] != OPERATORS.get(family) or
            not all(0 <= v <= 1 for v in (similarity, predicate["confidence"], predicate["base_weight"]))):
        raise ValueError("Invalid experience operator or weight")
    if family == FAMILIES[0]:
        return
    if family == FAMILIES[4]:
        scores = {label: logprior[label] + clip(previous[label], -DELTA_MAX, DELTA_MAX) for label in legal}
        values, audit["f5"] = f5_adjustments(atoms, scores)
    else:
        values = {label: clip(atoms.utility(family, label), -1, 1) for label in legal}
    weight = similarity * predicate["confidence"] * predicate["base_weight"]
    for label, value in values.items():
        previous[label] += weight * value


def choose_v2(context, cards, generator, source, native, probabilities, *, archived=False):
    start = perf_counter()
    state, criteria = context.data["model_state"], context.data["criteria"]
    validate_prior(criteria, native, probabilities, archived=archived)
    atoms = PublicAtoms(state, criteria, generator) if cards else None
    hits = retrieve(cards, atoms, source)
    audit = {"native": native, "selected": native, "preserved": True, "confidence": probabilities[native],
             "hits": [{"id": c["card_id"], "family": c["family_id"], "similarity": s,
                       "cluster": c["trigger_signature"]["cluster_scope"]} for c, s in hits],
             "placed_count": len(state["placed_objects"]), "all_occluded_fallback": bool(
                 cards and all(atoms.occluded.values()) and scoped_f1(cards, atoms, source)),
             "projected": [], "f5": None}
    if hits:
        selected = apply_hits(criteria, native, probabilities, atoms, hits, audit)
    else:
        selected = native
    audit["elapsed_ms"] = (perf_counter() - start) * 1e3
    return selected, audit


def apply_hits(criteria, native, probabilities, atoms, hits, audit):
    clear = [label for label in criteria if not atoms.occluded[label]]
    projects = any(card["family_id"] == FAMILIES[0] for card, _ in hits) and clear
    legal = clear if projects else list(criteria)
    prior = conditional_prior(probabilities, legal)
    logprior = {label: log(value) for label, value in prior.items()}
    adjustments = dict.fromkeys(legal, 0.0)
    for card, similarity in hits:
        correction(card, similarity, atoms, legal, logprior, adjustments, audit)
    bounded = {label: clip(value, -DELTA_MAX, DELTA_MAX) for label, value in adjustments.items()}
    scores = {label: logprior[label] + value for label, value in bounded.items()}
    selected = min(legal, key=lambda label: (-scores[label], label != native, tie_key(criteria, label)))
    switch = None if selected == native else ("SAME_BOX_REPOSE" if
             criteria[native]["pick_object"] == criteria[selected]["pick_object"] else "CROSS_BOX_SWITCH")
    audit.update(selected=selected, preserved=selected == native, switch_type=switch,
                 projected=[label for label in criteria if label not in scores],
                 correction=bounded, posterior=posterior(scores, criteria))
    return selected

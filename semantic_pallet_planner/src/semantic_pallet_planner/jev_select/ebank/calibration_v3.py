"""Scale the final public prior and experience terms with a train-frozen gamma."""
from math import isfinite, log
from time import perf_counter

from ..tier_e.m5_scoring import clip
from .atoms import FAMILIES, PublicAtoms
from .calibration_v2 import DELTA_MAX, conditional_prior, correction, posterior, scoped_f1
from .calibrator import tie_key, validate_prior
from .retrieval import retrieve

VERSION = "ebank_v2_calibration_v3"
BETA = 0.5
SMOOTHING = 0.15


def validate_gamma(gamma):
    if type(gamma) not in (float, int) or not isfinite(gamma) or gamma <= 0:
        raise ValueError("v3 requires a positive finite frozen gamma")


def components(atoms, criteria, probabilities, hits, audit):
    clear = [label for label in criteria if not atoms.occluded[label]] if hits else []
    projects = clear and any(card["family_id"] == FAMILIES[0] for card, _ in hits)
    legal = clear if projects else list(criteria)

    # F5 keeps the frozen v2 probe ranking, independent of the fitted scale.
    prior_v2 = conditional_prior(probabilities, legal)
    logprior_v2 = {label: log(value) for label, value in prior_v2.items()}
    raw = dict.fromkeys(legal, 0.0)
    for card, similarity in hits:
        correction(card, similarity, atoms, legal, logprior_v2, raw, audit)

    mass = sum(probabilities[label] for label in legal)
    uniform_mass = 1 / len(legal)
    logprior = {
        label: log((1 - SMOOTHING) * (probabilities[label] / mass if mass else uniform_mass)
                   + SMOOTHING * uniform_mass)
        for label in legal
    }
    return logprior_v2, logprior, raw


def candidate_terms(context, cards, generator, source, native, probabilities, *, archived=False):
    state, criteria = context.data["model_state"], context.data["criteria"]
    validate_prior(criteria, native, probabilities, archived=archived)
    atoms = PublicAtoms(state, criteria, generator) if cards else None
    hits = retrieve(cards, atoms, source)
    audit = {"native": native, "confidence": probabilities[native], "f5": None,
             "hits": [{"id": c["card_id"], "family": c["family_id"], "similarity": similarity,
                       "cluster": c["trigger_signature"]["cluster_scope"]} for c, similarity in hits],
             "placed_count": len(state["placed_objects"]), "all_occluded_fallback": bool(
                 cards and all(atoms.occluded.values()) and scoped_f1(cards, atoms, source))}
    return criteria, audit, components(atoms, criteria, probabilities, hits, audit)


def score_choice(criteria, native, logprior, raw, gamma):
    bounded = {label: clip(gamma * value, -DELTA_MAX, DELTA_MAX) for label, value in raw.items()}
    scores = {label: BETA * logprior[label] + bounded[label] for label in raw}
    label = min(scores, key=lambda choice: (-scores[choice], choice != native, tie_key(criteria, choice)))
    return label, scores, bounded


def choose_v3(context, cards, generator, source, native, probabilities, *, gamma, archived=False):
    start = perf_counter()
    validate_gamma(gamma)
    criteria, audit, (logprior_v2, logprior, raw) = candidate_terms(
        context, cards, generator, source, native, probabilities, archived=archived)
    selected, scores, bounded = score_choice(criteria, native, logprior, raw, gamma)
    if not audit["hits"]:
        selected = native
    switch = None if selected == native else ("SAME_BOX_REPOSE" if
             criteria[native]["pick_object"] == criteria[selected]["pick_object"] else "CROSS_BOX_SWITCH")
    audit.update(selected=selected, preserved=selected == native, switch_type=switch, version=VERSION,
                 projected=[label for label in criteria if label not in scores], raw_experience=raw,
                 correction=bounded, posterior=posterior(scores, criteria), scores=scores,
                 logprior_v2=logprior_v2, scaled_logprior={label: BETA * x for label, x in logprior.items()},
                 elapsed_ms=(perf_counter() - start) * 1e3)
    return selected, audit

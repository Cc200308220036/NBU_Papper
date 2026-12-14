"""Validate discrete priors and apply bounded public posterior corrections."""
from math import exp, isfinite, log

from .. import selector
from ..contracts import digest
from ..tier_e.m5_scoring import clip, pose_rank
from .atoms import FAMILIES, OPERATORS, PublicAtoms
from .retrieval import retrieve

ALPHA = 1.0
DELTA_MAX = 1.5
EPSILON = 1e-4
TEMPERATURE = 0.10


def tie_key(criteria, label):
    return pose_rank(criteria[label]), label


def uniform(criteria):
    labels = sorted(criteria, key=lambda label: tie_key(criteria, label))
    return labels[0], dict.fromkeys(labels, 1 / len(labels))


def weak(context, *, temperature=TEMPERATURE):
    criteria = context.data["criteria"]
    base = selector.baseline_label(context, "shared_geometry")
    scores = {label: c["features"]["geometry_score"] for label, c in criteria.items()}
    peak = max(scores.values())
    weights = {label: exp((value - peak) / temperature) for label, value in scores.items()}
    return base, {label: value / sum(weights.values()) for label, value in weights.items()}


def validate_prior(criteria, native, probabilities, *, archived=False):
    config = {"probability_tolerance": 1e-5}
    if archived:
        config["probability_sum_validation"] = "strict_or_2dp_rounding_interval_v1"
    if (probabilities.keys() != criteria.keys() or native not in probabilities or
            any(type(p) not in (int, float) or not isfinite(p) or not 0 <= p <= 1
                for p in probabilities.values()) or
            not selector.probability_sum_valid(probabilities, config) or
            max(probabilities.values()) - probabilities[native] > 1e-5):
        raise ValueError("invalid_response")


def calibrate(criteria, native, probabilities, atoms, hits, *, archived=False):
    validate_prior(criteria, native, probabilities, archived=archived)
    audit = {"native": native, "selected": native, "preserved": True,
             "confidence": probabilities[native], "hits": []}
    if not hits:
        return native, audit
    families = [card["family_id"] for card, _ in hits]
    if len(set(families)) != len(families):
        raise ValueError("Duplicate experience family")
    clear = [label for label in criteria if not atoms.occluded[label]]
    legal = clear if FAMILIES[0] in families and clear else list(criteria)
    projected = len(legal) != len(criteria)
    mass = sum(probabilities[label] for label in legal)
    prior = {label: (probabilities[label] / mass if mass else 1 / len(legal)) if projected
             else probabilities[label] for label in legal}
    corrections = dict.fromkeys(legal, 0.0)
    for card, similarity in hits:
        family, predicate = card["family_id"], card["predicate_layer"]
        if (predicate["operator_id"] != OPERATORS.get(family) or
                not all(0 <= v <= 1 for v in (similarity, predicate["confidence"], predicate["base_weight"]))):
            raise ValueError("Invalid experience operator or weight")
        audit["hits"].append({"id": card["card_id"], "family": family, "similarity": similarity})
        if family != FAMILIES[0]:
            weight = ALPHA * similarity * predicate["confidence"] * predicate["base_weight"]
            for label, value in atoms.normalized(family, legal).items():
                corrections[label] += weight * value
    bounded = {label: clip(value, -DELTA_MAX, DELTA_MAX) for label, value in corrections.items()}
    scores = {label: log(max(prior[label], EPSILON)) + value for label, value in bounded.items()}
    label = min(legal, key=lambda choice: (-scores[choice], tie_key(criteria, choice)))
    fallback = not clear and FAMILIES[0] in families
    if fallback and not any(bounded.values()):
        label = native
    weights = {key: exp(value - max(scores.values())) for key, value in scores.items()}
    total = sum(weights.values())
    switch = None if label == native else ("SAME_BOX_REPOSE" if
             criteria[native]["pick_object"] == criteria[label]["pick_object"] else "CROSS_BOX_SWITCH")
    audit.update(selected=label, preserved=label == native, switch_type=switch,
                 projected=[label for label in criteria if label not in scores],
                 all_occluded_fallback=fallback, correction=bounded,
                 posterior={key: weights.get(key, 0.0) / total for key in criteria})
    return label, audit


def public_binding(context):
    data = context.data
    return digest([data["model_state"], data["display_mapping"], data["criteria"]])


class EBankCalibratedSelector:
    """Adapt any local or live prior provider bound to its exact public context."""

    def __init__(self, cards, generator, source_group, prior, *, archived=False, version=None, gamma=None, tau=None):
        self.version = version
        self.gamma = gamma
        self.tau = tau
        if tau is not None or version == "ebank_v2_calibration_v4":
            from .calibration_v4 import VERSION as V4, validate_tau
            if version != V4:
                raise ValueError("tau is configured only for v4")
            validate_tau(tau)
        if version is not None:
            from .calibration_v3 import VERSION, validate_gamma
            if version == VERSION:
                validate_gamma(gamma)
            elif gamma is not None:
                raise ValueError("gamma is configured only for v3")
        elif gamma is not None:
            raise ValueError("gamma is configured only for v3")
        self.cards, self.generator, self.source_group = cards, generator, source_group
        self.prior, self.archived = prior, archived
        self.audits = {}

    def choose(self, context, native, probabilities):
        if self.version is not None:
            from .calibration_v2 import VERSION, choose_v2
            from .calibration_v3 import VERSION as V3, choose_v3
            if self.version == VERSION:
                return choose_v2(context, self.cards, self.generator, self.source_group,
                                 native, probabilities, archived=self.archived)
            if self.version == V3:
                return choose_v3(context, self.cards, self.generator, self.source_group,
                                 native, probabilities, gamma=self.gamma, archived=self.archived)
            from .calibration_v4 import VERSION as V4, choose_v4
            if self.version == V4:
                return choose_v4(context, self.cards, self.generator, self.source_group,
                                 native, probabilities, tau=self.tau, archived=self.archived)
            raise ValueError("Unknown calibration version")
        data = context.data
        atoms = PublicAtoms(data["model_state"], data["criteria"], self.generator) if self.cards else None
        hits = retrieve(self.cards, atoms, self.source_group)
        return calibrate(data["criteria"], native, probabilities, atoms, hits, archived=self.archived)

    def select(self, context, *, decision_id):
        native, probabilities, binding = self.prior(context, decision_id)
        if binding != public_binding(context):
            return selector.result(context, status="invalid_response", source="test_double",
                                   error="prior_binding_mismatch")
        try:
            label, audit = self.choose(context, native, probabilities)
        except ValueError as exc:
            if str(exc) != "invalid_response":
                raise
            return selector.result(context, status="invalid_response", source="test_double",
                                   error="invalid_prior")
        self.audits[decision_id] = audit | {"public_binding": binding, "probabilities": probabilities}
        return selector.result(context, status="selected", source="test_double", label=label)

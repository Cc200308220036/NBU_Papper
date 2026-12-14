"""Temperature-scaled product of experts on the public legal subset."""
from math import exp, fsum, isfinite, log
from time import perf_counter

from ..tier_e.m5_scoring import clip
from .calibration_v2 import posterior
from .calibration_v3 import candidate_terms
from .calibrator import tie_key

VERSION = "ebank_v2_calibration_v4"
SMOOTHING = .10
PRIOR_MIN = .15
PRIOR_MAX = .65


def validate_tau(tau):
    if type(tau) not in (float, int) or not isfinite(tau) or tau <= 0:
        raise ValueError("v4 requires a positive finite frozen tau")


def log_experience(raw, tau):
    peak = max(raw.values())
    if min(raw.values()) == peak:
        return dict.fromkeys(raw, -log(len(raw)))
    centered = {}
    for label, value in raw.items():
        delta = value - peak
        centered[label] = delta / tau if isfinite(delta) else value / tau - peak / tau
    normalizer = log(fsum(exp(value) for value in centered.values()))
    return {label: value - normalizer for label, value in centered.items()}


def score_terms(probabilities, raw, tau):
    mass = fsum(probabilities[label] for label in raw)
    uniform = 1 / len(raw)
    log_prior = {
        label: log((1 - SMOOTHING) * (probabilities[label] / mass if mass else uniform)
                   + SMOOTHING * uniform)
        for label in raw
    }
    log_exp = log_experience(raw, tau)
    weight = clip(max(probabilities.values()), PRIOR_MIN, PRIOR_MAX)
    scores = {label: weight * log_prior[label] + (1 - weight) * log_exp[label] for label in raw}
    return scores, log_prior, log_exp, weight


def choose_v4(context, cards, generator, source, native, probabilities, *, tau, archived=False):
    start = perf_counter()
    validate_tau(tau)
    # Use the previous public projection and F5 ranking inputs before applying v4.
    criteria, audit, (logprior_v2, _, raw) = candidate_terms(
        context, cards, generator, source, native, probabilities, archived=archived)
    scores, log_prior, log_exp, weight = score_terms(probabilities, raw, tau)
    selected = native
    if audit["hits"]:
        selected = min(scores, key=lambda label: (-scores[label], label != native, tie_key(criteria, label)))
    switch = None if selected == native else ("SAME_BOX_REPOSE" if
             criteria[native]["pick_object"] == criteria[selected]["pick_object"] else "CROSS_BOX_SWITCH")
    audit.update(selected=selected, preserved=selected == native, switch_type=switch, version=VERSION,
                 projected=[label for label in criteria if label not in scores], raw_experience=raw,
                 scores=scores, posterior=posterior(scores, criteria), logprior_v2=logprior_v2,
                 log_p_smooth=log_prior, log_p_exp=log_exp, w_prior=weight,
                 elapsed_ms=(perf_counter() - start) * 1e3)
    return selected, audit

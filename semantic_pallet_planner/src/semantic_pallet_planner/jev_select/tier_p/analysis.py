"""Complete denominators and component-paired descriptive/statistical summaries."""
from collections import Counter, defaultdict
from itertools import product
import math
import random
from statistics import mean, stdev

from .manifest import BANDS, require
from .runner import NATURAL
from .wire import LOCAL, M0, REMOTE

ENDPOINTS = ("placed_items", "placed_item_ratio", "max_height_mm", "envelope_utilization")
BOOTSTRAP_REPS = 10000
ANALYSIS_SEED = 20261212


def describe(values):
    return {"n": len(values), "mean": mean(values) if values else None,
            "std": stdev(values) if len(values) > 1 else None,
            "min": min(values, default=None), "max": max(values, default=None)}


def arm_summary(rows):
    completed = [row for row in rows if row["termination"] in NATURAL]
    recorded = [row for row in rows if row["termination"] != "NOT_RUN"]
    v2 = Counter()
    for row in recorded:
        v2.update(row.get("v2", {}))
    choices = sum(row.get("choice_steps", 0) for row in recorded)
    decisions = sum(row.get("decision_steps", 0) for row in recorded)
    hits = sum(row.get("gate_hits", 0) for row in recorded)
    hit_orders = len({row["component"] for row in recorded if row.get("gate_hits", 0)})
    observed_orders = len({row["component"] for row in recorded})
    return {"planned_slots": len(rows), "recorded_slots": len(recorded), "criterion_endpoint_slots": len(completed),
            "terminations": dict(Counter(row["termination"] for row in rows)), "v2": dict(v2),
            "gate_hits": hits, "projections": sum(row.get("projections", 0) for row in recorded),
            "choice_steps": choices, "decision_steps": decisions,
            "gate_rate_among_choices": hits / choices if choices else None,
            "gate_rate_among_decisions": hits / decisions if decisions else None,
            "gate_hit_orders": hit_orders, "attempted_orders": observed_orders,
            "gate_hit_order_rate": hit_orders / observed_orders if observed_orders else None,
            "observed_input_tokens": describe([v for row in recorded for v in row.get("observed_input_tokens", [])]),
            "descriptive": {field: describe([row[field] for row in completed if row.get(field) is not None])
                            for field in ENDPOINTS}}


def signed_rank_exact(deltas):
    """Two-sided exact permutation of signs conditional on nonzero absolute ranks."""
    magnitudes = sorted((abs(value), value) for value in deltas if value)
    if not magnitudes:
        return {"nonzero_pairs": 0, "statistic": 0, "p_two_sided": 1.0}
    ranks, start = [], 0
    while start < len(magnitudes):
        end = start + 1
        while end < len(magnitudes) and magnitudes[end][0] == magnitudes[start][0]:
            end += 1
        ranks.extend([(start + 1 + end) / 2] * (end - start))
        start = end
    observed = abs(sum(math.copysign(rank, value) for rank, (_, value) in zip(ranks, magnitudes)))
    extreme = sum(abs(sum(rank * sign for rank, sign in zip(ranks, signs))) >= observed
                  for signs in product((-1, 1), repeat=len(ranks)))
    return {"nonzero_pairs": len(ranks), "statistic": observed, "p_two_sided": extreme / 2 ** len(ranks)}


def bootstrap_ci(deltas):
    if len(deltas) < 2:
        return None
    randomizer = random.Random(ANALYSIS_SEED)
    n = len(deltas)
    samples = sorted(sum(randomizer.choice(deltas) for _ in range(n)) / n for _ in range(BOOTSTRAP_REPS))
    return [samples[int((BOOTSTRAP_REPS - 1) * p)] for p in (.025, .975)]


def component_pairs(rows, method, field):
    groups = defaultdict(dict)
    for row in rows:
        if row["arm"] in (M0, method):
            groups[row["component"]][row["arm"], row["repeat"]] = row
    pairs, missing = {}, []
    for component, data in sorted(groups.items()):
        sides = {arm: [data.get((arm, repeat)) for repeat in (range(1, 2) if arm in LOCAL else range(1, 4))]
                 for arm in (M0, method)}
        values = {}
        for arm, repetitions in sides.items():
            if all(row is not None and row["termination"] in NATURAL and row.get(field) is not None for row in repetitions):
                values[arm] = mean(row[field] for row in repetitions)
        if len(values) != 2:
            missing.append(component)
        else:
            pairs[component] = values[method] - values[M0]
    vector = list(pairs.values())
    return {"planned_components": len(groups), "complete_components": len(pairs), "incomplete_components": missing,
            "by_component": pairs, "paired_mean_delta": mean(vector) if vector else None,
            "paired_mean_bootstrap_95_percent": bootstrap_ci(vector),
            "exact_two_sided_signed_rank": signed_rank_exact(vector) if vector else None}


def analyze(rows):
    """Report primary Full-12 M4 vs M0 load; other comparisons descriptive/exploratory."""
    require(len({row["id"] for row in rows}) == len(rows), "TIER_P_DUPLICATE_ANALYSIS_SLOT")
    cohorts = {"Full-12": rows, "Core-6": [r for r in rows if r["cohort"] == "Core-6"]}
    cohorts.update({f"{lo}–{hi}": [r for r in rows if tuple(r["band"]) == (lo, hi)] for lo, hi in BANDS})
    return {"contract": {"unit": "independent BED-BPP component",
                         "primary": "Full-12 M4 vs M0 placed_item_ratio",
                         "repeats": "mean of all three remote repeats or single deterministic run per component",
                         "missing": "reported by component; technical stops and NOT_RUN excluded from complete-pair inference",
                         "secondary": "exploratory, p values unadjusted",
                         "bootstrap": {"seed": ANALYSIS_SEED, "draws": BOOTSTRAP_REPS, "cluster": "component"}},
            "cohorts": {name: {"arms": {arm: arm_summary([r for r in group if r["arm"] == arm])
                                        for arm in LOCAL + REMOTE},
                               "versus_m0": {arm: {field: component_pairs(group, arm, field) for field in ENDPOINTS}
                                             for arm in LOCAL + REMOTE if arm != M0}}
                        for name, group in cohorts.items()}}

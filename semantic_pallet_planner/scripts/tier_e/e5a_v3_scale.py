"""Read sealed E5 archives and fit a single scale on complete training roots."""
from collections import Counter
from statistics import median
from types import SimpleNamespace

from semantic_pallet_planner.jev_select.config import generator_config
from semantic_pallet_planner.jev_select.contracts import digest
from semantic_pallet_planner.jev_select.ebank.calibration_v2 import TEMPERATURE
from semantic_pallet_planner.jev_select.ebank.calibration_v3 import (
    BETA, DELTA_MAX, SMOOTHING, VERSION, candidate_terms, score_choice, validate_gamma,
)
from semantic_pallet_planner.jev_select.ebank.calibrator import public_binding, weak
from semantic_pallet_planner.jev_select.ebank.pool_train import read, require
from semantic_pallet_planner.jev_select.tier_e.datasets import file_sha256

from e5a_runtime import ROOT
from e5a_v2_evidence import verified_training

V2 = ROOT / "EXP_TIER_E_20261214_E5A2_EBANK_CALIBRATION_FIX"
SNAPSHOT_SHA = "c0e9c478c9296febab1fd82fa679987356e5fc2400316196b97068d6ab90bca5"
CHECKSUMS_SHA = "3d8df0aa17a90b4e7e541f2040459345d70da3c2de3c6db48fea5128c4816419"
GENERATOR = {
    "candidate_generator": {
        "epsilon": .05, "geometry_score_weights": {"balance": .15, "compactness": .35, "height": .25,
                                                   "stability": .25},
        "name": "extreme_point_ems_style", "pose_tolerance_mm": 1, "top_k": 16,
        "version": "0.1.0", "yaw_degrees": [0, 90],
    },
    "support_ratio_min": .7,
}
HIGH = .35


def snapshot_from_archive():
    checksums = V2 / "checksums.sha256"
    path = V2 / "ebank_v2_snapshot.json"
    require(file_sha256(checksums) == CHECKSUMS_SHA and file_sha256(path) == SNAPSHOT_SHA,
            "Frozen 19-card v2 snapshot changed")
    require([SNAPSHOT_SHA, path.name] in [line.split() for line in checksums.read_text().splitlines()],
            "Snapshot absent from frozen checksum manifest")
    snapshot = read(path)
    cards = snapshot["cards"]
    require(len({c["card_id"] for c in cards}) == len(cards) == 19, "Frozen card count differs")
    for card in cards:
        ledger = card["evidence_ledger"]
        require(card["status"] == "ACTIVE" and ledger["root_refs"] and
                card["semantic_layer"]["counterexamples_and_limits"] and
                len(card["counterexamples"]) == ledger["negative_fork_count"] + ledger["neutral_fork_count"],
                "Frozen card evidence incomplete")
    return snapshot


def span(values):
    return max(values.values()) - min(values.values())


def train_terms(row, cards):
    context = SimpleNamespace(data=row["starting_public"])
    criteria, mapping = context.data["criteria"], context.data["display_mapping"]
    require(len(criteria) > 1 and criteria.keys() == mapping.keys() and
            len({v["candidate_id"] for v in mapping.values()}) == len(mapping) and
            digest(mapping) == row["mapping_digest"] and not context.data["model_state"]["memories"],
            "Frozen public state/pool mismatch")
    source = "BEDBPP_COMPONENT_" + row["cid"]
    native, probs = weak(context, temperature=TEMPERATURE)
    _, audit, (old, new, raw) = candidate_terms(context, cards, GENERATOR, source, native, probs)
    return ({"root": row["root"], "cid": row["cid"], "band": row["band"], "decision": row["decision"],
             "public_binding": public_binding(context), "pool_digest": row["pool_digest"],
             "state_digest": row["state_digest"], "mapping_digest": row["mapping_digest"],
             "origins": row["origins"], "pool_size": len(criteria), "legal_size": len(raw),
             "native": native, "confidence": probs[native], "hits": audit["hits"],
             "v2_logprior_span": span(old), "smoothed_logprior_span": span(new),
             "scaled_logprior_span": BETA * span(new), "raw_experience_span": span(raw)}, criteria, new, raw)


def describe(rows):
    names = ("v2_logprior_span", "smoothed_logprior_span", "scaled_logprior_span",
             "raw_experience_span", "v2_experience_span", "scaled_clipped_experience_span")
    return {"n": len(rows), "hits": sum(bool(r["hits"]) for r in rows),
            "legal_singletons": sum(r["legal_size"] == 1 for r in rows),
            **{name: {"median": median(r[name] for r in rows) if rows else None,
                      "zero": sum(r[name] == 0 for r in rows)} for name in names}}


def fit(terms):
    observations = [r for r, *_ in terms]
    low_rows = [r for r in observations if r["confidence"] < HIGH]
    high_rows = [r for r in observations if r["confidence"] >= HIGH]
    raw_median = median(r["raw_experience_span"] for r in observations)
    positive = [r["raw_experience_span"] for r in observations if r["raw_experience_span"] > 0]
    require(low_rows and positive, "Scale population is degenerate")
    denominator = raw_median or median(positive)
    numerator = median(r["scaled_logprior_span"] for r in low_rows)
    gamma = numerator / denominator
    validate_gamma(gamma)
    for row, criteria, logprior, raw in terms:
        label, _, bounded = score_choice(criteria, row["native"], logprior, raw, gamma)
        row.update(selected=label if row["hits"] else row["native"], f1_projected_native=row["native"] not in raw,
                   v2_experience_span=span({k: max(-DELTA_MAX, min(DELTA_MAX, v)) for k, v in raw.items()}),
                   scaled_clipped_experience_span=span(bounded),
                   cap_endpoints=sum(abs(v) >= DELTA_MAX for v in bounded.values()))
    return {"parameters": {"version": VERSION, "beta": BETA, "smoothing": SMOOTHING,
                           "gamma": gamma, "experience_cap": DELTA_MAX, "weak_temperature": TEMPERATURE},
            "recipe": {"source": "WeakPrior proxy, geometry_score softmax", "archived_train_probabilities": 0,
                       "low_p_threshold_exclusive": HIGH, "target_median_scaled_logprior_span": numerator,
                       "raw_median_all": raw_median, "raw_positive_n": len(positive), "denominator": denominator,
                       "denominator_population": "all roots" if raw_median else "positive-span roots",
                       "dev_grid": 0, "dev_scoring_before_freeze": 0},
            "overall": describe(observations), "low": describe(low_rows), "high": describe(high_rows),
            "by_band": {f"{lo}/{hi}": describe([r for r in observations if r["band"] == [lo, hi]])
                        for lo, hi in sorted({tuple(r["band"]) for r in observations})},
            "high_preservation": {"n": len(high_rows), "preserved": sum(r["native"] == r["selected"]
                                                                      for r in high_rows),
                                  "native_projected": sum(r["f1_projected_native"] for r in high_rows)},
            "rows": observations}


def freeze_scale(manifest, sources):
    train, roots, binding = verified_training(manifest)
    snapshot = snapshot_from_archive()
    require(snapshot["training_binding"] == binding and generator_config() == GENERATOR,
            "Snapshot training binding or frozen generator differs")
    refs = {row["root"] for row in roots}
    require(all(set(card["evidence_ledger"]["root_refs"]) <= refs for card in snapshot["cards"]),
            "Card root references outside sealed training archive")
    fit_result = fit([train_terms(row, snapshot["cards"]) for row in roots])
    baseline_choices = sum(step["route"] == "CHOICE_REQUIRED" for order in train
                           for base in order["result"]["baselines"].values() for step in base["steps"])
    fit_result.update(snapshot_sha256=SNAPSHOT_SHA, snapshot_digest=digest(snapshot), checksums_sha256=CHECKSUMS_SHA,
                      training_binding=binding, fit_source_digests=sources, generator=GENERATOR,
                      population={"orders": len(train), "complete_roots": len(roots),
                                  "archived_baseline_choice_appearances": baseline_choices,
                                  "root_appearances": binding["archived_counts"]["appearances"],
                                  "baseline_choice_appearances_without_full_root_receipt":
                                      baseline_choices - binding["archived_counts"]["appearances"],
                                  "orders_with_roots": len(Counter(r["cid"] for r in roots)),
                                  "train_raw_decodes": 0, "reconstructed_prefixes": 0,
                                  "mining_runs": 0, "reclustering_runs": 0})
    return fit_result, train, snapshot

"""Build E5a-v2 cards from already verified, frozen E5a training rows."""
from collections import Counter
from statistics import mean

from .atoms import FAMILIES
from .calibration_v2 import VERSION
from .mining import STAGES, cluster, make_card

BANDS = ((14, 20), (21, 30), (31, 40))


def support(rows):
    positive = [r for r in rows if any(p["sign"] == "positive" for p in r["pairs"].values())]
    pairs = [p for r in rows for p in r["pairs"].values()]
    return {"roots": len(rows), "positive_roots": len(positive),
            "positive_orders": len({r["cid"] for r in positive}),
            "pair_counts": dict(Counter(p["sign"] for p in pairs)),
            "mean_delta": mean(p["delta"] for p in pairs) if pairs else None}


def version_card(family, stage, band, rows, scope):
    card = make_card(family, stage, band, rows) if rows else None
    if card is None:
        return None
    signature = card["trigger_signature"]
    signature["cluster_scope"] = scope
    ledger = card["evidence_ledger"]
    ledger["positive_root_refs"] = [r["root"] for r in rows
                                    if any(p["sign"] == "positive" for p in r["pairs"].values())]
    predicate = card["predicate_layer"]
    pos, neg = ledger["positive_fork_count"], ledger["negative_fork_count"]
    predicate.update(confidence=pos / (pos + neg + 2), normalization="M5_NATIVE_CLIPPED", base_weight=1.0)
    if scope == "CLEARANCE_ALL_STAGES":
        signature.update(min_similarity=0.0, centroid_vector=None)
        predicate["normalization"] = "NONE"
        card["semantic_layer"]["counterexamples_and_limits"] = "全池遮挡时保留所有候选；其他监测拒单原因仍可能发生。"
    if scope == "CROSS_BAND_FALLBACK":
        card["card_id"] = f"EB2_{family}_{stage[0]}_CROSS_BAND"
    if family == FAMILIES[4]:
        predicate.update(normalization="M5_BOUNDED_SUCCESSOR_AND_COVERAGE", base_weight=0.45)
    card["calibration_version"] = VERSION
    return card


def build_bank(rows, train_ids):
    groups = cluster(rows, train_ids)
    cards, clusters = [], []
    for family in FAMILIES:
        if family == FAMILIES[0]:
            points = [r for r in rows if family in r["families"]]
            add_cluster(cards, clusters, family, (0, 40), (14, 40), points, "CLEARANCE_ALL_STAGES")
            continue
        for stage in STAGES:
            groups_by_band = {band: groups.get((family, stage, band), []) for band in BANDS}
            accepted = [add_cluster(cards, clusters, family, stage, band, points, "SPLIT")
                        for band, points in groups_by_band.items()]
            if family in FAMILIES[1:4] and not all(accepted):
                combined = [r for points in groups_by_band.values() for r in points]
                add_cluster(cards, clusters, family, stage, (14, 40), combined, "CROSS_BAND_FALLBACK")
    families = {}
    for family in FAMILIES:
        observed = [row for row in clusters if row["family"] == family]
        n = sum(row["accepted"] for row in observed)
        families[family] = {"cards": n, "status": "ACTIVE" if n else "EMPTY_FAMILY",
                            "observed_clusters": sum(r["roots"] > 0 for r in observed),
                            "rejected_clusters": sum(r["roots"] > 0 and not r["accepted"] for r in observed)}
    return {"version": VERSION, "families": families, "cards": cards, "cluster_audit": clusters}


def add_cluster(cards, clusters, family, stage, band, rows, scope):
    card = version_card(family, stage, band, rows, scope)
    if card:
        cards.append(card)
    clusters.append({"family": family, "stage": list(stage), "band": list(band), "scope": scope,
                     "accepted": card is not None, **support(rows)})
    return card is not None

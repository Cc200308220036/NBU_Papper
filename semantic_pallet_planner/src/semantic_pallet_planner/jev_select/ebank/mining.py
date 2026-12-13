"""Train-only deterministic evidence clustering and dual card construction."""
from collections import Counter, defaultdict
from statistics import mean

from .atoms import CONDITIONS, FAMILIES, OPERATORS

NATURAL = {"ALL_ITEMS_PLACED", "STOP_NO_PHYSICAL_CANDIDATE"}
STAGES = ((0, 5), (6, 12), (13, 40))
MIN_NET = 0.25
MIN_SIMILARITY = 0.78
GUIDANCE = (
    ("顶向下净空", "有无遮挡替代时，优先采用下落路径无遮挡的位置。"),
    ("保护底层承载", "可见替代允许时，避免弱承载箱占据低层或耗尽支撑余量。"),
    ("支撑与质心", "优先比较支撑比例和质心距支撑边界的裕量。"),
    ("空间连续与共面", "比较剩余空矩形、贴边程度及相邻顶面平整度。"),
    ("缓冲协同", "优先保留其他可见缓冲箱的可行位姿。"),
)


def contrast(student, teacher):
    delta = teacher["placed_items"] - student["placed_items"]
    avoided = student["stop"] not in NATURAL and teacher["stop"] in NATURAL
    sign = "positive" if delta > 0 or (delta == 0 and avoided) else ("negative" if delta < 0 else "neutral")
    return {"delta": delta, "avoided_abnormal": avoided, "sign": sign,
            "student_stop": student["stop"], "teacher_stop": teacher["stop"]}


def cluster(rows, train_ids):
    groups = defaultdict(list)
    for row in rows:
        if row["cid"] not in train_ids:
            raise ValueError("Card evidence outside authorized train pool")
        stage = next(s for s in STAGES if s[0] <= row["placed"] <= s[1])
        for family in row["families"]:
            groups[(family, stage, tuple(row["band"]))].append(row)
    return groups


def make_card(family, stage, band, rows):
    positive = [row for row in rows if any(p["sign"] == "positive" for p in row["pairs"].values())]
    outcomes = [pair for row in rows for pair in row["pairs"].values()]
    orders = sorted({r["cid"] for r in positive})
    net = mean(pair["delta"] for pair in outcomes)
    if len(orders) < 2 or len(positive) < 2 or net < MIN_NET:
        return None
    counts = Counter(pair["sign"] for pair in outcomes)
    centroid = [mean(v) for v in zip(*(r["vector"] for r in positive), strict=True)]
    counters = [{"root": r["root"], "switch_type": r["switch_type"], "continuation": continuation, **pair}
                for r in rows for continuation, pair in r["pairs"].items() if pair["sign"] != "positive"]
    title, guidance = GUIDANCE[FAMILIES.index(family)]
    return {
        "schema_version": "ebank_card_v2", "status": "ACTIVE", "family_id": family,
        "card_id": f"EB2_{family}_{stage[0]}_{band[0]}",
        "intervention_mode": "PROJECT_CLEAR" if family == FAMILIES[0] else "BOUNDED_POSTERIOR_WEIGHT",
        "trigger_signature": {"placed_count_range": list(stage), "placed_footprint_range": [0, 1],
                              "required_public_conditions": [CONDITIONS[family]], "centroid_vector": centroid,
                              "min_similarity": MIN_SIMILARITY},
        "semantic_layer": {"title": title, "when_to_apply": f"已装 {stage[0]}–{stage[1]} 件且公开条件满足。",
                           "guidance": guidance,
                           "evidence_summary": f"训练分叉双口径平均 {net:+.2f} 件，胜平负 "
                                               f"{counts['positive']}/{counts['neutral']}/{counts['negative']}。",
                           "counterexamples_and_limits": "仅适用于当前可见几何和包装约束。局部改善不能保证后续装入。"},
        "predicate_layer": {"operator_id": OPERATORS[family], "base_weight": 0.45,
                            "confidence": counts["positive"] / len(outcomes),
                            "scope": "ALL_PUBLIC_CANDIDATES", "normalization": "POOL_ZSCORE_CLIPPED",
                            "clip_range": [-1, 1]},
        "evidence_ledger": {"source_pool": "bed_bpp_v1_pool_train_30_v1",
                            "source_groups": sorted({f"BEDBPP_COMPONENT_{r['cid']}" for r in rows}),
                            "supporting_order_ids": orders, "positive_roots": len(positive),
                            "root_refs": [r["root"] for r in rows], "band": list(band),
                            **{f"{s}_fork_count": counts[s] for s in ("positive", "neutral", "negative")},
                            "mean_delta_same_continuation": net,
                            "switch_type_counts": dict(Counter(r["switch_type"] for r in rows))},
        "counterexamples": counters,
    }


def freeze(rows, train_ids):
    cards = defaultdict(list)
    groups = cluster(rows, train_ids)
    rejected = Counter()
    for (family, stage, band), points in sorted(groups.items()):
        card = make_card(family, stage, band, points)
        if card:
            cards[family].append(card)
        else:
            rejected[family] += 1
    ordered = {f: sorted(cards[f], key=lambda c: (-c["evidence_ledger"]["positive_roots"],
                                                  c["card_id"]))[:8] for f in FAMILIES}
    return {"version": "ebank_v2", "families": {f: {"status": "ACTIVE" if ordered[f] else "EMPTY_FAMILY",
                                                  "cards": len(ordered[f]), "rejected_clusters": rejected[f],
                                                  "observed_clusters": sum(key[0] == f for key in groups)}
                                               for f in FAMILIES},
            "cards": [card for f in FAMILIES for card in ordered[f]]}

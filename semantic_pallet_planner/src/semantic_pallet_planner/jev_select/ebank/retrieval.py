"""Family-capped public retrieval and semantic-only wire injection."""
from statistics import mean

from .atoms import FAMILIES


def retrieve(cards, atoms, source_group):
    if not cards:
        return []
    conditions, vector = atoms.conditions(), atoms.vector()
    top = {}
    for card in cards:
        if card["status"] != "ACTIVE" or source_group in card["evidence_ledger"]["source_groups"]:
            continue
        rule = card["trigger_signature"]
        lo, hi = rule["placed_count_range"]
        left, right = rule["placed_footprint_range"]
        if not lo <= atoms.count <= hi or not left <= atoms.footprint <= right + 1e-9:
            continue
        if not set(rule["required_public_conditions"]) <= conditions:
            continue
        similarity = 1 - mean(abs(a - b) for a, b in zip(vector, rule["centroid_vector"], strict=True))
        if similarity < rule["min_similarity"]:
            continue
        family = card["family_id"]
        key = (-similarity, card["card_id"])
        if family not in top or key < top[family][0]:
            top[family] = (key, card)
    return [(top[f][1], -top[f][0][0]) for f in FAMILIES if f in top]


def semantic_memories(hits):
    selected = sorted(hits, key=lambda hit: (-hit[1], hit[0]["card_id"]))[:3]
    return [dict(card["semantic_layer"]) for card, _ in selected]

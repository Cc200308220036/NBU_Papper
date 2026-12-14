"""Frozen two-card F-S retrieval on public state, with historical G2 weights."""
from dataclasses import dataclass
from decimal import Decimal
from itertools import combinations
from pathlib import Path

from .. import packaging_fs_geometry as fs, packaging_scenario_features as scenario
from ..contracts import canonical, digest
from ..ledger import read
from ..tier_e import file_sha256
from .manifest import OUTPUTS, require

CARD_ARCHIVE = OUTPUTS / "EXP_TIER_E_20261208_RETRIEVAL_DIAG/config.json"
CARD_SHA = "c6650c130eb86c8cb074872922e2061de4a2fe4dd23f5857cebfc525a34f3e43"
ANCHORS = OUTPUTS / "JEV_JM1_C1_REAL_BASELINES_20261112_01/public"
FEATURE_WEIGHTS = {
    "buffer_fill": .6, "placed_fill": 1.6, "placed_footprint_coverage": 1.4, "placed_height_ratio": 1.2,
    "buffer_mean_footprint_ratio": 1.4, "buffer_max_footprint_ratio": 1.4, "buffer_footprint_spread_ratio": .8,
    "buffer_height_spread_ratio": .8, "buffer_top_load_spread_scaled": .8, "buffer_mean_height_ratio": 1.,
    "buffer_mean_mass_scaled": .8, "buffer_effective_top_load_scaled": .9, "buffer_stackable_fraction": 1.,
    "candidate_floor_fraction": .4, "candidate_mean_resulting_height_ratio": 1., "placed_remaining_top_load_scaled": .8,
}


def public_vector(view):
    state, pool = view["state"], view["pool"]
    facts = scenario.build_signature(view)["features"]
    sizes, placed = state["buffer"], state["placed_objects"]
    c = state["container"]
    area = c["length_mm"] * c["width_mm"]
    height, count = c["max_height_mm"], len(sizes)
    footprints = [row["size_mm"][0] * row["size_mm"][1] / area for row in sizes]
    heights = [row["size_mm"][2] / height for row in sizes]
    capacities = [float(row["max_top_load_kg"] or 0) if row["stackable"] else 0. for row in sizes]
    top = float(facts["placed_max_top_mm"]["value"] or 0)
    rem_load = float(facts["placed_area_remaining_top_load_sum_kg"]["value"] or 0)
    return {
        "buffer_fill": min(1., count / 3),
        "placed_fill": min(1., facts["placed_volume_ratio"]["value"]),
        "placed_footprint_coverage": min(1., facts["placed_projection_union_ratio"]["value"]),
        "placed_height_ratio": min(1., top / height),
        "buffer_mean_footprint_ratio": sum(footprints) / count, "buffer_max_footprint_ratio": max(footprints),
        "buffer_footprint_spread_ratio": max(footprints) - min(footprints),
        "buffer_height_spread_ratio": max(heights) - min(heights),
        "buffer_top_load_spread_scaled": min(1., (max(capacities) - min(capacities)) / 50.),
        "buffer_mean_height_ratio": sum(heights) / count,
        "buffer_mean_mass_scaled": min(1., (sum(row["mass_kg"] for row in sizes) / count) / 50.),
        "buffer_effective_top_load_scaled": min(1., (sum(capacities) / count) / 50.),
        "buffer_stackable_fraction": sum(float(row["stackable"]) for row in sizes) / count,
        "candidate_floor_fraction": facts["candidate_floor_fraction"]["value"],
        "candidate_mean_resulting_height_ratio": (
            sum(max(top, row["pose"]["z_base_mm"] + row["oriented_size_mm"][2]) for row in pool) / len(pool) / height
        ),
        "placed_remaining_top_load_scaled": min(1., max(0., rem_load) / 100.) if placed else 0.,
    }


def fit_sets(view):
    state = view["state"]
    payload = {"version": fs.JM_FS_INPUT, "coordinate": fs.COORDINATE, "precision": "SAVED_LEXEMES",
               "state": {"container": {k: state["container"][k] for k in ("length_mm", "width_mm", "max_height_mm")},
                         "buffer": [{key: row[key] for key in ("item_id", "size_mm")} for row in state["buffer"]],
                         "placed_objects": [{key: row[key] for key in ("item_id", "size_mm", "pose", "oriented_size_mm")}
                                            for row in state["placed_objects"]]},
               "pool": view["pool"], "descriptor_scope": {"mode": "FULL_POOL", "contrast": None},
               "provenance": {"state_sha256": "0" * 64, "pool_sha256": "0" * 64}}
    encoded = canonical(fs.normalize(payload)).encode()
    result = fs.evaluate(encoded, expected_sha256=fs.sha(encoded))["semantic"]
    return {row["candidate_id"]: set(row["fit_ids"] or []) for row in result.get("actions", [])
            if result["status"] == "VALUE" and row["status"] == "VALUE"}


def has_strict_pair(view):
    floor = [row for row in view["pool"] if row["pose"]["z_base_mm"] == 0]
    same = [(a, b) for a, b in combinations(floor, 2)
            if a["pick_item_id"] == b["pick_item_id"] and a["pose"]["yaw_deg"] == b["pose"]["yaw_deg"]
            and a["pose"] != b["pose"]]
    if not same:
        return False
    fits = fit_sets(view)
    return any(a["candidate_id"] in fits and b["candidate_id"] in fits
               and (fits[a["candidate_id"]] < fits[b["candidate_id"]] or fits[b["candidate_id"]] < fits[a["candidate_id"]])
               for a, b in same)


def load_cards(repo: Path):
    path = repo / CARD_ARCHIVE
    require(file_sha256(path) == CARD_SHA, "TIER_P_EXPERIENCE_ARCHIVE_CHANGED")
    cards = []
    for card in read(path)["experience_library_cards"]:
        if card["family_id"] != "F_S_FLOOR_FIT" or card["status"] != "EXPLORATION_ACTIVE":
            continue
        anchor = repo / ANCHORS / card["private_provenance"]["state_ref"]
        state, pool = read(anchor / "prefix.json"), read(anchor / "pool.json")
        view = scenario.from_saved_public(state, pool, expected_pool_count=len(pool), expected_raw_pool_digest=digest(pool))
        cards.append(card | {"vector": public_vector(view), "anchor_digest": digest([state, pool])})
    require(len(cards) == 2, "TIER_P_EXPERIENCE_CARD_COUNT")
    return cards


def render_entry(card, aligned):
    entry = {"kind": "exp_v1", "family": card["family_id"],
             "scope": card["applicability_conditions"]["required_tradeoff"], "rule": card["action_guidance"]["rule"],
             "evidence": card["facts"]["outcome_summary"],
             "boundary": card["counterexamples_and_limits"]["counterexamples"]}
    if aligned:
        entry["rule"] = ("Strongly avoid floor poses with is_floor_fit_dominated=true "
                         "(floor_fit_deficit_vs_box_best > 0). For comparable floor poses with "
                         "is_floor_fit_dominated=false, favor higher geometry_score and shorter min_wall_clearance_mm.")
        entry["boundary"] = "Apply only at z_base_mm=0 with a same-box floor fit difference."
    require(len(canonical([entry]).encode()) <= 1600, "TIER_P_EXPERIENCE_BYTE_BUDGET")
    return entry


@dataclass(frozen=True)
class Gate:
    cards: list

    def choose(self, state, criteria, excluded_sources):
        placed = len(state["placed_objects"])
        if not 1 <= placed <= 7:
            return None, "STAGE_GATE"
        floor, upper = [], []
        for row in criteria.values():
            scores = floor if row["pose"]["z_base_mm"] == 0 else upper
            scores.append(Decimal(str(row["features"]["geometry_score"])))
        if not floor or (upper and max(upper) > max(floor)):
            return None, "GEOMETRY_GATE"
        view = scenario.from_current_public(state, criteria, expected_candidate_labels=list(criteria))
        if not has_strict_pair(view):
            return None, "TRADEOFF_GATE"
        query = public_vector(view)
        admitted = []
        for card in self.cards:
            prov = card["private_provenance"]
            tags = {prov[field] for field in ("original_order", "source_group", "source_component")}
            if tags & excluded_sources:
                continue
            conditions = card["applicability_conditions"]
            if query["placed_footprint_coverage"] > conditions["placed_footprint_max"] + 1e-9:
                continue
            gaps = {key: abs(query[key] - card["vector"][key]) for key in FEATURE_WEIGHTS}
            distance = sum(weight * gaps[key] for key, weight in FEATURE_WEIGHTS.items()) / sum(FEATURE_WEIGHTS.values())
            score = 1. / (1. + 1.2 * distance)
            if score >= .86 and max(gaps[key] for key in conditions["key_features"]) <= .30:
                admitted.append((-round(score, 6), card["card_id"], card))
        return (min(admitted)[2], "HIT") if admitted else (None, "SIMILARITY_OR_SOURCE_GATE")

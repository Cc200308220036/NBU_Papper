"""Public-state policy and shadow evaluation for the E4a ablation."""
from __future__ import annotations

from itertools import islice
from statistics import median

from semantic_pallet_planner.evaluation.geometry_oracle import TOL, bounds, support_rect, union_area
from semantic_pallet_planner.evaluation.state import apply_candidate
from semantic_pallet_planner.jev_select.packaging_runtime import layout_facts, resources
from semantic_pallet_planner.o4.extensions.e2.candidates import generate
from semantic_pallet_planner.planner.scoring import geometry_score

LOAD_WEIGHT = 0.16
DECK_WEIGHT = 0.04
SUCCESSOR_WEIGHT = 0.25


def physical_object(obj):
    """Translate the public alias and packaging fields to the shared interface."""
    return {
        "item_id": obj["object_id"],
        "dimensions_mm": obj["dimensions_mm"],
        "mass_kg": obj["mass_kg"],
        "stackable": obj["stackable"],
        "top_load_limit_kg_synthetic": obj["max_top_load_kg"],
    }


def public_case(state):
    visible = state["available_objects"]
    if len(visible) > 3:
        raise ValueError("Expected at most three visible boxes")
    placed = [
        physical_object(obj) | {"pose": obj["pose"], "oriented_size_mm": obj["oriented_size_mm"]}
        for obj in state["placed_objects"]
    ]
    loads, edges, _ = layout_facts(placed)
    for obj in placed:
        name = obj["item_id"]
        obj.update(supported_load_kg=loads[name], support_fractions=edges[name])
    return {
        "container": state["container"],
        "placed_items": placed,
        "available_items": [physical_object(obj) for obj in visible],
    }


def public_candidate(criterion):
    return {
        "pick_item_id": criterion["pick_object"],
        "pose": criterion["pose"],
        "oriented_size_mm": criterion["oriented_size_mm"],
    }


def project(case, candidate):
    return case | {
        "placed_items": apply_candidate(case, candidate),
        "available_items": [
            obj for obj in case["available_items"] if obj["item_id"] != candidate["pick_item_id"]
        ],
    }


def successors(case, generator_config):
    """Run the same E2 sampling backend on remaining public aliases only."""
    shadow = {
        "container": case["container"],
        "placed_items": case["placed_items"],
        "pending_items": [
            {"item": obj, "arrival_index": i} for i, obj in enumerate(case["available_items"])
        ],
        "event_index": 0,
    }
    return {
        obj["item_id"]: generate(shadow, obj["item_id"], [], generator_config)[0]
        for obj in case["available_items"]
    }


def surface(case, reference_mass, reference_height):
    """Measure vertically exposed box tops with enough headroom for the reference height."""
    container = case["container"]
    area = container["length_mm"] * container["width_mm"]
    objects = case["placed_items"]
    rectangles = [bounds(obj) for obj in objects]
    decks = {}
    low_nonstack = low_weak = load_area = exposed_total = 0.0
    for obj, box in zip(objects, rectangles):
        if container["max_height_mm"] - box[5] + TOL < reference_height:
            continue
        occlusion = [
            overlap for other in rectangles if other[4] >= box[5] - TOL
            if (overlap := support_rect(box, other))
        ]
        exposed = max(0.0, (box[1] - box[0]) * (box[3] - box[2]) - union_area(occlusion))
        if exposed <= TOL:
            continue
        exposed_total += exposed
        decks[box[5]] = decks.get(box[5], 0.0) + exposed
        remaining = resources(obj, obj["supported_load_kg"])["remaining_top_load_kg"]
        load_area += exposed * min(1.0, max(0.0, remaining / reference_mass))
        if box[4] <= TOL:
            if not obj["stackable"]:
                low_nonstack += exposed
            elif remaining < reference_mass:
                low_weak += exposed
    dominant = max(decks.values(), default=0.0)
    return {
        "exposed_top_mm2": exposed_total,
        "deck_fraction": dominant / area,
        "off_dominant_level_mm2": exposed_total - dominant,
        "top_levels": len(decks),
        "load_weighted_top_fraction": load_area / area,
        "floor_nonstackable_top_mm2": low_nonstack,
        "floor_weak_top_mm2": low_weak,
    }


def references(case):
    visible = case["available_items"]
    return (
        max(1e-9, median(obj["mass_kg"] for obj in visible)),
        min(obj["dimensions_mm"]["height"] for obj in visible),
    )


def surface_value(case, refs, *, load_aware):
    facts = surface(case, *refs)
    return DECK_WEIGHT * facts["deck_fraction"] + (
        LOAD_WEIGHT * facts["load_weighted_top_fraction"] if load_aware else 0.0
    )


def root_rank(label, criteria):
    criterion = criteria[label]
    pose = criterion["pose"]
    return (
        -criterion["features"]["geometry_score"],
        pose["x_mm"], pose["y_mm"], pose["z_base_mm"], pose["yaw_deg"],
        criterion["pick_object"], label,
    )


def rank_roots(criteria):
    return sorted(criteria, key=lambda label: root_rank(label, criteria))


class PublicPolicy:
    """Depth two means the root and at most one simulated continuation."""

    def __init__(self, generator_config, *, depth, load_aware, top_k):
        self.generator_config = generator_config
        self.depth = depth
        self.load_aware = load_aware
        self.top_k = top_k

    def choose(self, state, criteria):
        case = public_case(state)
        refs = references(case)
        labels = rank_roots(criteria)
        if self.depth == 1:
            return max(labels, key=lambda label: self.one_step(case, criteria[label], refs))
        return max(islice(labels, self.top_k), key=lambda label: self.two_step(case, criteria[label], refs))

    def one_step(self, case, criterion, refs):
        after = project(case, public_candidate(criterion))
        facts = surface(after, *refs)
        return criterion["features"]["geometry_score"] + LOAD_WEIGHT * facts["load_weighted_top_fraction"]

    def two_step(self, case, criterion, refs):
        after = project(case, public_candidate(criterion))
        by_object = successors(after, self.generator_config)
        coverage = sum(bool(pool) for pool in by_object.values())
        root_geometry = criterion["features"]["geometry_score"]
        continuation = max(
            (self.terminal_value(after, candidate, refs) for pool in by_object.values() for candidate in pool),
            default=surface_value(after, refs, load_aware=self.load_aware),
        )
        return coverage, root_geometry + continuation

    def terminal_value(self, after, candidate, refs):
        leaf = project(after, candidate)
        return (
            SUCCESSOR_WEIGHT * geometry_score(candidate)
            + surface_value(leaf, refs, load_aware=self.load_aware)
        )

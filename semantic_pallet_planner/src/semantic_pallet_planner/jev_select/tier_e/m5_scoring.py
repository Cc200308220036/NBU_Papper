"""Frozen M5 v3 public space, load, and support criteria."""
from types import MappingProxyType
from statistics import median

from semantic_pallet_planner.evaluation.geometry_oracle import TOL, bounds

from .m5_space import Space, area

WEIGHTS = MappingProxyType({
    "floor_space": 0.28, "layer_space": 0.12, "edge_contact": 0.16,
    "coplanar_edge": 0.14, "envelope": 0.18, "height_increase": 0.16,
    "strong_base": 0.30, "weak_base": 0.55, "weak_alternative": 0.45,
    "capacity_pressure": 0.20,
})
PRESSURE_RATIO = 0.75


class Critic:
    def __init__(self, state, criteria):
        self.visible = {obj["object_id"]: obj for obj in state["available_objects"]}
        if not 0 < len(self.visible) <= 3:
            raise ValueError("Expected one to three visible boxes")
        self.reference_mass = max(TOL, median(obj["mass_kg"] for obj in self.visible.values()))
        self.reference_height = median(obj["dimensions_mm"]["height"] for obj in self.visible.values())
        self.largest_mass = max(obj["mass_kg"] for obj in self.visible.values())
        feasible = {criterion["pick_object"] for criterion in criteria.values()}
        self.strong_alternative = any(self.strong(self.visible[key]) for key in feasible)
        self.space = Space(state["container"], state["placed_objects"])

    def strong(self, obj):
        return obj["stackable"] and obj["max_top_load_kg"] >= self.reference_mass

    def base_load(self, criterion):
        obj = self.visible[criterion["pick_object"]]
        z = criterion["pose"]["z_base_mm"]
        low = max(0.0, 1.0 - z / self.reference_height)
        penalty = 0.0
        if not self.strong(obj):
            penalty = low * WEIGHTS["weak_base"] * (
                1 + WEIGHTS["weak_alternative"] * self.strong_alternative
            )
        return penalty, low

    def pressure(self, criterion):
        ratios = []
        for change in criterion["load_changes"]:
            before = change["max_top_load_kg"] - change["before_top_load_kg"]
            if before <= TOL or change["remaining_top_load_kg"] >= self.reference_mass:
                continue
            ratio = min(1.0, change["increment_top_load_kg"] / before)
            ratios.append(max(0.0, ratio - PRESSURE_RATIO) / (1 - PRESSURE_RATIO))
        return WEIGHTS["capacity_pressure"] * max(ratios, default=0.0)

    def value(self, criterion):
        box = bounds(criterion)
        obj = self.visible[criterion["pick_object"]]
        weak, low = self.base_load(criterion)
        floor, layer = self.space.retained(box)
        contact, flat = self.space.contacts(box)
        envelope, elevation = self.space.envelope(box)
        strength = min(1.0, obj["max_top_load_kg"] / (2 * self.reference_mass))
        mass = obj["mass_kg"] / max(TOL, self.largest_mass)
        footprint = min(1.0, 3 * area(box) / self.space.area)
        foundation = low * strength * (footprint + mass) / 2 if self.strong(obj) else 0
        return (
            WEIGHTS["floor_space"] * floor + WEIGHTS["layer_space"] * layer
            + WEIGHTS["edge_contact"] * contact + WEIGHTS["coplanar_edge"] * flat
            + WEIGHTS["envelope"] * envelope - WEIGHTS["height_increase"] * elevation
            + WEIGHTS["strong_base"] * foundation - weak - self.pressure(criterion)
        )


def pose_rank(criterion):
    p = criterion["pose"]
    return (p["z_base_mm"], p["x_mm"], p["y_mm"], p["yaw_deg"], criterion["pick_object"])


SUPPORT_TARGET = 0.90
MARGIN_TARGET = 0.20
RATIO_WEIGHT = 0.18
MARGIN_WEIGHT = 0.15


def clip(value, low, high):
    return min(high, max(low, value))


def margin_fraction(criterion):
    return 2 * criterion["features"]["com_margin_mm"] / min(criterion["oriented_size_mm"][:2])


def support_value(criterion):
    """Centered supports receive credit. Floor contact is the zero reference."""
    if criterion["pose"]["z_base_mm"] <= TOL:
        return 0.0
    ratio = criterion["features"]["support_ratio"]
    # The existing physical gate starts at 0.70. The public 0.90 target
    # centers the score across the lower and upper halves of the usable range.
    contact = clip((ratio - SUPPORT_TARGET) / 0.20, -1.0, 0.5)
    center = clip((margin_fraction(criterion) - MARGIN_TARGET) / MARGIN_TARGET, -1.0, 1.0)
    return RATIO_WEIGHT * contact + MARGIN_WEIGHT * center


class SupportCritic(Critic):
    def value(self, criterion):
        return super().value(criterion) + support_value(criterion)

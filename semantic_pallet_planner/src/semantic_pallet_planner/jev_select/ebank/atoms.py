"""Pure public features used by the frozen experience operator whitelist."""
from collections import defaultdict
from statistics import mean, pstdev

from semantic_pallet_planner.evaluation.geometry_oracle import TOL, bounds

from ..tier_e.m5_policy import blocked, probe_leaves
from ..tier_e.m5_scoring import Critic, WEIGHTS, clip, support_value
from ..tier_e.m5_shadow import root_case, shadow_case
from ..tier_e.m5_space import area

FAMILIES = (
    "F1_TOPDOWN_CLEARANCE", "F2_LOAD_BASE_PROTECTION", "F3_SUPPORT_STABILITY",
    "F4_SPACE_COPLANAR", "F5_BUFFER_SYNERGY",
)
OPERATORS = dict(zip(FAMILIES, ("f1_clearance_v1", "f2_load_base_utility_v1",
                               "f3_support_utility_v1", "f4_space_utility_v1", "f5_buffer_utility_v1")))
CONDITIONS = dict(zip(FAMILIES, ("mixed_clearance", "strong_and_weak_or_pressure",
                                 "varied_support", "varied_space", "multiple_visible_choices")))


class PublicAtoms:
    def __init__(self, state, criteria, generator):
        self.state, self.criteria, self.generator = state, criteria, generator
        self.critic = Critic(state, criteria)
        self.space = self.critic.space
        self.boxes = {label: bounds(c) for label, c in criteria.items()}
        self.occluded = {label: blocked(box, self.space.boxes) for label, box in self.boxes.items()}
        self.count = len(state["placed_objects"])
        self.footprint = sum(area(b) for b in self.space.boxes if b[4] <= TOL) / self.space.area
        self.values = {}
        self.earlier = defaultdict(list)
        for c in criteria.values():
            self.earlier[c["pick_object"]].append(c["pose"])

    def load(self, criterion):
        obj = self.critic.visible[criterion["pick_object"]]
        weak, low = self.critic.base_load(criterion)
        strength = min(1.0, obj["max_top_load_kg"] / (2 * self.critic.reference_mass))
        mass = obj["mass_kg"] / self.critic.largest_mass
        footprint = min(1.0, 3 * area(bounds(criterion)) / self.space.area)
        foundation = low * strength * (footprint + mass) / 2 if self.critic.strong(obj) else 0
        return WEIGHTS["strong_base"] * foundation - weak - self.critic.pressure(criterion)

    def coplanar(self, box):
        floor, layer = self.space.retained(box)
        contact, flat = self.space.contacts(box)
        envelope, elevation = self.space.envelope(box)
        return (WEIGHTS["floor_space"] * floor + WEIGHTS["layer_space"] * layer +
                WEIGHTS["edge_contact"] * contact + WEIGHTS["coplanar_edge"] * flat +
                WEIGHTS["envelope"] * envelope - WEIGHTS["height_increase"] * elevation)

    def synergy(self, label):
        case = root_case(self.state)
        shadow = shadow_case(case, self.criteria[label])
        configuration = self.generator | {"container": case["container"]}
        leaves, _, _ = probe_leaves(shadow, self.earlier, configuration)
        return len(leaves) / max(1, len(shadow["available_items"]))

    def utility(self, family, label):
        key = family, label
        if key not in self.values:
            operators = {FAMILIES[0]: lambda: float(not self.occluded[label]),
                         FAMILIES[1]: lambda: self.load(self.criteria[label]),
                         FAMILIES[2]: lambda: support_value(self.criteria[label]),
                         FAMILIES[3]: lambda: self.coplanar(self.boxes[label]),
                         FAMILIES[4]: lambda: self.synergy(label)}
            self.values[key] = operators[family]()
        return self.values[key]

    def conditions(self):
        weak = any(not self.critic.strong(o) for o in self.critic.visible.values())
        low = any(b[4] < self.critic.reference_height for b in self.boxes.values())
        pressure = any(self.critic.pressure(c) > TOL for c in self.criteria.values())
        values = (
            len(set(self.occluded.values())) == 2,
            (weak and low and self.critic.strong_alternative) or pressure,
            self.varies(FAMILIES[2]), self.varies(FAMILIES[3]),
            len(self.critic.visible) > 1 and len(self.criteria) > 1,
        )
        return {CONDITIONS[f] for f, enabled in zip(FAMILIES, values, strict=True) if enabled}

    def varies(self, family):
        values = [self.utility(family, label) for label in self.criteria]
        return max(values) - min(values) > 1e-6

    def normalized(self, family, labels):
        values = {label: self.utility(family, label) for label in labels}
        center, spread = mean(values.values()), pstdev(values.values())
        return {label: clip((value - center) / spread, -1, 1) if spread > 1e-12 else 0.0
                for label, value in values.items()}

    def vector(self):
        objects = list(self.critic.visible.values())
        masses = [o["mass_kg"] for o in objects]
        sizes = [o["dimensions_mm"] for o in objects]
        support = [c["features"]["support_ratio"] for c in self.criteria.values()]
        floor = [b[4] <= TOL for b in self.boxes.values()]
        z = [b[4] / self.space.ceiling for b in self.boxes.values()]
        vector = (self.count / 40, self.footprint, self.space.height / self.space.ceiling,
                  len(objects) / 3, len(self.earlier) / 3, len(self.criteria) / 48,
                  mean(self.occluded.values()), mean(floor), mean(z), max(z),
                  mean(support), min(support), mean(self.critic.strong(o) for o in objects),
                  min(masses) / max(masses),
                  mean(o["length"] * o["width"] / self.space.area for o in sizes),
                  max(area(r) for r in self.space.empty_rectangles(0)) / self.space.area
                  if self.space.empty_rectangles(0) else 0.0)
        return [clip(value, 0, 1) for value in vector]

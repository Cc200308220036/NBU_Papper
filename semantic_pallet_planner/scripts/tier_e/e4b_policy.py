"""Public one-step critics and the bounded stratified lookahead ablation."""
from collections import defaultdict
from statistics import median

from semantic_pallet_planner.evaluation.geometry_oracle import TOL, bounds

from e4b_space import Space, area

BASE = "local_geometry"
LOAD = "M5d_TrueLoadFix_1Step"
SPACE = "M5e_Decoupled_SpaceLoad_1Step"
LOOK = "M5f_StratifiedLookahead"
ARMS = (BASE, LOAD, SPACE, LOOK)
WEIGHTS = {
    "floor_space": 0.28, "layer_space": 0.12, "edge_contact": 0.16,
    "coplanar_edge": 0.14, "envelope": 0.18, "height_increase": 0.16,
    "strong_base": 0.30, "weak_base": 0.55, "weak_alternative": 0.45,
    "capacity_pressure": 0.20, "successor": 0.40, "coverage": 0.16,
}
PRESSURE_RATIO = 0.75
ROOTS_PER_BOX = 2


class Critic:
    def __init__(self, state, criteria, *, use_space=True):
        self.visible = {obj["object_id"]: obj for obj in state["available_objects"]}
        if not 0 < len(self.visible) <= 3:
            raise ValueError("Expected one to three visible boxes")
        self.reference_mass = max(TOL, median(obj["mass_kg"] for obj in self.visible.values()))
        self.reference_height = median(obj["dimensions_mm"]["height"] for obj in self.visible.values())
        self.largest_mass = max(obj["mass_kg"] for obj in self.visible.values())
        feasible = {criterion["pick_object"] for criterion in criteria.values()}
        self.strong_alternative = any(self.strong(self.visible[key]) for key in feasible)
        self.space = Space(state["container"], state["placed_objects"]) if use_space else None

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

    def load_value(self, criterion):
        weak, _ = self.base_load(criterion)
        return -weak - self.pressure(criterion)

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


def ranked(criteria, scores):
    return sorted(criteria, key=lambda label: (-scores[label], pose_rank(criteria[label]), label))


def stratified_roots(criteria, scores):
    groups = defaultdict(list)
    for label in ranked(criteria, scores):
        group = groups[criteria[label]["pick_object"]]
        if len(group) < ROOTS_PER_BOX:
            group.append(label)
    return dict(groups)


class Policy:
    def __init__(self, arm, generator_config):
        if arm not in (LOAD, SPACE, LOOK):
            raise ValueError(f"Unsupported experimental arm {arm}")
        self.arm = arm
        self.config = generator_config
        self.audit = None

    def choose(self, state, criteria):
        critic = Critic(state, criteria, use_space=self.arm != LOAD)
        if self.arm == LOAD:
            # Existing geometry is only a secondary key in this load-only ablation.
            scores = {label: critic.load_value(c) for label, c in criteria.items()}
            answer = min(criteria, key=lambda label: (
                -scores[label], -criteria[label]["features"]["geometry_score"],
                pose_rank(criteria[label]), label,
            ))
            self.audit = {"root_pool": len(criteria)}
            return answer
        scores = {label: critic.value(c) for label, c in criteria.items()}
        if self.arm == SPACE:
            self.audit = {"root_pool": len(criteria)}
            return ranked(criteria, scores)[0]

        from e4b_lookahead import score_roots

        groups = stratified_roots(criteria, scores)
        values, probes = score_roots(state, criteria, scores, groups, self.config)
        self.audit = {"root_pool": len(criteria), "strata": {k: len(v) for k, v in groups.items()},
                      "probes": probes}
        return ranked({label: criteria[label] for label in values}, values)[0]

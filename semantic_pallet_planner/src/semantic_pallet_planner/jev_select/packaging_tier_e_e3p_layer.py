"""Public geometry policies for the E3p offline audit."""
from collections import Counter
from decimal import Decimal

from semantic_pallet_planner.evaluation.geometry_oracle import TOL, bounds

from . import selector
from .packaging_tier_e_e3f_cross_source_diag import LocalSelector, floor_geometry


POLICIES = ("local_geometry", "local_first_test_double")
NEAR_TIE = Decimal("0.01")


def intersects(left, right):
    return all(min(left[i + 1], right[i + 1]) - max(left[i], right[i]) > TOL for i in (0, 2))


def intact_deck(state, z, action=None):
    """Count whole unobstructed support faces, with positive headroom, at a given level.

    Faces are disjoint at a common height. This is geometric capacity, not a
    prediction that a particular visible box can be placed on any given face.
    """
    if z + TOL >= state["container"]["max_height_mm"]:
        return []
    placed = [(box, bounds(box)) for box in state["placed_objects"]]
    blocked = [rect for _, rect in placed if rect[5] > z + TOL and rect[4] <= z + TOL]
    if action is not None:
        blocked.append(bounds(action))
    return [
        box["object_id"] for box, rect in placed
        if box["stackable"] and abs(rect[5] - z) <= TOL
        and not any(intersects(rect, cover) for cover in blocked)
    ]


def structural_rank(row):
    features = row["features"]
    return (-features["geometry_score"], -features["com_margin_mm"], len(features["supported_by"]))


def layer_choice(state, criteria, original):
    """Replace only with a same-box, same-height candidate preserving more capacity."""
    start = criteria[original]
    z = start["pose"]["z_base_mm"]
    peers = [
        label for label, row in criteria.items()
        if row["pick_object"] == start["pick_object"] and row["pose"]["z_base_mm"] == z
    ]
    if len(peers) < 2:
        return original, False
    if z == 0:
        # On the floor retain the strict visible fit-set inclusion criterion.
        fits = {row["candidate_id"]: set(row["fit_ids"])
                for row in floor_geometry(state, criteria)["actions"] if row["status"] == "VALUE"}
        capacity = {label: len(fits[label]) for label in peers}
        improving = [
            label for label in peers
            if criteria[label]["pose"]["yaw_deg"] == start["pose"]["yaw_deg"]
            and fits[original] < fits[label]
        ]
    else:
        capacity = {label: len(intact_deck(state, z, criteria[label])) for label in peers}
        improving = [label for label in peers if capacity[label] > capacity[original]]
    if not improving:
        return original, False
    best = min(improving, key=lambda label: (-capacity[label], structural_rank(criteria[label]), label))
    return best, True


def near_tie_choice(criteria, original, probabilities):
    """Use archived decimal probabilities without renormalization or inference."""
    if probabilities.keys() != criteria.keys() or original not in criteria:
        raise ValueError("Archived probability domain does not match the candidate pool")
    decimal = {label: Decimal(str(value)) for label, value in probabilities.items()}
    if any(not value.is_finite() or not 0 <= value <= 1 for value in decimal.values()):
        raise ValueError("Invalid archived probability")
    top = max(decimal.values())
    if decimal[original] != top:
        raise ValueError("Archived native selection is not a probability maximum")
    tied = sorted(label for label, value in decimal.items() if top - value <= NEAR_TIE)
    best = min(tied, key=lambda label: (structural_rank(criteria[label]), label != original, label))
    return best, tied


class LayerSelector:
    """Apply the same public rule on each decision reached by a fixed local policy."""
    def __init__(self, policy, mode):
        self.base = local_policy(policy)
        self.mode = mode
        self.choices = {}
        self.counts = Counter()

    def select(self, context, *, decision_id):
        original = self.base.select(context, decision_id=decision_id)
        label = original.data["selected_display_id"]
        actual, triggered = label, False
        z = context.data["criteria"][label]["pose"]["z_base_mm"]
        if self.mode == "layer_deck" or (self.mode == "floor_only" and z == 0):
            actual, triggered = layer_choice(context.data["model_state"], context.data["criteria"], label)
        self.choices[decision_id] = {"reference": label, "selected": actual, "triggered": triggered}
        if triggered:
            self.counts["floor" if z == 0 else "elevated"] += 1
            return selector.result(context, status="selected", source="test_double", label=actual)
        return original


def local_policy(policy):
    if policy not in POLICIES:
        raise ValueError("Unknown local continuation policy")
    return LocalSelector("local_geometry_test_double" if policy == "local_geometry" else policy)

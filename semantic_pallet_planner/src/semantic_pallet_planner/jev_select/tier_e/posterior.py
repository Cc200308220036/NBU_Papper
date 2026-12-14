"""Public same-box floor projection and deterministic relation features."""
from copy import deepcopy
from decimal import Decimal

from ..contracts import JevSelectError

RELATIONS = ("floor_fit_deficit_vs_box_best", "is_floor_fit_dominated")


def aligned_floor_features(criteria):
    best = {}
    for row in criteria.values():
        if row["pose"]["z_base_mm"] == 0:
            box = row["pick_object"]
            fit = row["features"]["visible_buffer_floor_fit_count"]
            best[box] = max(fit, best.get(box, 0))
    aligned = deepcopy(criteria)
    for row in aligned.values():
        if row["pose"]["z_base_mm"] == 0:
            features = row["features"]
            deficit = best[row["pick_object"]] - features["visible_buffer_floor_fit_count"]
            features.update(zip(RELATIONS, (deficit, deficit > 0)))
    return aligned


def project_same_object(criteria, probabilities, original, gate_hit):
    """Use the native distribution and never leave the original box or floor."""
    if original not in criteria or probabilities.keys() != criteria.keys():
        raise JevSelectError("PROBABILITY_POOL_MISMATCH")
    if not gate_hit:
        return original
    start = criteria[original]
    if start["pose"]["z_base_mm"] != 0 or not start["features"]["is_floor_fit_dominated"]:
        return original
    alternatives = [label for label, row in criteria.items()
                    if row["pose"]["z_base_mm"] == 0 and row["pick_object"] == start["pick_object"]
                    and not row["features"]["is_floor_fit_dominated"]]

    def rank(label):
        features = criteria[label]["features"]
        return (-Decimal(str(probabilities[label])), -features["geometry_score"],
                features["min_wall_clearance_mm"], label)

    return min(alternatives, key=rank, default=original)

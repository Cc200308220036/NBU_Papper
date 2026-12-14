"""E4c scores only public root and sampled successor geometry."""
from semantic_pallet_planner.domain import restore_placed
from semantic_pallet_planner.evaluation.geometry_oracle import TOL

from e4b_lookahead import feasible_probes, leaf_criterion, root_case, shadow_case
from e4b_policy import Critic, ranked, stratified_roots
from e4b_space import Space

ONE = "M5e_v2_SupportRobust"
TWO = "M5f_v2_LookaheadRobust"
SUPPORT_TARGET = 0.90
MARGIN_TARGET = 0.20
RATIO_WEIGHT = 0.18
MARGIN_WEIGHT = 0.15
SUCCESSOR_WEIGHT = 0.12
SUCCESSOR_LIMIT = 0.04
COVERAGE_WEIGHT = 0.03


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


def probe_leaves(shadow, earlier, config):
    placed = restore_placed(shadow["placed_items"])
    space = Space(shadow["container"], shadow["placed_items"])
    by_key = {row["item_id"]: row for row in placed}
    result = {}
    attempts = 0
    for obj in shadow["available_items"]:
        key = obj["item_id"]
        candidates, tried = feasible_probes(shadow, placed, space, obj, earlier.get(key, ()), config)
        attempts += tried
        if candidates:
            result[key] = [
                leaf_criterion(candidate, by_key) | {"features": candidate["visible"]["support"]}
                for candidate in candidates
            ]
    return result, attempts


def evaluate_root(state, shadow, root, score, earlier, config):
    leaves, tried = probe_leaves(shadow, earlier, config)
    best = score
    if leaves:
        leaf_state = state | {
            "placed_objects": shadow["placed_items"],
            "available_objects": [o for o in state["available_objects"] if o["object_id"] != root["pick_object"]],
        }
        choices = [c for group in leaves.values() for c in group]
        critic = SupportCritic(leaf_state, dict(enumerate(choices)))
        best = max(critic.value(c) for c in choices)
    continuation = clip(SUCCESSOR_WEIGHT * (best - score), -SUCCESSOR_LIMIT, SUCCESSOR_LIMIT)
    coverage = len(leaves) / max(1, len(shadow["available_items"]))
    return score + continuation + COVERAGE_WEIGHT * coverage, {
        "attempts": tried, "feasible_by_box": {key: len(v) for key, v in leaves.items()},
    }


class Policy:
    def __init__(self, arm, config):
        if arm not in (ONE, TWO):
            raise ValueError(f"Unexpected E4c arm {arm}")
        self.arm = arm
        self.config = config
        self.audit = None

    def choose(self, state, criteria):
        critic = SupportCritic(state, criteria)
        scores = {label: critic.value(c) for label, c in criteria.items()}
        first = ranked(criteria, scores)[0]
        self.audit = {"root_pool": len(criteria), "one_step_label": first}
        if self.arm == ONE:
            return first
        groups = stratified_roots(criteria, scores)
        earlier = {key: [criteria[label]["pose"] for label in labels] for key, labels in groups.items()}
        case = root_case(state)
        config = self.config | {"container": case["container"]}
        values, probes = {}, {}
        for labels in groups.values():
            for label in labels:
                root = criteria[label]
                values[label], probes[label] = evaluate_root(
                    state, shadow_case(case, root), root, scores[label], earlier, config
                )
        self.audit.update(strata={k: len(v) for k, v in groups.items()}, probes=probes)
        return ranked({label: criteria[label] for label in values}, values)[0]

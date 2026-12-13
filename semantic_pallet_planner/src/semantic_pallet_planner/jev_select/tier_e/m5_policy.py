"""Frozen M5 v3 top-down ranking and two-step visible-buffer policy."""
from collections import defaultdict
from itertools import islice

from semantic_pallet_planner.domain import internal_item, restore_placed
from semantic_pallet_planner.evaluation.geometry_oracle import TOL, bounds, check_candidate
from semantic_pallet_planner.planner.constraints import evaluate_pose

from .m5_scoring import SupportCritic, clip, pose_rank
from .m5_shadow import POSES_PER_BOX, VALID_PER_BOX, leaf_criterion, proposals, root_case, shadow_case
from .m5_space import Space

ROOTS_PER_BOX = 2
SUCCESSOR_WEIGHT = 0.12
SUCCESSOR_LIMIT = 0.04
COVERAGE_WEIGHT = 0.03
ONE = "M5e_v3_TopDown"
TWO = "M5f_v3_LookaheadTopDown"


def overlap_area(candidate, placed):
    dx = min(candidate[1], placed[1]) - max(candidate[0], placed[0])
    dy = min(candidate[3], placed[3]) - max(candidate[2], placed[2])
    return max(0.0, dx) * max(0.0, dy)


def obstructs(candidate, placed):
    return placed[5] > candidate[4] + TOL and overlap_area(candidate, placed) > TOL


def blocked(candidate, placed):
    return any(obstructs(candidate, box) for box in placed)


def rank(criteria, scores, occluded):
    # An obstruction is a lexicographic penalty, stronger than any weighted
    # score or continuation adjustment. Every original candidate is retained.
    return sorted(scores, key=lambda label: (
        occluded[label], -scores[label], pose_rank(criteria[label]), label,
    ))


def strata(labels, criteria):
    groups = defaultdict(list)
    for label in labels:
        group = groups[criteria[label]["pick_object"]]
        if len(group) < ROOTS_PER_BOX:
            group.append(label)
    return dict(groups)


def probe_box(shadow, placed, space, obj, earlier, config):
    item = internal_item(obj)
    accepted, tried, occluded = [], 0, 0
    for pose in islice(proposals(space, placed, item, earlier), POSES_PER_BOX):
        tried += 1
        candidate, _ = evaluate_pose(item, placed, *pose, config)
        if candidate is None:
            continue
        visible = candidate["visible"]
        if blocked(bounds(visible), space.boxes):
            occluded += 1
            continue
        if check_candidate(shadow, shadow, visible):
            continue
        accepted.append(candidate)
        if len(accepted) == VALID_PER_BOX:
            break
    return accepted, tried, occluded


def probe_leaves(shadow, earlier, config):
    placed = restore_placed(shadow["placed_items"])
    space = Space(shadow["container"], shadow["placed_items"])
    by_key = {row["item_id"]: row for row in placed}
    leaves, tried, occluded = {}, 0, 0
    for obj in shadow["available_items"]:
        key = obj["item_id"]
        candidates, attempts, rejected = probe_box(shadow, placed, space, obj, earlier.get(key, ()), config)
        tried += attempts
        occluded += rejected
        if candidates:
            leaves[key] = [
                leaf_criterion(candidate, by_key) | {"features": candidate["visible"]["support"]}
                for candidate in candidates
            ]
    return leaves, tried, occluded


def evaluate_root(state, shadow, root, score, earlier, config):
    leaves, tried, occluded = probe_leaves(shadow, earlier, config)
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
        "attempts": tried, "occluded_probes": occluded,
        "feasible_by_box": {key: len(v) for key, v in leaves.items()},
    }


class M5Policy:
    """Choose a public display label. The caller owns monitoring and commit."""

    def __init__(self, arm, config):
        if arm not in (ONE, TWO):
            raise ValueError(f"Unexpected M5 v3 arm {arm}")
        self.arm = arm
        self.config = config
        self.audit = None

    def choose(self, state, criteria):
        critic = SupportCritic(state, criteria)
        occluded = {label: blocked(bounds(c), critic.space.boxes) for label, c in criteria.items()}
        scores = {label: critic.value(c) for label, c in criteria.items()}
        labels = rank(criteria, scores, occluded)
        self.audit = {"root_pool": len(criteria), "occluded_roots": sum(occluded.values()),
                      "one_step_label": labels[0]}
        selected = labels[0] if self.arm == ONE else self.lookahead(state, criteria, scores, occluded, labels)
        self.audit["selected_occluded"] = occluded[selected]
        return selected

    def lookahead(self, state, criteria, scores, occluded, labels):
        groups = self.root_groups(labels, criteria, occluded)
        earlier = {key: [criteria[label]["pose"] for label in group] for key, group in groups.items()}
        case = root_case(state)
        config = self.config | {"container": case["container"]}
        values, probes = {}, {}
        for group in groups.values():
            for label in group:
                root = criteria[label]
                values[label], probes[label] = evaluate_root(
                    state, shadow_case(case, root), root, scores[label], earlier, config
                )
        self.audit.update(strata={k: len(v) for k, v in groups.items()}, probes=probes)
        return rank(criteria, values, occluded)[0]

    def root_groups(self, labels, criteria, occluded):
        return strata(labels, criteria)

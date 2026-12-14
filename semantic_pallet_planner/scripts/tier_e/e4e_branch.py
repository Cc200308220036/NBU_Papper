"""Paired single-decision interventions with a common pure M5 continuation."""
from collections import defaultdict
from fractions import Fraction

from semantic_pallet_planner.jev_select.config import generator_config_for
from semantic_pallet_planner.jev_select.tier_e.m5_policy import M5Policy, ROOTS_PER_BOX, TWO, strata

from e4e_archive import ordinal, verify_binding
from e4e_data import require
from e4e_replay import PublicSelector, decisions, play, step_evidence

ARMS = ("native_argmax", "pure_m5f", "top2_m5f")
NATURAL = {"ALL_ITEMS_PLACED", "STOP_NO_PHYSICAL_CANDIDATE"}


class PriorPolicy(M5Policy):
    def __init__(self, config, probabilities):
        super().__init__(TWO, config)
        self.probabilities = probabilities
        self.fallbacks = {}

    def root_groups(self, labels, criteria, occluded):
        full = defaultdict(list)
        for label in labels:
            full[criteria[label]["pick_object"]].append(label)
        groups = strata(labels, criteria)
        self.fallbacks = {}
        for box, roots in full.items():
            if any(label not in self.probabilities for label in roots):
                self.fallbacks[box] = "MISSING_PRIOR"
                continue
            top = set(sorted(roots, key=lambda label: (-self.probabilities[label], label))[:ROOTS_PER_BOX])
            ranked = [label for label in roots if label in top]
            if any(not occluded[label] for label in roots) and all(occluded[label] for label in ranked):
                self.fallbacks[box] = "PRESERVE_CLEAR_ROOT"
                continue
            groups[box] = ranked
        return groups


class PrefixCaptured(Exception):
    pass


class BranchAudit:
    def __init__(self, task, config):
        self.task = task
        self.config = config
        self.generator = generator_config_for(config)
        self.targets = {}
        self.outcomes = {}

    def run(self, receipt, label=None):
        pure = M5Policy(TWO, self.generator)
        target = receipt.binding.ordinal

        def choose(context, decision_id):
            index = ordinal(decision_id)
            if index == target:
                return label, None
            if index > target:
                return pure.choose(context.data["model_state"], context.data["criteria"]), None
            if index in receipt.prefix:
                return receipt.prefix[index].label, None
            # E3i/E3k starts and E3m/E3o initialization followed E3h local-first.
            return min(context.data["criteria"]), None

        def inspect(phase, event):
            if phase != "decision_ready":
                return
            index = ordinal(event["decision_id"])
            if index in receipt.prefix:
                verify_binding(receipt.prefix[index], event)
            if index == target:
                verify_binding(receipt, event)
                if label is None:
                    self.targets[self.prefix_key(receipt)] = event
                    raise PrefixCaptured()

        return play(self.task, self.config, PublicSelector(choose), hook=inspect)

    @staticmethod
    def prefix_key(receipt):
        return receipt.binding, tuple((index, step.label) for index, step in receipt.prefix.items())

    def target(self, receipt):
        key = self.prefix_key(receipt)
        if key not in self.targets:
            try:
                self.run(receipt)
            except PrefixCaptured:
                pass
        require(key in self.targets, f"Archived prefix not reached: {receipt.slot}")
        event = self.targets[key]
        verify_binding(receipt, event)
        return event["context"]

    def outcome(self, receipt, label):
        key = receipt.binding, label
        if key not in self.outcomes:
            result = self.run(receipt, label)
            tail = [step_evidence(event) for event in decisions(result)
                    if ordinal(event["decision_id"]) >= receipt.binding.ordinal]
            require(tail and tail[0]["label"] == label, f"Root intervention not applied: {receipt.slot}")
            self.outcomes[key] = {"label": label, "placed_items": len(result["final_state"]["placed_items"]),
                                  "stop": result["checkpoint"]["reason"], "steps_from_fork": tail}
        return self.outcomes[key]

    def compare(self, receipt):
        row = receipt.row()
        if receipt.status != "selected":
            return row
        context = self.target(receipt)
        state, criteria = context["model_state"], context["criteria"]
        pure = M5Policy(TWO, self.generator)
        hybrid = PriorPolicy(self.generator, receipt.probabilities)
        labels = (receipt.label, pure.choose(state, criteria), hybrid.choose(state, criteria))
        row["arms"] = {arm: self.outcome(receipt, label) for arm, label in zip(ARMS, labels, strict=True)}
        row["prior_fallbacks"] = hybrid.fallbacks
        return row


def wtl(values):
    return dict(wins=sum(v > 0 for v in values), ties=sum(v == 0 for v in values), losses=sum(v < 0 for v in values))


def contrast(rows, cids, treatment, control):
    groups = defaultdict(list)
    examples = []
    harms = []
    deltas = []
    for row in rows:
        if "arms" not in row:
            continue
        a, b = (row["arms"][arm] for arm in (treatment, control))
        delta = a["placed_items"] - b["placed_items"]
        unsafe = a["stop"] not in NATURAL and (a["stop"] != b["stop"] or delta < 0)
        groups[(row["cid"], row["state"])].append(delta)
        deltas.append(delta)
        if delta:
            examples.append({"slot": row["slot"], "cid": row["cid"], "delta": delta,
                             "treatment_stop": a["stop"], "control_stop": b["stop"]})
        if unsafe:
            harms.append(row["slot"])
    by_order = defaultdict(list)
    state_deltas = {key: Fraction(sum(v), len(v)) for key, v in groups.items()}
    for (cid, _), delta in state_deltas.items():
        by_order[cid].append(delta)
    order_means = {cid: sum(values) / len(values) for cid, values in by_order.items()}
    return {
        "response_slots": wtl(deltas) | {"n": len(deltas), "net_pieces": sum(deltas)},
        "unique_states": wtl(state_deltas.values()) | {"n": len(state_deltas)},
        "orders": wtl(order_means.values()) | {"comparable": len(order_means), "planned": len(cids),
                                                "sum_of_order_means": float(sum(order_means.values()))},
        "by_order": {cid: {"states": len(by_order[cid]), "mean_delta": float(order_means[cid])
                          if cid in order_means else None} for cid in cids},
        "state_means": [{"cid": cid, "state": state, "mean_delta": float(delta)}
                        for (cid, state), delta in state_deltas.items()],
        "new_or_worse_abnormal_stop_slots": harms,
        "nonzero_examples": examples,
    }


def summarize(rows, cids):
    contrasts = {f"{a}_vs_{b}": contrast(rows, cids, a, b) for a, b in (
        ("pure_m5f", "native_argmax"), ("top2_m5f", "native_argmax"), ("top2_m5f", "pure_m5f"),
    )}
    primary = contrasts["top2_m5f_vs_pure_m5f"]
    orders = primary["orders"]
    go = (orders["wins"] >= 2 and orders["wins"] > orders["losses"] and
          orders["sum_of_order_means"] > 0 and not primary["new_or_worse_abnormal_stop_slots"])
    return {"recommendation": "GO" if go else "NO_GO", "contrasts": contrasts}

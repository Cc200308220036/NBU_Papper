"""Public retrieval, compact wire and recovery-aware E5c continuation selectors."""
from copy import deepcopy
from decimal import ROUND_CEILING

from semantic_pallet_planner.jev_select.config import generator_config_for
from semantic_pallet_planner.jev_select.contracts import canonical, digest
from semantic_pallet_planner.jev_select.ebank.atoms import PublicAtoms
from semantic_pallet_planner.jev_select.ebank.calibration_v4 import choose_v4
from semantic_pallet_planner.jev_select.ebank.calibrator import public_binding, uniform
from semantic_pallet_planner.jev_select.ebank.retrieval import retrieve, semantic_memories
from semantic_pallet_planner.jev_select.selector import SelectionResult, parse_response, result
from semantic_pallet_planner.jev_select.tier_e import (
    COMPACT_ANCESTORS, audit_request_body_zero_leakage, render_wire_request,
)
from semantic_pallet_planner.jev_select.tier_e.m5_policy import M5Policy
from semantic_pallet_planner.jev_select.tier_p.runner import BoundWire, record_exact
from semantic_pallet_planner.jev_select.tier_p.wire import CAP, INPUT_FACTOR, OUTPUT_RESERVE, labels

from e5c3_config import M3, M4, M5F, REMOTE, TAU_EXP, UNIFORM, need
from e5c3_report import read_usage


def wire_request(context, arm, cards, generator, source, max_bytes):
    data = context.data
    native = data["request_body"]
    need(arm in REMOTE and native["state"]["memories"] == [], "E5C3_NATIVE_WIRE_CHANGED")
    state, criteria = data["model_state"], data["criteria"]
    need(criteria == labels(native), "E5C3_PUBLIC_CRITERIA_MISMATCH")
    hits = retrieve(cards, PublicAtoms(state, criteria, generator), source) if arm == M3 else []
    top = sorted(hits, key=lambda hit: (-hit[1], hit[0]["card_id"]))[:3]
    body = deepcopy(native)
    body["state"]["memories"] = semantic_memories(top)
    wire = render_wire_request(body, COMPACT_ANCESTORS)
    reference = render_wire_request(native, COMPACT_ANCESTORS)
    checks = audit_request_body_zero_leakage(wire, expected_criteria_labels=list(labels(native)),
                                            reference_no_memory_body=reference, max_request_bytes=max_bytes)
    need(tuple(labels(wire)) == tuple(labels(native)), "E5C3_LABEL_ORDER_CHANGED")
    size = len(canonical(wire).encode("utf-8"))
    tokens = int((size * INPUT_FACTOR).to_integral_value(rounding=ROUND_CEILING)) + OUTPUT_RESERVE
    return wire, {"format": COMPACT_ANCESTORS, "checks": checks["checks"], "bytes": size,
                  "joint_token_estimate": tokens, "wire_digest": digest(wire),
                  "public_binding": public_binding(context),
                  "text_card_ids": [card["card_id"] for card, _ in top]}


def stable_audit(audit):
    return {key: value for key, value in audit.items() if key != "elapsed_ms"}


class RemotePolicy:
    def __init__(self, config, slot, cards, source, ledger, transport, root, *, check_wire=None):
        self.config, self.slot, self.cards, self.source = config, slot, cards, source
        self.ledger, self.transport, self.root = ledger, transport, root
        self.generator = generator_config_for(config)
        self.check_wire = check_wire

    def select(self, context, *, decision_id):
        arm = self.slot["arm"]
        wire, audit = wire_request(context, arm, self.cards, self.generator, self.source,
                                   self.config["max_request_bytes"])
        if self.check_wire is not None:
            self.check_wire(wire)
        record_exact(self.root / "wire" / f"{decision_id}.json", {"wire": wire, "audit": audit})
        need(audit["joint_token_estimate"] <= CAP, "E5C3_ESTIMATED_CONTEXT_EXCEEDED")
        attempt = self.ledger.request(context, self.slot["id"], decision_id, BoundWire(self.transport, wire))
        if attempt["selection"] is not None:
            return SelectionResult.from_dict(attempt["selection"])
        usage = read_usage(attempt)
        if usage is not None and sum(usage.values()) > CAP:
            chosen = result(context, status="invalid_response", source=attempt["origin"], attempt=attempt,
                            error="E5C3_MEASURED_CONTEXT_EXCEEDED")
        else:
            chosen = parse_response(context, attempt, self.config)
        if chosen.data["status"] == "selected":
            chosen = self.finish(context, attempt, chosen, decision_id)
        self.ledger.save_selection(attempt, chosen)
        return chosen

    def finish(self, context, attempt, chosen, decision_id):
        data = chosen.data
        usage = data["usage"]
        if attempt["transport"]["http_status"] != 200 or usage is None or sum(usage.values()) > CAP:
            error = ("E5C3_NON_200" if attempt["transport"]["http_status"] != 200 else
                     "E5C3_USAGE_MISSING" if usage is None else "E5C3_MEASURED_CONTEXT_EXCEEDED")
            return result(context, status="invalid_response", source=attempt["origin"], attempt=attempt, error=error)
        if self.slot["arm"] != M4:
            return chosen
        # Jev's documented response uses probabilities that may be rounded; the
        # public parser already validated the same two-decimal interval contract.
        label, audit = choose_v4(context, self.cards, self.generator, self.source, data["selected_display_id"],
                                 data["probabilities"], tau=TAU_EXP, archived=True)
        record_exact(self.root / "posterior" / f"{decision_id}.json",
                     stable_audit(audit) | {"prior_attempt": attempt["attempt_id"],
                                            "public_binding": public_binding(context)})
        return SelectionResult.from_dict(data | {"selected_display_id": label,
                                                  "selected_candidate_id": context.data["display_mapping"][label]["candidate_id"]})


class LocalPolicy:
    def __init__(self, arm, config, cards, source, root):
        need(arm in {M5F, UNIFORM}, "E5C3_LOCAL_ARM_CHANGED")
        self.arm, self.cards, self.source, self.root = arm, cards, source, root
        self.generator = generator_config_for(config)
        self.m5 = M5Policy(M5F, self.generator) if arm == M5F else None

    def select(self, context, *, decision_id):
        criteria = context.data["criteria"]
        if self.m5:
            label = self.m5.choose(context.data["model_state"], criteria)
        else:
            native, prior = uniform(criteria)
            label, audit = choose_v4(context, self.cards, self.generator, self.source, native, prior, tau=TAU_EXP)
            record_exact(self.root / "posterior" / f"{decision_id}.json",
                         stable_audit(audit) | {"public_binding": public_binding(context)})
        return result(context, status="selected", source="test_double", label=label)

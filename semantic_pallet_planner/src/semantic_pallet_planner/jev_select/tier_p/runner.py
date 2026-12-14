"""Tier-P selector, durable request/selection binding, and public episode adapter."""
from collections import Counter
from pathlib import Path

from .. import episode, packaging_remote
from ..contracts import canonical, digest
from ..ledger import exclusive, read, write
from ..selector import SelectionResult, parse_response, result
from ..tier_e import LocalBaselineSelector
from ..tier_e.posterior import project_same_object
from ..transport import JevTransport, outcome, strict_json, validate_transport
from .manifest import require
from .wire import CAP, LOCAL, M4, REMOTE, labels, wire_request

NATURAL = frozenset({"ALL_ITEMS_PLACED", "STOP_NO_PHYSICAL_CANDIDATE", "PREDICTED_STATIC_INSTABILITY",
                     "STABILITY_UNASSESSABLE"})
TECHNICAL_FIRST = frozenset({"ALL_ITEMS_PLACED", "STOP_NO_PHYSICAL_CANDIDATE"})


class DryTransport:
    """Synthetic one-hot response with no HTTP or live usage fields."""
    origin = "test_double"

    def __init__(self):
        self.calls = 0

    def complete(self, body):
        self.calls += 1
        criteria = labels(body)
        choice = min(criteria)
        answer = {"type": "choice", "choice": choice, "probabilities": {key: int(key == choice) for key in criteria},
                  "confidence": 1}
        return outcome("OK", canonical({"model": body["model"], "answers": {"next_action": answer}}).encode(),
                       http_status=200)


class BoundWire:
    def __init__(self, transport, wire):
        self.origin = transport.origin
        self.transport, self.wire = transport, wire

    def complete(self, _native):
        return self.transport.complete(self.wire)


def record_exact(path, value):
    if path.is_file():
        require(read(path) == value, "TIER_P_DURABLE_BINDING_CHANGED")
    else:
        write(path, value)


class TierPSelector:
    def __init__(self, config, slot, ledger, transport, gate, excluded_sources, receipt_root):
        self.config, self.slot, self.ledger, self.transport = config, slot, ledger, transport
        self.gate, self.excluded_sources, self.receipt_root = gate, excluded_sources, receipt_root

    def select(self, context, *, decision_id):
        native = context.data["request_body"]
        wire, audit, aligned = wire_request(native, self.slot["arm"], self.gate, self.excluded_sources)
        path = self.receipt_root / f"{decision_id}.json"
        record_exact(path, {"wire": wire, "audit": audit, "native_digest": digest(native)})
        require(audit["eligible"], "TIER_P_CONTEXT_BUDGET_EXCEEDED")
        attempt = self.ledger.request(context, self.slot["id"], decision_id, BoundWire(self.transport, wire))
        if attempt["selection"] is not None:
            return SelectionResult.from_dict(attempt["selection"])
        selected = parse_response(context, attempt, self.config)
        if selected.data["status"] == "selected":
            selected = self.finish_selection(context, attempt, selected, audit, aligned)
        self.ledger.save_selection(attempt, selected)
        return selected

    def finish_selection(self, context, attempt, selected, audit, aligned):
        usage = selected.data["usage"]
        if self.transport.origin == "jev" and (usage is None or sum(usage.values()) > CAP):
            error = "TIER_P_USAGE_MISSING" if usage is None else "TIER_P_MEASURED_CONTEXT_EXCEEDED"
            return result(context, status="invalid_response", source=attempt["origin"], attempt=attempt, error=error)
        if self.slot["arm"] != M4 or not audit["gate_hit"]:
            return selected
        current = selected.data
        target = project_same_object(aligned, current["probabilities"], current["selected_display_id"], True)
        if target == current["selected_display_id"]:
            return selected
        return SelectionResult.from_dict(current | {"selected_display_id": target,
                                                      "selected_candidate_id": context.data["display_mapping"][target]["candidate_id"]})


def configuration(task, identity):
    cfg = packaging_remote.load_remote_config(data_identity=identity, task_digest=digest(task), enabled=True)
    require(cfg["per_object_top_k"] == 16 and cfg["stability_monitor"]["algorithm"] == "pct_contact_network_v2"
            and cfg["model"] == "jev-1.14.0" and cfg["max_retries"] == 0, "TIER_P_RUNTIME_PROTOCOL_CHANGED")
    return cfg


def live_transport(config):
    return JevTransport(config, redact_response_credentials=True, capture_http_error_body=True)


def actual_projections(slot, ledger):
    if slot["arm"] != M4:
        return 0
    count = 0
    for row in ledger._load()["requests"]:
        chosen = row["selection"]
        if row["job_id"] != slot["id"] or not chosen or chosen["status"] != "selected":
            continue
        answer = strict_json(validate_transport(row["transport"]))["answers"]["next_action"]["choice"]
        count += answer != chosen["selected_display_id"]
    return count


def summarize_run(run, slot, task, receipt_root, ledger):
    events = [event for event in run["events"] if event.get("decision_id")]
    placed = run["final_state"]["placed_items"]
    monitor = Counter(event["monitor"]["status"] for event in events if event.get("monitor"))
    geometry = run["summary"]
    receipts = [read(path) for path in sorted(receipt_root.glob("*.json"))] if receipt_root.is_dir() else []
    input_tokens = [event["selection"]["usage"]["input_tokens"] for event in events
                    if event.get("selection") and event["selection"].get("usage")
                    and event["selection"].get("network_attempted") is True]
    height = geometry["max_height_mm"]
    envelope_utilization = None
    if placed and height:
        sides = []
        for axis, index in (("x_mm", 0), ("y_mm", 1)):
            sides.append(max(box["pose"][axis] + box["oriented_size_mm"][index] / 2 for box in placed)
                         - min(box["pose"][axis] - box["oriented_size_mm"][index] / 2 for box in placed))
        volume = sum(box["oriented_size_mm"][0] * box["oriented_size_mm"][1] * box["oriented_size_mm"][2] for box in placed)
        envelope_utilization = volume / (sides[0] * sides[1] * height)
    return slot | {"planned_items": len(task["items"]), "placed_items": geometry["placed_items"],
                   "placed_item_ratio": geometry["placed_item_ratio"], "max_height_mm": height,
                   "envelope_utilization": envelope_utilization, "termination": run["checkpoint"]["reason"],
                   "v2": dict(monitor), "decision_steps": len(events), "choice_steps": len(receipts),
                   "gate_hits": sum(row["audit"]["gate_hit"] for row in receipts),
                   "projections": actual_projections(slot, ledger),
                   "observed_input_tokens": input_tokens}


def run_slot(root: Path, slot, task, identity, gate, source_tags, ledger, transport=None, *, hook=None):
    """Route both local and remote arms through the original monitored episode."""
    config = configuration(task, identity)
    require(slot["arm"] in LOCAL + REMOTE and task["task_id"].endswith(slot["component"]), "TIER_P_SLOT_TASK_MISMATCH")
    root.mkdir(parents=True, exist_ok=True)
    path = root / "checkpoint.json"
    wire_root = root / "wire"
    if slot["arm"] in LOCAL:
        require(transport is None, "TIER_P_LOCAL_HAS_TRANSPORT")
        policy = LocalBaselineSelector(slot["arm"])
    else:
        require(transport is not None, "TIER_P_REMOTE_MISSING_TRANSPORT")
        policy = TierPSelector(config, slot, ledger, transport, gate, source_tags, wire_root)
    with exclusive(root):
        record_exact(root / "binding.json", {"slot": slot, "task_digest": digest(task), "config_digest": digest(config),
                                             "gate_digest": digest(gate.cards), "source_tags": sorted(source_tags)})
        checkpoint = read(path) if path.is_file() else None
        run = episode.run_episode(task, policy, config, job_id=slot["id"], method="jev_no_memory",
                                  resume=checkpoint, on_checkpoint=lambda cp: write(path, cp), hook=hook)
        require(run["checkpoint"]["phase"] == "TERMINATED", "TIER_P_SLOT_NOT_TERMINATED")
        row = summarize_run(run, slot, task, wire_root, ledger)
        record_exact(root / "outcome.json", row)
        return row

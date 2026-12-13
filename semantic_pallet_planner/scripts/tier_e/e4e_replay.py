"""Run the original monitored episode and record frozen comparison evidence."""
from decimal import ROUND_CEILING

from semantic_pallet_planner.jev_select import episode, selector
from semantic_pallet_planner.jev_select.contracts import canonical, digest
from semantic_pallet_planner.jev_select.tier_e import (
    COMPACT_ANCESTORS, audit_request_body_zero_leakage, render_wire_request,
)
from semantic_pallet_planner.jev_select.tier_p.wire import CAP, INPUT_FACTOR, OUTPUT_RESERVE

from e4e_data import require

RAW_CAP = 96_000


class PublicSelector:
    def __init__(self, choose):
        self.choose = choose
        self.audits = {}

    def select(self, context, *, decision_id):
        label, audit = self.choose(context, decision_id)
        if audit is not None:
            self.audits[decision_id] = audit
        return selector.result(context, status="selected", source="test_double", label=label)


def policy_adapter(policy):
    def choose(context, decision_id):
        label = policy.choose(context.data["model_state"], context.data["criteria"])
        return label, policy.audit
    return PublicSelector(choose)


def play(task, config, choice, hook=None):
    result = episode.run_episode(task, choice, config, job_id=task["task_id"],
                                 method="local_geometry_test_double", hook=hook)
    require(result["checkpoint"]["phase"] == "TERMINATED", "Episode did not terminate")
    return result


def decisions(result):
    return [event for event in result["events"] if event.get("decision_id")]


def step_evidence(event):
    monitor, selected = event["monitor"], event["selection"]
    if selected:
        require(monitor and monitor["status"] in ("STABLE", "UNSTABLE", "UNASSESSABLE", "ERROR")
                and not selected.get("network_attempted"), "Invalid offline monitoring")
        if monitor["status"] != "STABLE":
            require(event["action"] is None and event["before"] == event["after"],
                    "Monitor refusal committed a placement")
    return {
        "route": event["route"], "label": selected["selected_display_id"] if selected else None,
        "pool_digest": (event["bundle"] or {}).get("selectable_digest"),
        "monitor": monitor["status"] if monitor else None,
        "committed": event["action"] is not None, "error": event["error"],
    }


def compare_e4d(result, audits, saved):
    observed = decisions(result)
    require(len(result["final_state"]["placed_items"]) == saved["placed_items"]
            and result["checkpoint"]["reason"] == saved["stop"]
            and len(observed) == len(saved["steps"]), "E4d endpoint or decision count differs")
    steps = []
    for event, reference_step in zip(observed, saved["steps"], strict=True):
        step = step_evidence(event)
        require(canonical(step) == canonical({key: reference_step[key] for key in step}),
                f"E4d step mismatch: {event['decision_id']}")
        audit = audits.get(event["decision_id"])
        require(canonical(audit) == canonical(reference_step["selection_audit"]),
                f"E4d policy audit mismatch: {event['decision_id']}")
        steps.append(step | {"decision_id": event["decision_id"], "selection_audit_digest": digest(audit)})
    return {"cid": saved["cid"], "arm": saved["arm"], "band": saved["band"],
            "planned_items": saved["planned_items"], "placed_items": saved["placed_items"],
            "stop": saved["stop"], "steps": steps, "archive_equal": True}


def measure_body(body):
    if body is None:
        return {"raw_bytes": None, "compact_bytes": None, "joint_estimate": None}
    compact = render_wire_request(body, COMPACT_ANCESTORS)
    labels = list(body["questions"]["next_action"]["criteria"])
    require(labels == list(compact["questions"]["next_action"]["criteria"]), "Compact labels changed")
    require(body["state"]["memories"] == [], "Unexpected memory in no-memory audit")
    for payload in (body, compact):
        audit_request_body_zero_leakage(payload, expected_criteria_labels=labels, reference_no_memory_body=payload)
    size = len(canonical(compact).encode("utf-8"))
    estimate = int((size * INPUT_FACTOR).to_integral_value(rounding=ROUND_CEILING))
    return {"raw_bytes": len(canonical(body).encode("utf-8")), "compact_bytes": size,
            "joint_estimate": estimate + OUTPUT_RESERVE}


def audit_wire(result):
    steps = [{"decision_id": e["decision_id"], "route": e["route"],
              "placed_before": len(e["before"]["placed_items"]),
              **measure_body(e["context"]["request_body"])} for e in decisions(result)]
    measured = [step for step in steps if step["raw_bytes"] is not None]
    raw = max(measured, key=lambda step: step["raw_bytes"], default=None)
    joint = max(measured, key=lambda step: step["joint_estimate"], default=None)
    return {"steps": steps, "choice_requests": len(measured), "peak_raw": raw, "peak_joint": joint,
            "raw_over": sum(step["raw_bytes"] > RAW_CAP for step in measured),
            "joint_over": sum(step["joint_estimate"] > CAP for step in measured)}

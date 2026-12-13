"""Replay the six archived Pool-2 stops and measure the wire copy locally."""
import json
from pathlib import Path

from semantic_pallet_planner.jev_select import episode, selector
from semantic_pallet_planner.jev_select.candidates import CandidateProvider, PublicBusinessGuard, decision_route
from semantic_pallet_planner.jev_select.config import generator_config_for
from semantic_pallet_planner.jev_select.contracts import canonical, digest
from semantic_pallet_planner.jev_select.packaging_runtime import public_facts, request_rules
from semantic_pallet_planner.jev_select.tier_e import COMPACT_ANCESTORS, file_sha256, render_wire_request
from semantic_pallet_planner.o4.extensions.e2.protocol import observation

from e4b_data import require
from e4c_policy import MARGIN_TARGET, SUPPORT_TARGET, margin_fraction

ARCHIVE = Path("semantic_pallet_planner/outputs/EXP_TIER_E_20261213_E4B_M5_DECOUPLED_CRITIC_OFFLINE/metrics.json")
ARCHIVE_SHA = "3df47cfc394d537c3f763c78082135f0e442b1fa9ced1036a2e90bf784e0aecb"
SIZE_STOP = "packaging_runtime_request_too_large"
MONITOR_STOP = "STABILITY_UNASSESSABLE"


def audit_targets(repo, config):
    path = repo / ARCHIVE
    require(file_sha256(path) == ARCHIVE_SHA, "E4b archive changed")
    metrics = json.loads(path.read_text(encoding="utf-8"))
    require(metrics["config"] == config, "E4b and baseline inputs differ")
    rows = [r for r in metrics["rows"] if r["stop"] in (SIZE_STOP, MONITOR_STOP)]
    require(sum(r["stop"] == MONITOR_STOP for r in rows) == 5, "Expected five E4b monitor stops")
    large = [r for r in rows if r["stop"] == SIZE_STOP]
    require(len(large) == 1 and large[0]["cid"] == "00103924"
            and large[0]["arm"] == "M5e_Decoupled_SpaceLoad_1Step"
            and large[0]["placed_items"] == 16, "Archived byte stop changed")
    return rows


class RecordedActions:
    def __init__(self, steps):
        self.steps = [step for step in steps if step["route"] == "CHOICE_REQUIRED"]

    def select(self, context, *, decision_id):
        expected = self.steps.pop(0)
        require(context.data["local_binding"]["selectable_digest"] == expected["pool_digest"],
                "Replay candidate pool differs before archived choice")
        return selector.result(context, status="selected", source="test_double", label=expected["label"])


def replay_target(task, config, row):
    actor = RecordedActions(row["steps"])
    result = episode.run_episode(task, actor, config, job_id=task["task_id"], method="local_geometry_test_double")
    events = [event for event in result["events"] if event.get("decision_id")]
    require(not actor.steps and len(events) == len(row["steps"])
            and result["checkpoint"]["reason"] == row["stop"]
            and len(result["final_state"]["placed_items"]) == row["placed_items"],
            "Archived stop could not be reproduced")
    for event, saved in zip(events, row["steps"]):
        actual = {
            "route": event["route"],
            "label": (event["selection"] or {}).get("selected_display_id"),
            "pool_digest": (event["bundle"] or {}).get("selectable_digest"),
            "monitor": (event["monitor"] or {}).get("status"),
            "committed": event["action"] is not None,
            "error": event["error"],
        }
        require(all(actual[k] == saved[k] for k in actual), "Archived step identity differs")
    return events[-1]


def support_audit(row, event):
    selected = event["selection"]["selected_display_id"]
    candidates = {}
    for label, criterion in event["context"]["criteria"].items():
        f = criterion["features"]
        candidates[label] = {
            "pick_object": criterion["pick_object"], "support_ratio": f["support_ratio"],
            "com_margin_mm": f["com_margin_mm"], "support_box_count": len(f["supported_by"]),
            "z_base_mm": criterion["pose"]["z_base_mm"], "margin_fraction": margin_fraction(criterion),
        }
    chosen = candidates[selected]
    return {
        "cid": row["cid"], "arm": row["arm"], "step": len(row["steps"]),
        "decision_id": event["decision_id"], "selected": selected,
        "pool_digest": event["bundle"]["selectable_digest"], "candidates": candidates,
        "low_support": chosen["support_ratio"] < SUPPORT_TARGET,
        "low_margin": chosen["margin_fraction"] < MARGIN_TARGET,
        "monitor_reason": event["monitor"]["result"]["reason_code"],
    }


def canonical_bytes(body):
    return len(canonical(body).encode("utf-8"))


def measure(body, limit):
    compact = render_wire_request(body, COMPACT_ANCESTORS)
    criteria = body["questions"]["next_action"]["criteria"]
    require(set(criteria) == set(compact["questions"]["next_action"]["criteria"]), "Compact labels changed")
    all_bytes = canonical_bytes(body)
    compact_bytes = canonical_bytes(compact)
    # Remove the entire field to count its key, delimiters and value in situ.
    stripped = body | {"questions": {"next_action": body["questions"]["next_action"] | {
        "criteria": {label: {k: v for k, v in row.items() if k != "load_changes"}
                     for label, row in criteria.items()}
    }}}
    load_bytes = all_bytes - canonical_bytes(stripped)
    return {
        "raw_bytes": all_bytes, "load_changes_bytes": load_bytes,
        "load_changes_fraction": load_bytes / all_bytes, "compact_bytes": compact_bytes,
        "limit_bytes": limit, "compact_mode": COMPACT_ANCESTORS,
        "raw_digest": digest(body), "compact_digest": digest(compact), "candidates": len(criteria),
        "raw_headroom_bytes": limit - all_bytes, "compact_headroom_bytes": limit - compact_bytes,
    }


def byte_audit(row, event, task, config):
    # The builder rejected the body before producing a context. Rebuild the
    # exact choice body through the same observation, guard and public projector.
    state = event["before"]
    req = observation(state, task["instruction_text"], task["regions"])
    guard = PublicBusinessGuard()
    policy = guard.resolve(req)
    bundle = CandidateProvider().build(state, req, generator_config_for(config), config=config)
    bundle = guard.filter(req, policy, bundle, config)
    require(decision_route(bundle) == "CHOICE_REQUIRED" and event["context"] is None,
            "Expected a body rejected before choice")
    _, model_state, criteria, _, _ = public_facts(config, req, bundle, policy)
    body = {"model": config["model"], "state": model_state, "questions": {"next_action": {
        "type": "choice", "instructions": request_rules(config)[0], "criteria": criteria,
    }}}
    result = measure(body, config["max_request_bytes"])
    require(result["limit_bytes"] == 96000 and result["raw_headroom_bytes"] < 0,
            "Rebuilt request did not exceed the frozen limit")
    return result | {"cid": row["cid"], "arm": row["arm"], "step": len(row["steps"]),
                     "decision_id": event["decision_id"], "placed_items": row["placed_items"],
                     "pool_digest": bundle.data["selectable_digest"]}

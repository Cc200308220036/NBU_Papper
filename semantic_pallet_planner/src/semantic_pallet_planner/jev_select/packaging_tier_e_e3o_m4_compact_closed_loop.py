"""E3o compact-wire closed-loop pair (M0 vs M4) with Repeat 1 stop-loss gate and real tokenization calibration.

Strictly preserves:
  - Pool 1 permanently frozen & zero touch (allowlist Pool 2 component 00100555/D0002 only).
  - Historical E3m archive untouched & separate (no mixing with E3m).
  - Both arms freeze identical `compact_ancestors_v1` wire encoding (0 extra prompt tokens at same state)
    and `capture_http_error_body=True`, `max_retries=0`, hard cap `max_sends=44`.
  - Gate-1 (0.00), Gate-2 (0.86 strict cross-source), and M4 `same_object_id` stratum-preserving projection
    always evaluate on the ORIGINAL full-precision local context, never the rounded wire copy.
  - Post-selection `pct_contact_network_v2` stability monitor runs independently on every selected action;
    UNSTABLE / UNASSESSABLE / ERROR stop immediately without committing.
"""
from __future__ import annotations

import argparse
from collections import Counter
from decimal import Decimal, ROUND_CEILING
from functools import partial
from pathlib import Path
import platform
import subprocess
from typing import Any
from unittest.mock import patch

from . import episode
from . import packaging_tier_e_e3m_m4_closed_loop as closed
from . import packaging_tier_e_request_view as view
from . import selector
from .contracts import canonical, digest
from .transport import outcome

e3, pool, holdout, step = closed.e3, closed.pool, closed.holdout, closed.step
memory, probe, diag = closed.memory, closed.probe, closed.diag
ablation = closed.ablation
read, require = closed.read, closed.require

BASE = "f22f82cb66bb5cbffb3a69990bae120490b0e28e"
LIVE = diag.OUTPUTS / "EXP_TIER_E_20261211_E3O_M4_COMPACT_CLOSED_LOOP_LIVE"
DEV = closed.DEV
TASK = closed.TASK
START = closed.START
M0_NATIVE_REQUEST_DIGEST = closed.M0_REQUEST_DIGEST
M0, M4 = closed.M0, closed.M4
REQUEST_FORMAT = view.ANCESTORS
CAPTURE_HTTP_ERROR_BODY = True
MAX_SENDS = 44
REPEATS = 2
REFUSALS = closed.REFUSALS
NONTECHNICAL_STOPS = closed.NONTECHNICAL_STOPS

# E3n offline calibration & reference compact byte peaks (Pool 1 unread; Pool 2 / E3m reference only)
E3N_PROXY_TOK_PER_BYTE_STR = "0.6731039104383475244402396720"
E3N_PROXY_TOK_PER_BYTE_DISPLAY = "0.673104"
E3N_PROXY_FACTOR = Decimal(E3N_PROXY_TOK_PER_BYTE_STR)
E3N_POOL2_COMPACT_PEAK_BYTES = 32819
E3N_POOL2_COMPACT_PEAK_SLOT = "E3H_DEV_00100659_D0019"
E3N_E3M_COMPACT_PEAK_BYTES = 35386
E3N_E3M_COMPACT_PEAK_SLOT = "E3M_R02__M4_StratumProj_SameObj_D0004"
CONTEXT_LIMIT_32K = 32000
CONTEXT_LIMIT_32K_BIN = 32768
CONTEXT_TARGET_24K = 24000
HEADROOM_SAFETY_MARGIN = Decimal("1.10")

RULE = (
    "沿用 E3m 预注册判据并附 Repeat 1 止损闸门：先完成 Repeat 1（M0 + M4），"
    "若 Repeat 1 出现任何非 200 HTTP/解析/未知发送错误、M4 相对 M0 退化或新增监测停单，"
    "立即止损停批（Repeat 2 记 NOT_RUN）。GO_PREPARE_TIER_P 要求两组均跑至订单终点，"
    "至少一组增装，或装入相等时垛高与包络利用率均不变差且至少一项改善，另一组至少持平，"
    "且 M4 不得新增预测失稳、不可评估或技术失败。无改善、退化或新增监测停单（含 Repeat 1 退化/新增监测停单止损）"
    "判 NO_GO_STOP_LOSS；技术停批或预算截断判 INCOMPLETE_EVIDENCE。"
)


def utf8_bytes(value: Any) -> int:
    return len(canonical(value).encode("utf-8"))


def ceil_tokens(byte_count: int, ratio: Decimal) -> int:
    return int((Decimal(byte_count) * ratio).to_integral_value(rounding=ROUND_CEILING))


def load_plan(repo: Path) -> dict[str, Any]:
    base_plan = closed.load_plan(repo)
    ctx = base_plan["ctx"]
    wire_start = view.request_view(ctx["request_body"], REQUEST_FORMAT)
    cfg = e3.make_e3_config(
        dry_run=False,
        allow_network=True,
        task_ids=[TASK],
        methods=[M0],
        max_sends=MAX_SENDS,
        max_retries=0,
        repeats=REPEATS,
        library_scope="fs_only",
        exclude_same_source=True,
        hard_budget_ceiling=MAX_SENDS,
        retrieval_preset="G2_gated_compact_full_cross_source",
        experiment_kind="same_box_projection_compact_closed_loop",
    )
    frozen = {
        **base_plan["frozen"],
        "base_commit": BASE,
        "runner_digest": digest(Path(__file__).read_text(encoding="utf-8")),
        "request_format": REQUEST_FORMAT,
        "capture_http_error_body": CAPTURE_HTTP_ERROR_BODY,
        "repeat1_stop_loss_gate": True,
        "baseline_native_request_digest": base_plan["frozen"]["baseline_request_digest"],
        "baseline_compact_request_digest": digest(wire_start),
        "baseline_native_request_bytes": utf8_bytes(ctx["request_body"]),
        "baseline_compact_request_bytes": utf8_bytes(wire_start),
        "transport": cfg,
        "decision_rule": RULE,
        "e3n_proxy_tok_per_byte": E3N_PROXY_TOK_PER_BYTE_STR,
    }
    return {**base_plan, "config": cfg, "frozen": frozen}


def compact_pack(ctx: dict[str, Any], plan: dict[str, Any]) -> dict[str, Any]:
    """Build & audit the `compact_ancestors_v1` wire payload while verifying full-precision physical identity."""
    native_body = ctx["request_body"]
    criteria = ctx["criteria"]
    require(
        list(native_body["questions"]["next_action"]["criteria"]) == list(criteria)
        and native_body["questions"]["next_action"]["criteria"] == criteria
        and native_body["state"]["memories"] == [],
        "NATIVE_PUBLIC_BODY_CHANGED",
    )
    wire = view.request_view(native_body, REQUEST_FORMAT)
    wire_criteria = wire["questions"]["next_action"]["criteria"]
    require(
        tuple(wire_criteria) == tuple(criteria) and wire["state"]["memories"] == [],
        "COMPACT_ORDER_OR_MEMORY_CHANGED",
    )
    require(
        all(
            all(
                value == wire_criteria[label][key]
                for key, value in row.items()
                if key in ("pick_object", "pose", "oriented_size_mm")
            )
            for label, row in criteria.items()
        ),
        "COMPACT_PHYSICAL_ACTION_CHANGED",
    )
    audit = probe.audit_request_body_zero_leakage(
        wire,
        expected_criteria_labels=list(criteria),
        reference_no_memory_body=wire,
        max_request_bytes=plan["config"]["max_request_bytes"],
    )
    require(audit["passed"], "COMPACT_BODY_LEAKAGE")
    probe.assert_desensitized_artifact(wire)
    return {
        "request_body": wire,
        "leakage_audit": audit,
        "retrieval_audit": None,
        "is_cross_source_hit": None,
        "nonhit_byte_equal_to_f1_n": None,
        "nonhit_byte_equal_to_f0_n": None,
        "f1_feature_summary": None,
    }


class CompactClosedLoopSelector(e3.TierEE3Selector):
    """Sends identical `compact_ancestors_v1` wire requests for both arms; runs M4 projection on full-precision context."""

    def __init__(self, plan: dict[str, Any], job: str, arm: str, raw: Path, budget: Any, transport: Any) -> None:
        super().__init__(
            job_id=job,
            task_meta={"task_id": TASK},
            method_id=M0,
            config=plan["config"],
            library=plan["library"],
            retrieval_cfg=plan["frozen"]["gate"],
            raw_dir=raw,
            budget=budget,
            transport=transport,
        )
        self.method_id = arm
        self.plan = plan
        self.replay = transport is None
        self.records: dict[str, dict[str, Any]] = {}
        self.raw_files: set[str] = set()

    def _build_and_audit_choice_request(self, context: Any, *, decision_id: str) -> dict[str, Any]:
        return compact_pack(context.data, self.plan)

    def read_receipts(self, context: Any, decision_id: str, *, reparse: bool) -> dict[str, Any]:
        req_path = self.raw_dir / f"{decision_id}.request.json"
        resp_path = self.raw_dir / f"{decision_id}.response.json"
        pack = compact_pack(context.data, self.plan)
        request, resp = read(req_path), read(resp_path)
        for record in (request, resp):
            probe.assert_desensitized_artifact(record)
            require(
                record["slot_id"] == record["decision_id"] == decision_id
                and record["job_id"] == self.job_id
                and record["task_id"] == TASK
                and record["method_id"] == record["effective_method_id"] == self.method_id
                and record["request_body_sha256"] == pack["leakage_audit"]["request_body_sha256"],
                "RAW_RECEIPT_BINDING_CHANGED",
                decision_id,
            )
        require(
            request["leakage_audit"] == pack["leakage_audit"]
            and digest(request["request_body"]) == digest(pack["request_body"])
            and request["request_body_utf8_bytes"] == utf8_bytes(pack["request_body"])
            and request["retrieval_audit"] is None,
            "COMPACT_RAW_REQUEST_CHANGED",
            decision_id,
        )
        if reparse and resp["parse_status"] == "selected":
            data = context.data
            replayed = probe.parse_choice_transport_outcome(
                outcome("OK", canonical(resp["raw_response_json"]).encode(), http_status=resp["http_status"]),
                criteria_labels=list(data["criteria"]),
                display_mapping=data["display_mapping"],
            )
            keys = (
                "parse_status",
                "selected_display_id",
                "selected_candidate_id",
                "selected_candidate_digest",
                "selected_pick_item_id",
                "selected_probability",
                "usage",
                "confidence",
                "served_model",
            )
            require(
                resp["served_model"] == probe.DEFAULT_MODEL
                and resp["http_status"] == 200
                and all(resp[key] == replayed[key] for key in keys),
                "RAW_RESPONSE_REPARSE_CHANGED",
                decision_id,
            )
        self.raw_files.update((req_path.name, resp_path.name))
        return resp

    def select(self, context: Any, *, decision_id: str) -> Any:
        resp = None
        if self.replay:
            exists = (self.raw_dir / f"{decision_id}.request.json").exists()
            if exists:
                require(self.budget.attempted_sends < self.budget.max_sends, "ARCHIVED_SEND_EXCEEDS_BUDGET")
                resp = self.read_receipts(context, decision_id, reparse=True)
                self.budget.attempted_sends += 1
            else:
                require(self.budget.attempted_sends == self.budget.max_sends, "ARCHIVED_REQUEST_MISSING", decision_id)
        raw_selection = super().select(context, decision_id=decision_id)
        native = raw_selection.data
        if not self.replay and native["status"] != "budget_exhausted":
            resp = self.read_receipts(context, decision_id, reparse=False)
        audit = self.step_audits[decision_id]
        row: dict[str, Any] = {
            "request_format": REQUEST_FORMAT,
            "request_digest": audit["request_body_sha256"],
            "compact_request_bytes": audit["request_body_utf8_bytes"],
            "native_request_bytes": utf8_bytes(context.data["request_body"]),
            "candidates_count": len(context.data["criteria"]),
            "placed_before": len(context.data["model_state"]["placed_objects"]),
            "native_status": native["status"],
            "native_choice": native["selected_display_id"],
            "network_attempted": native["network_attempted"],
            "usage": native["usage"],
            "latency_s": native["latency_s"],
            "error": native["error"],
            "served_model": native["served_model"],
            "http_status": resp["http_status"] if resp else None,
            "http_error_body": resp.get("http_error_body") if resp else None,
            "transport_origin": resp["transport_origin"] if resp else None,
        }
        self.records[decision_id] = row
        if native["status"] != "selected":
            return raw_selection
        original = native["selected_display_id"]
        # Gate-1, Gate-2, and M4 projection strictly evaluate on ORIGINAL full-precision context.data!
        chosen, decision = closed.choose_after_response(
            context.data, self.plan, self.method_id, original, native["probabilities"]
        )
        row.update(
            decision,
            selected=chosen,
            native_candidate_id=native["selected_candidate_id"],
            selected_candidate_id=context.data["display_mapping"][chosen]["candidate_id"],
            native_probability=native["probabilities"][original],
            selected_native_probability=native["probabilities"][chosen],
        )
        if chosen == original:
            return raw_selection
        attempt = {
            "attempt_id": decision_id,
            "transport": {
                "raw_sha256": native["raw_response_digest"],
                "latency_s": native["latency_s"],
                "network_attempted": native["network_attempted"],
                "error_stage": native["error_stage"],
            },
        }
        return selector.result(
            context,
            status="selected",
            source=native["source"],
            label=chosen,
            attempt=attempt,
            payload=resp["raw_response_json"],
        )


def episode_record(
    plan: dict[str, Any],
    repeat: int,
    arm: str,
    raw: Path,
    budget: Any,
    transport: Any,
) -> tuple[dict[str, Any], set[str]]:
    job = f"E3O_R{repeat:02d}__{arm}"
    task, config, state = (plan[key] for key in ("task", "runtime", "state"))
    seed = {
        "version": e3.PREFIX_PROTOCOL,
        "task_digest": digest(task),
        "config_digest": digest(config),
        "state": state,
        "cursor": state["arrival_count"],
        "evidence": plan["frozen"]["start"],
    }
    runner = CompactClosedLoopSelector(plan, job, arm, raw, budget, transport)
    ep = episode.run_episode(task, runner, config, job_id=job, method="jev_no_memory", training_fork=seed)
    rows: list[dict[str, Any]] = []
    events = [event for event in ep["events"] if event.get("decision_id")]
    require(
        events
        and digest(events[0]["before"]) == plan["frozen"]["start"]["state_digest"]
        and events[0]["bundle"]["selectable_digest"] == plan["frozen"]["start"]["pool_digest"]
        and digest(events[0]["context"]["display_mapping"]) == plan["frozen"]["start"]["display_mapping_digest"],
        "CLOSED_LOOP_START_CHANGED",
        job,
    )
    for event in events:
        did = event["decision_id"]
        closed.assert_post_monitor_contract(event)
        result, monitor = event["selection"], event.get("monitor")
        row = runner.records.get(did, {})
        if result and result["status"] in ("selected", "singleton"):
            require(monitor is not None and monitor["status"] != "DISABLED", "POST_SELECTION_MONITOR_MISSING", did)
        if row.get("native_status") == "selected":
            require(row["selected"] == result["selected_display_id"], "PROJECTED_ACTION_CHANGED", did)
        rows.append(
            {
                "decision_id": did,
                "route": event["route"],
                "event": event["event"],
                "reason": event["reason"],
                "state_digest": digest(event["before"]),
                "after_digest": digest(event["after"]),
                "pool_digest": event["bundle"]["selectable_digest"],
                "display_digest": digest(event["context"]["display_mapping"]),
                "selected": result["selected_display_id"] if result else None,
                "selected_candidate_id": result["selected_candidate_id"] if result else None,
                "commit_action": event["action"],
                "monitor_status": monitor["status"] if monitor else None,
                "monitor_reason": monitor["result"]["reason_code"] if monitor else None,
                "placed_count": event["after"]["placed_count"],
            }
            | row
        )
    reason = ep["checkpoint"]["reason"]
    require(reason is not None and ep["checkpoint"]["phase"] == "TERMINATED", "ORDER_DID_NOT_TERMINATE", job)
    if reason not in NONTECHNICAL_STOPS:
        budget.batch_stopped_early = True
    if reason in {"PREDICTED_STATIC_INSTABILITY", "STABILITY_UNASSESSABLE", "STABILITY_MONITOR_ERROR"}:
        require(
            rows[-1]["monitor_status"] in REFUSALS and rows[-1]["event"] == "STOP",
            "MONITOR_STOP_NOT_TERMINAL",
            job,
        )
    return {
        "repeat": repeat,
        "arm": arm,
        "job": job,
        "executed": True,
        "termination": reason,
        "order_endpoint": reason in NONTECHNICAL_STOPS,
        "geometry": e3._compute_geometry_metrics(ep["final_state"], task),
        "decisions": rows,
        "monitors": dict(Counter(row["monitor_status"] for row in rows if row["monitor_status"])),
        "projections": sum(row.get("projection") == "PROJECTED" for row in rows),
    }, runner.raw_files


def _has_technical_or_non200_error(order_row: dict[str, Any]) -> bool:
    if not order_row.get("executed") or not order_row.get("order_endpoint"):
        return True
    for step_row in order_row.get("decisions", []):
        status = step_row.get("native_status")
        if status is not None and status != "selected":
            return True
        http_status = step_row.get("http_status")
        if http_status is not None and http_status != 200:
            return True
    return False


def evaluate_repeat1_gate(r1_m0: dict[str, Any], r1_m4: dict[str, Any]) -> dict[str, Any]:
    """Evaluate Repeat 1 safety & stop-loss gate before authorizing Repeat 2."""
    tech_m0 = _has_technical_or_non200_error(r1_m0)
    tech_m4 = _has_technical_or_non200_error(r1_m4)
    if tech_m0 or tech_m4:
        return {
            "allow_repeat2": False,
            "status": "STOPPED_TECHNICAL_ERROR",
            "reason": "Repeat 1 encountered non-200 HTTP, parse, unknown-send, budget, or non-endpoint technical error.",
            "pair1_outcome": "INCOMPLETE",
            "new_monitor_stop": False,
        }
    pair1 = closed.judgment(r1_m0, r1_m4)
    if pair1["new_monitor_stop"]:
        return {
            "allow_repeat2": False,
            "status": "STOPPED_NEW_MONITOR_STOP",
            "reason": "Repeat 1 M4 incurred a new post-selection stability monitor stop relative to M0.",
            "pair1_outcome": pair1["outcome"],
            "new_monitor_stop": True,
        }
    if pair1["outcome"] == "REGRESSION":
        return {
            "allow_repeat2": False,
            "status": "STOPPED_M4_REGRESSION",
            "reason": "Repeat 1 M4 regressed relative to M0.",
            "pair1_outcome": pair1["outcome"],
            "new_monitor_stop": False,
        }
    if pair1["outcome"] not in ("IMPROVED", "TIE"):
        return {
            "allow_repeat2": False,
            "status": "STOPPED_INCOMPLETE",
            "reason": f"Repeat 1 outcome was {pair1['outcome']}.",
            "pair1_outcome": pair1["outcome"],
            "new_monitor_stop": False,
        }
    return {
        "allow_repeat2": True,
        "status": "PASSED_CONTINUE_REPEAT2",
        "reason": f"Repeat 1 completed cleanly with outcome={pair1['outcome']} and 0 new monitor stops.",
        "pair1_outcome": pair1["outcome"],
        "new_monitor_stop": False,
    }


def run_batch(
    plan: dict[str, Any],
    raw: Path,
    transport: Any,
    *,
    cap: int = MAX_SENDS,
) -> tuple[list[dict[str, Any]], int, dict[str, Any]]:
    budget = e3._SharedBudgetState(max_sends=cap, existing_slot_ids=set())
    records: list[dict[str, Any]] = []
    raw_files: set[str] = set()
    by_key: dict[tuple[int, str], dict[str, Any]] = {}
    repeat1_gate: dict[str, Any] | None = None

    for repeat, arm in plan["frozen"]["counterbalanced_schedule"]:
        if repeat == 2 and repeat1_gate is None:
            repeat1_gate = evaluate_repeat1_gate(by_key[(1, M0)], by_key[(1, M4)])
            if not repeat1_gate["allow_repeat2"]:
                budget.batch_stopped_early = True
        if budget.batch_stopped_early:
            not_run = {"repeat": repeat, "arm": arm, "executed": False, "termination": "NOT_RUN"}
            records.append(not_run)
            by_key[(repeat, arm)] = not_run
            continue
        row, files = episode_record(plan, repeat, arm, raw, budget, transport)
        records.append(row)
        by_key[(repeat, arm)] = row
        raw_files |= files

    if repeat1_gate is None:
        repeat1_gate = evaluate_repeat1_gate(by_key[(1, M0)], by_key[(1, M4)])
    require({path.name for path in raw.iterdir()} == raw_files, "RAW_DIRECTORY_HAS_UNREPLAYED_FILES")
    return records, budget.attempted_sends, repeat1_gate


def calibrate_compact_tokenization(records: list[dict[str, Any]]) -> dict[str, Any]:
    """Compute real `compact_ancestors_v1` tokenization calibration vs E3n conservative proxy (0.673104 tok/B)."""
    steps: list[dict[str, Any]] = []
    for order in records:
        for dec in order.get("decisions", []):
            usage = dec.get("usage")
            c_bytes = dec.get("compact_request_bytes")
            if usage is None or usage.get("input_tokens") is None or not c_bytes:
                continue
            in_tok = int(usage["input_tokens"])
            out_tok = int(usage.get("output_tokens") or 0)
            ratio = Decimal(in_tok) / Decimal(c_bytes)
            proxy_pred = ceil_tokens(c_bytes, E3N_PROXY_FACTOR)
            steps.append({
                "repeat": order["repeat"],
                "arm": order["arm"],
                "decision_id": dec["decision_id"],
                "placed_before": dec.get("placed_before"),
                "candidates_count": dec.get("candidates_count"),
                "native_bytes": dec.get("native_request_bytes"),
                "compact_bytes": c_bytes,
                "input_tokens": in_tok,
                "output_tokens": out_tok,
                "tok_per_byte": round(float(ratio), 6),
                "tok_per_byte_exact": str(ratio),
                "e3n_proxy_predicted_tokens": proxy_pred,
                "actual_minus_e3n_proxy_tokens": in_tok - proxy_pred,
            })

    if not steps:
        return {
            "request_format": REQUEST_FORMAT,
            "observed_steps": 0,
            "e3n_proxy_tok_per_byte": E3N_PROXY_TOK_PER_BYTE_STR,
            "steps": [],
            "headroom_projection": None,
        }

    total_in = sum(s["input_tokens"] for s in steps)
    total_bytes = sum(s["compact_bytes"] for s in steps)
    weighted_mean = Decimal(total_in) / Decimal(total_bytes)
    unweighted_mean = sum(Decimal(s["tok_per_byte_exact"]) for s in steps) / Decimal(len(steps))
    peak_tok_step = max(steps, key=lambda s: (s["input_tokens"], s["decision_id"]))
    peak_byte_step = max(steps, key=lambda s: (s["compact_bytes"], s["decision_id"]))
    max_ratio_step = max(steps, key=lambda s: (Decimal(s["tok_per_byte_exact"]), s["decision_id"]))
    min_ratio_step = min(steps, key=lambda s: (Decimal(s["tok_per_byte_exact"]), s["decision_id"]))
    max_ratio = Decimal(max_ratio_step["tok_per_byte_exact"])
    margin_ratio = max_ratio * HEADROOM_SAFETY_MARGIN

    def _project(label: str, ref_bytes: int, ref_slot: str) -> dict[str, Any]:
        est_max = ceil_tokens(ref_bytes, max_ratio)
        est_margin = ceil_tokens(ref_bytes, margin_ratio)
        est_e3n = ceil_tokens(ref_bytes, E3N_PROXY_FACTOR)
        return {
            "reference_scope": label,
            "reference_slot": ref_slot,
            "reference_compact_bytes": ref_bytes,
            "projected_tokens_at_observed_max_ratio": est_max,
            "projected_tokens_with_1_10_margin": est_margin,
            "e3n_proxy_tokens": est_e3n,
            "headroom_to_32000_at_observed_max": CONTEXT_LIMIT_32K - est_max,
            "headroom_to_32000_with_1_10_margin": CONTEXT_LIMIT_32K - est_margin,
            "headroom_to_32768_with_1_10_margin": CONTEXT_LIMIT_32K_BIN - est_margin,
            "headroom_to_24000_target_with_1_10_margin": CONTEXT_TARGET_24K - est_margin,
        }

    return {
        "request_format": REQUEST_FORMAT,
        "observed_steps": len(steps),
        "total_input_tokens": total_in,
        "total_compact_bytes": total_bytes,
        "peak_input_tokens": peak_tok_step["input_tokens"],
        "peak_input_tokens_decision": peak_tok_step["decision_id"],
        "peak_compact_bytes": peak_byte_step["compact_bytes"],
        "peak_compact_bytes_decision": peak_byte_step["decision_id"],
        "weighted_mean_tok_per_byte": round(float(weighted_mean), 6),
        "unweighted_mean_tok_per_byte": round(float(unweighted_mean), 6),
        "max_tok_per_byte": round(float(max_ratio), 6),
        "max_tok_per_byte_exact": str(max_ratio),
        "max_tok_per_byte_decision": max_ratio_step["decision_id"],
        "min_tok_per_byte": round(float(Decimal(min_ratio_step["tok_per_byte_exact"])), 6),
        "min_tok_per_byte_decision": min_ratio_step["decision_id"],
        "e3n_proxy_tok_per_byte": E3N_PROXY_TOK_PER_BYTE_STR,
        "max_vs_e3n_proxy_ratio": round(float(max_ratio / E3N_PROXY_FACTOR), 6),
        "weighted_mean_vs_e3n_proxy_ratio": round(float(weighted_mean / E3N_PROXY_FACTOR), 6),
        "all_steps_below_e3n_proxy": all(Decimal(s["tok_per_byte_exact"]) <= E3N_PROXY_FACTOR for s in steps),
        "headroom_projection": {
            "pool1_read_count": 0,
            "extrapolation_note": (
                "Pool 1 remains permanently frozen and unread; headroom is extrapolated from E3n's Pool 2 / E3m "
                "compact byte peaks calibrated with E3o's measured compact_ancestors_v1 tok/B ratio."
            ),
            "pool2_deep_placed_peak": _project(
                "Pool 2 deep-placed peak (16-22 items, E3n reference)",
                E3N_POOL2_COMPACT_PEAK_BYTES,
                E3N_POOL2_COMPACT_PEAK_SLOT,
            ),
            "e3m_worst_compact_peak": _project(
                "E3m worst compact peak (R02 M4 D0004, E3n reference)",
                E3N_E3M_COMPACT_PEAK_BYTES,
                E3N_E3M_COMPACT_PEAK_SLOT,
            ),
        },
        "steps": steps,
    }


def summarize(
    plan: dict[str, Any],
    records: list[dict[str, Any]],
    attempts: int,
    repeat1_gate: dict[str, Any],
) -> dict[str, Any]:
    index = {(row["repeat"], row["arm"]): row for row in records}
    pairs = {str(rep): closed.judgment(index[rep, M0], index[rep, M4]) for rep in range(1, REPEATS + 1)}
    outcomes = {row["outcome"] for row in pairs.values()}

    # Distinguish intentional Repeat-1 regression/monitor stop-loss (NO_GO_STOP_LOSS)
    # from technical/budget/non-endpoint interruption (INCOMPLETE_EVIDENCE).
    if repeat1_gate["status"] in ("STOPPED_M4_REGRESSION", "STOPPED_NEW_MONITOR_STOP"):
        verdict = "NO_GO_STOP_LOSS"
    elif "INCOMPLETE" in outcomes:
        verdict = "INCOMPLETE_EVIDENCE"
    elif "IMPROVED" in outcomes and "REGRESSION" not in outcomes:
        verdict = "GO_PREPARE_TIER_P"
    else:
        verdict = "NO_GO_STOP_LOSS"

    usage: dict[str, Any] = {}
    for arm in (M0, M4):
        rows = [
            st
            for row in records
            if row["arm"] == arm
            for st in row.get("decisions", [])
            if st.get("usage") is not None
        ]
        totals = {key: sum(row["usage"][key] for row in rows) for key in ("input_tokens", "output_tokens")}
        usage[arm] = {
            "token_reported_steps": len(rows),
            **totals,
            "average_input_tokens": round(totals["input_tokens"] / len(rows), 3) if rows else None,
            "average_output_tokens": round(totals["output_tokens"] / len(rows), 3) if rows else None,
            "response_latency_s": round(sum(row["latency_s"] or 0 for row in rows), 6),
        }

    sent = [
        st
        for row in records
        for st in row.get("decisions", [])
        if st.get("native_status") is not None and st["native_status"] != "budget_exhausted"
    ]
    require(len(sent) == attempts, "ARCHIVED_SEND_COUNT_CHANGED")
    first = [
        row["decisions"][0]["request_digest"]
        for row in records
        if row.get("decisions") and "request_digest" in row["decisions"][0]
    ]
    require(
        all(sha == plan["frozen"]["baseline_compact_request_digest"] for sha in first),
        "FIRST_COMPACT_REQUEST_BYTES_CHANGED",
    )
    calibration = calibrate_compact_tokenization(records)
    return {
        "decision": verdict,
        "request_format": REQUEST_FORMAT,
        "capture_http_error_body": CAPTURE_HTTP_ERROR_BODY,
        "repeat1_gate": repeat1_gate,
        "pairs": pairs,
        "planned_orders": 4,
        "orders_executed": sum(bool(row.get("executed")) for row in records),
        "orders_at_endpoint": sum(bool(row.get("order_endpoint")) for row in records),
        "send_reservations": attempts,
        "network_attempts": sum(row.get("network_attempted") is True for row in sent),
        "unknown_network_outcomes": sum(row.get("network_attempted") is None for row in sent),
        "max_sends": MAX_SENDS,
        "max_retries": 0,
        "extra_prompt_tokens_at_same_state": 0,
        "first_requests_matching_compact_baseline": len(first),
        "token_usage_by_arm": usage,
        "tokenization_calibration": calibration,
        "isolation": plan["frozen"]["isolation"],
        "public_hard_filter_zero_violation_note": (
            "Shared physical hard-filter zero violations are an engineering boundary, not selector or memory benefit."
        ),
    }


def card() -> str:
    return (
        "# E3o · 池 2 单组件紧凑协议真实 Jev 闭环配对（含 Repeat 1 止损闸门）\n\n"
        "起点 `00100555/D0002`，模型 `jev-1.14.0`，两臂共同冻结 `request_format=\"compact_ancestors_v1\"` "
        "与 `capture_http_error_body=True`，`repeats=2`（第二组反转顺序：R1 M0→M4，R2 M4→M0），"
        "单列归档于 `EXP_TIER_E_20261211_E3O_M4_COMPACT_CLOSED_LOOP_LIVE`，不混拼历史 E3m。\n\n"
        "同状态两臂发送逐字节一致的紧凑公开请求（额外提示 token = 0）。"
        "Gate-1 (`0.00`)、Gate-2 (`0.86` 严格跨源) 与 M4 `same_object_id` 保层支配投影全程基于原始全精度本地状态，"
        "不删候选、不重排标签、零未来信息、零 PCT 预评；每步选后独立运行 `pct_contact_network_v2`。\n\n"
        "硬上限 `max_sends=44`、`max_retries=0`。先跑完 Repeat 1：若出现任何非 200 HTTP/解析/未知发送错误、"
        "M4 相对 M0 退化或新增监测停单，立即止损停批（Repeat 2 保留 `NOT_RUN`）。池 1 永久冻结零触碰。\n\n"
        + RULE
        + "\n"
    )


def render(records: list[dict[str, Any]], metrics: dict[str, Any]) -> str:
    gate = metrics["repeat1_gate"]
    cal = metrics["tokenization_calibration"]
    lines = [
        "# E3o · 紧凑协议（`compact_ancestors_v1`）真实闭环后缀配对与分词校准",
        "",
        f"**{metrics['decision']}**。到达订单终点 {metrics['orders_at_endpoint']}/4，"
        f"发送预留 {metrics['send_reservations']}/{metrics['max_sends']}，"
        f"确认尝试 {metrics['network_attempts']}，结果未知 {metrics['unknown_network_outcomes']}，重试 0。"
        f"Repeat 1 闸门：`{gate['status']}`（{gate['reason']}）。池 1 零读取、零枚举、零回放。",
        "",
        RULE,
        "",
        "## 1. 完整 2 组配对结果（保留全部计划分母）",
        "",
        "| 重复 | 臂 | 装入 / 18 | 垛高 mm | 包络利用率 | 终止 | v2 | 投影 |",
        "|---|---|---:|---:|---:|---|---|---:|",
    ]
    for row in sorted(records, key=lambda rec: (rec["repeat"], rec["arm"])):
        geo = row.get("geometry")
        if not geo:
            lines.append(f"| {row['repeat']} | {row['arm']} | — | — | — | {row['termination']} | — | — |")
            continue
        util = geo["envelope_utilization"]
        util_text = f"{util:.4f}" if util is not None else "—"
        v2 = ", ".join(f"{status} {n}" for status, n in sorted(row["monitors"].items())) or "—"
        lines.append(
            f"| {row['repeat']} | {row['arm']} | {geo['placed_items']}/18 | {geo['max_height_mm']:g} | "
            f"{util_text} | {row['termination']} | {v2} | {row['projections']} |"
        )

    lines += ["", "| 重复 | 装入差 | 垛高差 mm | 包络利用率差 | 新增监测停单 | 判定 |", "|---|---:|---:|---:|---|---|"]
    for rep, pair in metrics["pairs"].items():
        delta = pair.get("delta", {})
        new_stop = pair.get("new_monitor_stop")
        new_stop_txt = "—" if new_stop is None else ("是" if new_stop else "否")
        lines.append(
            f"| {rep} | {delta.get('placed_items', '—')} | {delta.get('max_height_mm', '—')} | "
            f"{delta.get('envelope_utilization', '—')} | {new_stop_txt} | {pair['outcome']} |"
        )

    lines += [
        "",
        "| 臂 | token 统计步 | 平均输入 | 平均输出 | 响应耗时合计 s |",
        "|---|---:|---:|---:|---:|",
    ]
    for arm, data in metrics["token_usage_by_arm"].items():
        lines.append(
            f"| {arm} | {data['token_reported_steps']} | {data['average_input_tokens']} | "
            f"{data['average_output_tokens']} | {data['response_latency_s']:.3f} |"
        )

    lines += ["", "| 重复 / 臂 | 逐步 原生→实际（双门与 v2） |", "|---|---|"]
    for row in records:
        details = []
        for dec in row.get("decisions", []):
            step_id = dec["decision_id"].rsplit("_", 1)[-1]
            if dec.get("native_status") == "selected":
                gate_txt = "门中" if dec["gate_hit"] else "门未中"
                details.append(
                    f"{step_id} {dec['native_choice']}→{dec['selected']} ({gate_txt}, {dec['monitor_status']})"
                )
            elif dec["selected"] is not None:
                details.append(f"{step_id} {dec['selected']} (单候选, {dec['monitor_status']})")
            else:
                extra = f" HTTP={dec['http_status']}" if dec.get("http_status") is not None else ""
                details.append(f"{step_id} {dec['reason']}{extra}")
        lines.append(f"| {row['repeat']} / {row['arm']} | {' · '.join(details) or '—'} |")

    lines += [
        "",
        "## 2. `compact_ancestors_v1` 真实分词校准（对照 E3n `0.673104 tok/B` 保守代理）",
        "",
    ]
    if cal["observed_steps"] == 0:
        lines.append("本批无 HTTP 200 且含 `usage.input_tokens` 的成功步，无法完成实测分词校准。")
    else:
        hp = cal["headroom_projection"]
        p2 = hp["pool2_deep_placed_peak"]
        e3m_p = hp["e3m_worst_compact_peak"]
        lines += [
            f"- **已校准成功步数：** {cal['observed_steps']} 步（`request_format = compact_ancestors_v1`）",
            f"- **峰值实测输入 Token：** `{cal['peak_input_tokens']:,}`（`{cal['peak_input_tokens_decision']}`）；峰值紧凑字节：`{cal['peak_compact_bytes']:,} B`（`{cal['peak_compact_bytes_decision']}`）",
            f"- **实测 `input_tokens / canonical_bytes` 比率：** 加权均值 **`{cal['weighted_mean_tok_per_byte']:.6f}`** tok/B，步均值 `{cal['unweighted_mean_tok_per_byte']:.6f}` tok/B，范围 `[{cal['min_tok_per_byte']:.6f}, {cal['max_tok_per_byte']:.6f}]` tok/B（峰值步 `{cal['max_tok_per_byte_decision']}`）",
            f"- **对照 E3n 保守代理（`{E3N_PROXY_TOK_PER_BYTE_DISPLAY} tok/B`）：** 实测最大比率为 E3n 代理的 `{cal['max_vs_e3n_proxy_ratio']:.4f}×`（加权均值 `{cal['weighted_mean_vs_e3n_proxy_ratio']:.4f}×`），全部成功步均不超过 E3n 代理：`{cal['all_steps_below_e3n_proxy']}`。",
            f"- **未来池 1 大单 32k 上限真实余量推算（池 1 保持零读取，仅由池 2 / E3m 参考紧凑峰值 × E3o 实测最大比率推算）：**",
            f"  - 参考池 2 深层峰值（`{p2['reference_slot']}`, `{p2['reference_compact_bytes']:,} B`）：按实测最大比率估算 **`{p2['projected_tokens_at_observed_max_ratio']:,}`** tok，加 1.10× 安全系数估算 **`{p2['projected_tokens_with_1_10_margin']:,}`** tok（距 `32,000` 余量 `{p2['headroom_to_32000_with_1_10_margin']:+,}` tok，距 `32,768` 余量 `{p2['headroom_to_32768_with_1_10_margin']:+,}` tok，距 24k 目标余量 `{p2['headroom_to_24000_target_with_1_10_margin']:+,}` tok）。",
            f"  - 参考 E3m 最坏紧凑峰值（`{e3m_p['reference_slot']}`, `{e3m_p['reference_compact_bytes']:,} B`）：按实测最大比率估算 **`{e3m_p['projected_tokens_at_observed_max_ratio']:,}`** tok，加 1.10× 安全系数估算 **`{e3m_p['projected_tokens_with_1_10_margin']:,}`** tok（距 `32,000` 余量 `{e3m_p['headroom_to_32000_with_1_10_margin']:+,}` tok，距 `32,768` 余量 `{e3m_p['headroom_to_32768_with_1_10_margin']:+,}` tok，距 24k 目标余量 `{e3m_p['headroom_to_24000_target_with_1_10_margin']:+,}` tok）。",
            "",
            "| 重复 / 臂 / 决策步 | 已放 | 候选 | 原生 B | 紧凑 B | 实测 input_tokens | 实测 tok/B | E3n 代理估算 | 实测 − 代理 |",
            "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
        ]
        for st in cal["steps"]:
            short_step = st["decision_id"].rsplit("_", 1)[-1]
            lines.append(
                f"| R{st['repeat']} / {st['arm']} / {short_step} | {st['placed_before']} | {st['candidates_count']} | "
                f"{st['native_bytes']:,} | {st['compact_bytes']:,} | {st['input_tokens']:,} | "
                f"{st['tok_per_byte']:.6f} | {st['e3n_proxy_predicted_tokens']:,} | {st['actual_minus_e3n_proxy_tokens']:+,} |"
            )

    lines += [
        "",
        "## 3. 边界、公平性与局限性声明",
        "",
        f"- 共有 {metrics['first_requests_matching_compact_baseline']} 个首步请求与冻结 `compact_ancestors_v1` 基线正文摘要逐字节一致；"
        "同状态两臂输入模板和候选完全相同，额外提示 token 为 0，实际费用记 `UNKNOWN`；逐步门控、原生→投影动作、监测与分词详见 [results.json](results.json) 与 [metrics.json](metrics.json)。",
        "- "
        + {
            "GO_PREPARE_TIER_P": "达到预注册 `GO_PREPARE_TIER_P` 门限，可进入 0 调用的池 1 Tier-P 冻结方案规划（实际启封池 1 须 Owner 另行批准）；本批证据仍限单个开发组件。",
            "NO_GO_STOP_LOSS": "触发 `NO_GO_STOP_LOSS`：保留全部正负例与停止原因，暂不推进池 1 正式验证，优先定位紧凑线格式/轨迹差异。",
            "INCOMPLETE_EVIDENCE": "触发 `INCOMPLETE_EVIDENCE`：保留全部计划分母与脱敏错误收据，现有样本不足以判 GO。",
        }[metrics["decision"]],
        "- 本实验为 BED-BPP 池 2 组件级开发样本（`00100555`），池 1 永久冻结零触碰；包装承载上限属合成冻结属性，整单可行性与基础模型曝光未知；公共物理硬过滤零违规属工程边界，不计作选择器或经验收益。",
    ]
    return "\n".join(lines) + "\n"


def dry_run(repo: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    with step.offline() as guard:
        plan = load_plan(repo)
        ctx = plan["ctx"]
        pack = compact_pack(ctx, plan)
        require(
            pack["leakage_audit"]["request_body_sha256"] == plan["frozen"]["baseline_compact_request_digest"],
            "COMPACT_START_PACKET_CHANGED",
        )
        raw = read(repo / pool.LIVE / "raw" / f"E3I_{DEV}__R01__{M0}.response.json")
        require(
            raw["request_body_sha256"] == M0_NATIVE_REQUEST_DIGEST
            and raw["parse_status"] == "selected"
            and raw["served_model"] == probe.DEFAULT_MODEL
            and raw["transport_origin"] == "jev",
            "PREFLIGHT_RESPONSE_CHANGED",
        )
        answer = raw["raw_response_json"]["answers"]["next_action"]
        # M4 projection runs on original full-precision ctx even though wire uses compact_ancestors_v1
        labels = {
            arm: closed.choose_after_response(ctx, plan, arm, answer["choice"], answer["probabilities"])
            for arm in (M0, M4)
        }
        require(labels[M0][0] == "C26" and labels[M4][0] == "C09", "PREFLIGHT_PROJECTION_CHANGED")
        _, _, bundle, _ = episode.decision_inputs(
            plan["state"], plan["task"], plan["runtime"], "E3O_PREFLIGHT", "E3O_PREFLIGHT_D0000"
        )
        candidates = {row["candidate_id"]: row for row in bundle.data["selectable_candidates"]}
        checks = {
            arm: step.stable_record(plan["state"], candidates[ctx["display_mapping"][label]["candidate_id"]])
            for arm, (label, _) in labels.items()
        }
        require(all(row["status"] == "STABLE" for row in checks.values()), "PREFLIGHT_MONITOR_NOT_STABLE")
    return plan, {
        "plan_digest": digest(plan["frozen"]),
        "offline_guard": dict(guard),
        "api_calls": 0,
        "request_format": REQUEST_FORMAT,
        "capture_http_error_body": CAPTURE_HTTP_ERROR_BODY,
        "compact_start_bytes": plan["frozen"]["baseline_compact_request_bytes"],
        "native_start_bytes": plan["frozen"]["baseline_native_request_bytes"],
        "checked_orders": 4,
        "reference_choices": {arm: data[0] for arm, data in labels.items()},
        "post_selection": checks,
    }


def write_preflight(output: Path, plan: dict[str, Any], proof: dict[str, Any]) -> None:
    output.mkdir(parents=True)
    probe._atomic_write_json(output / "config.json", {"plan": plan["frozen"], "preflight": proof})
    probe._atomic_write_text(output / "exp_card.md", card())


def check_preflight(repo: Path, output: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    plan, proof = dry_run(repo)
    require(
        proof["offline_guard"] == {"credential_reads": 0, "network_attempts": 0}
        and read(output / "config.json") == {"plan": plan["frozen"], "preflight": proof}
        and (output / "exp_card.md").read_text(encoding="utf-8") == card(),
        "PREFLIGHT_RECORD_CHANGED",
    )
    return plan, proof


def execute(output: Path, plan: dict[str, Any], proof: dict[str, Any], transport_factory: Any) -> dict[str, Any]:
    write_preflight(output, plan, proof)
    raw = output / "raw"
    raw.mkdir()
    with patch.object(platform, "platform", partial(platform.platform, terse=True)):
        records, attempts, repeat1_gate = run_batch(plan, raw, transport_factory())
    metrics = summarize(plan, records, attempts, repeat1_gate)
    probe.assert_desensitized_artifact(records, path="results.json")
    probe.assert_desensitized_artifact(metrics, path="metrics.json")
    probe._atomic_write_json(output / "results.json", {"orders": records})
    probe._atomic_write_json(output / "metrics.json", metrics)
    probe._atomic_write_text(output / "summary.md", render(records, metrics))
    return metrics


def analyze(repo: Path, output: Path) -> dict[str, Any]:
    with step.offline() as guard:
        plan, _ = check_preflight(repo, output)
        records, attempts, repeat1_gate = run_batch(plan, output / "raw", None)
        metrics = summarize(plan, records, attempts, repeat1_gate)
        probe.assert_desensitized_artifact(records, path="results.json")
        probe.assert_desensitized_artifact(metrics, path="metrics.json")
        require(
            read(output / "results.json") == {"orders": records}
            and read(output / "metrics.json") == metrics
            and (output / "summary.md").read_text(encoding="utf-8") == render(records, metrics),
            "ARCHIVE_RECOMPUTE_MISMATCH",
        )
    return {
        "offline_guard": dict(guard),
        "api_calls": 0,
        "byte_identical_outputs_checked": True,
        "replayed_requests": attempts,
        "metrics": metrics,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("dry-run", "live", "analyze"))
    parser.add_argument("--repo-root", type=Path, default=Path.cwd())
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--preflight", type=Path)
    parser.add_argument("--authorize-live-sends", type=int, default=0)
    args = parser.parse_args(argv)
    repo = args.repo_root.resolve()
    output = (repo / args.output).resolve()
    if args.mode != "live" and (args.authorize_live_sends or args.preflight):
        parser.error("Live authorization flags apply only to live.")
    if args.mode == "dry-run":
        plan, proof = dry_run(repo)
        write_preflight(output, plan, proof)
        print(canonical(proof))
    elif args.mode == "live":
        if args.authorize_live_sends != MAX_SENDS or not args.preflight or output != repo / LIVE or output.exists():
            parser.error("Live requires 44 explicitly authorized sends, frozen preflight and a fresh registered output.")
        require(
            subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip() == BASE,
            "LIVE_BASE_CHANGED",
        )
        plan, proof = check_preflight(repo, (repo / args.preflight).resolve())
        require((repo / "typesafe_api_key.md").is_file(), "MISSING_CREDENTIAL_FILE")
        metrics = execute(
            output,
            plan,
            proof,
            lambda: e3.build_live_e3_transport(
                plan["config"],
                api_key_file=repo / "typesafe_api_key.md",
                capture_http_error_body=CAPTURE_HTTP_ERROR_BODY,
            ),
        )
        print(
            canonical(
                {
                    key: metrics[key]
                    for key in ("decision", "repeat1_gate", "orders_at_endpoint", "send_reservations", "network_attempts")
                }
            )
        )
        return 1 if metrics["decision"] == "INCOMPLETE_EVIDENCE" else 0
    else:
        result = analyze(repo, output)
        print(canonical({key: value for key, value in result.items() if key != "metrics"}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

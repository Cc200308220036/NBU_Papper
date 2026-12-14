"""E3m live closed-loop pair with offline reconstruction from desensitized raw receipts."""
from __future__ import annotations

import argparse
from collections import Counter
from functools import partial
from pathlib import Path
import platform
import subprocess
from unittest.mock import patch

from . import dataset_packaging, episode, packaging_remote, selector
from . import packaging_tier_e_e3l_posterior_projection as projection
from .contracts import canonical, digest
from .transport import outcome

ablation = projection.ablation
e3, pool, holdout, step = projection.e3, projection.pool, projection.holdout, projection.step
memory, probe, diag = projection.memory, projection.probe, projection.diag
read, require = projection.read, projection.require
BASE = "1bd9d957bd241296277c4faab281788645f92239"
LIVE = diag.OUTPUTS / "EXP_TIER_E_20261211_E3M_M4_POOL2_CLOSED_LOOP_LIVE"
DEV = ablation.DEV
TASK = f"E3H_DEV_{DEV}"
START = {
    "state_digest": "4a87517b79f82de207b07649f67f7bb8eb2cde66f2f36de65214a47ab6d32801",
    "pool_digest": "9736be5af70ded2f5a7aa28bd56465c3687e383439d0203da159bb3bc9f896b5",
    "display_mapping_digest": "f11bb22757a57156cd4c4a6423c09a4edb925289958336ab69ffed84f4b85a2c",
    "decision_id": f"{TASK}_D0002",
}
M0_REQUEST_DIGEST = "e983b60b4e3969013ef6ba78bb587406ea85ca0e1a6a53e07ce0d3f874deca50"
M0, M4 = "M0_F0_N", "M4_StratumProj_SameObj"
MAX_SENDS = 44
REPEATS = 2
REFUSALS = {"UNSTABLE", "UNASSESSABLE", "ERROR"}
NONTECHNICAL_STOPS = {"ALL_ITEMS_PLACED", "STOP_NO_PHYSICAL_CANDIDATE",
                      "PREDICTED_STATIC_INSTABILITY", "STABILITY_UNASSESSABLE"}
RULE = (
    "GO_PREPARE_TIER_P 要求两组均跑至订单终点，至少一组增装，或装入相等时垛高与包络利用率均不变差"
    "且至少一项改善。另一组至少持平。M4 不得新增预测失稳、不可评估或技术失败。"
    "无改善、明显退化或新增监测停单则 NO-GO。技术停批或预算截断使证据不完整。"
)


def load_plan(repo):
    components, formal, dev, past = pool.split_metadata(repo)
    ablation.authorize_development(DEV, formal, dev, past)
    require(holdout.file_sha(repo / pool.POOL2) == pool.SEALED_INPUTS[pool.POOL2], "POOL2_MANIFEST_CHANGED")
    manifest = read(repo / pool.POOL2)
    entries = {row["component_id"]: row for row in manifest["orders"]}
    require(list(entries) == dev and set(manifest["recorded_exposure_and_test_component_ids"]) == past,
            "FROZEN_SPLIT_CHANGED")
    order = pool.load_target_order(repo / holdout.RAW, entries[DEV])
    source_cfg = read(repo / "semantic_pallet_dataset_v1/configs/mvd_v0.1.json")
    weights = read(repo / "semantic_pallet_dataset_v1/statistics/dataset_summary.json")["weight_class_thresholds_kg"]
    task = holdout.development_task(entries[DEV], order, dataset_packaging.packaging_spec(), source_cfg, weights,
                                    holdout.load_normalizer(repo))
    require(task["task_id"] == TASK and len(task["items"]) == 18, "DEVELOPMENT_ORDER_CHANGED")
    identity = digest(manifest)
    event = pool.replay_prefix(task, identity, 2)
    state = event["before"]
    ctx = event["context"]
    evidence = {"state_digest": digest(state), "pool_digest": event["bundle"]["selectable_digest"],
                "display_mapping_digest": digest(ctx["display_mapping"]), "decision_id": event["decision_id"]}
    require(evidence == START and digest(ctx["request_body"]) == M0_REQUEST_DIGEST, "E3I_START_CHANGED")
    library = memory.build_default_tier_e_library(repo)
    require(library["library_digest"] == step.LIBRARY_DIGEST, "FROZEN_LIBRARY_CHANGED")
    aliases = set(components[DEV].identities) | {DEV}
    tags = aliases | {f"SG_{tag}" for tag in aliases} | {f"BEDBPP_COMPONENT_{DEV}"}
    gate = diag.retrieval_config(.86) | {"max_upper_geometry_advantage": 0.0}
    cfg = e3.make_e3_config(dry_run=False, allow_network=True, task_ids=[TASK], methods=[M0],
                            max_sends=MAX_SENDS, max_retries=0, repeats=REPEATS, library_scope="fs_only",
                            exclude_same_source=True, hard_budget_ceiling=MAX_SENDS,
                            retrieval_preset="G2_gated_compact_full_cross_source",
                            experiment_kind="same_box_projection_closed_loop")
    runtime = packaging_remote.load_remote_config(data_identity=identity, task_digest=digest(task), enabled=True)
    require(runtime["per_object_top_k"] == 16 and runtime["stability_monitor"]["algorithm"] == "pct_contact_network_v2",
            "FROZEN_RUNTIME_CHANGED")
    frozen = {
        "base_commit": BASE, "runner_digest": digest(Path(__file__).read_text()), "component": DEV,
        "task_digest": digest(task), "pool2_identity": identity, "start": evidence,
        "baseline_request_digest": digest(ctx["request_body"]), "library_digest": library["library_digest"],
        "counterbalanced_schedule": [[1, M0], [1, M4], [2, M4], [2, M0]], "gate": gate,
        "transport": cfg, "decision_rule": RULE, "extra_prompt_tokens": 0,
        "isolation": {"decoded_bedbpp_orders": [DEV], "pool1_manifest_reads": 0, "pool1_order_reads": 0,
                      "pool1_candidate_enumerations": 0, "pool1_replays": 0},
        "api_docs": {"reference": step.REFERENCE_DOC, "model": step.MODEL_DOC, "accessed": "2026-12-11"},
    }
    return {"task": task, "state": state, "ctx": ctx, "library": library, "tags": tags,
            "runtime": runtime, "config": cfg, "frozen": frozen}


def public_pack(ctx, plan):
    body = ctx["request_body"]
    criteria = ctx["criteria"]
    require(list(body["questions"]["next_action"]["criteria"]) == list(criteria)
            and body["questions"]["next_action"]["criteria"] == criteria and body["state"]["memories"] == [],
            "NATIVE_PUBLIC_BODY_CHANGED")
    audit = probe.audit_request_body_zero_leakage(
        body, expected_criteria_labels=list(criteria), reference_no_memory_body=body,
        max_request_bytes=plan["config"]["max_request_bytes"],
    )
    return {"request_body": body, "leakage_audit": audit, "retrieval_audit": None, "is_cross_source_hit": None,
            "nonhit_byte_equal_to_f1_n": None, "nonhit_byte_equal_to_f0_n": None, "f1_feature_summary": None}


def choose_after_response(ctx, plan, arm, original, probabilities):
    criteria = ctx["criteria"]
    state = ctx["model_state"]
    query = memory.query_from_online_public(state, criteria, route="CHOICE_REQUIRED")
    entries, gate = memory.retrieve_experience(query, plan["library"], plan["frozen"]["gate"],
                                                excluded_sources=plan["tags"], public_criteria=criteria)
    if arm == M4 and entries and criteria[original]["pose"]["z_base_mm"] == 0:
        enriched = probe.enrich_public_criteria_with_2d_floor_features(state, criteria)
        aligned = memory.add_public_floor_fit_relations(enriched)
        final, reason = projection.project(aligned, {}, probabilities, original, True, "same_object_id")
        require(aligned[final]["pose"]["z_base_mm"] == 0
                and aligned[final]["pick_object"] == aligned[original]["pick_object"], "PROJECTED_OUT_OF_STRATUM")
    else:
        final, reason = original, "BASELINE" if arm == M0 else (
            "M0_NOT_DOMINATED_FLOOR" if entries else "GATE_MISS"
        )
    return final, {"gate_hit": bool(entries), "gate_outcome": gate["gate_outcome"],
                   "gate_floor_geometry": gate.get("floor_geometry_gate"),
                   "gate_cards": gate["selected_card_ids"], "gate_top_score": gate["top_score"],
                   "projection": "PROJECTED" if final != original else "PASS_THROUGH",
                   "projection_reason": reason}

class ClosedLoopSelector(e3.TierEE3Selector):
    def __init__(self, plan, job, arm, raw, budget, transport):
        super().__init__(job_id=job, task_meta={"task_id": TASK}, method_id=M0, config=plan["config"],
                         library=plan["library"], retrieval_cfg=plan["frozen"]["gate"],
                         raw_dir=raw, budget=budget, transport=transport)
        self.method_id = arm
        self.plan = plan
        self.replay = transport is None
        self.records = {}
        self.raw_files = set()

    def _build_and_audit_choice_request(self, context, *, decision_id):
        return public_pack(context.data, self.plan)

    def read_receipts(self, context, decision_id, *, reparse):
        req_path = self.raw_dir / f"{decision_id}.request.json"
        resp_path = self.raw_dir / f"{decision_id}.response.json"
        pack = public_pack(context.data, self.plan)
        request, resp = read(req_path), read(resp_path)
        for record in (request, resp):
            probe.assert_desensitized_artifact(record)
            require(record["slot_id"] == record["decision_id"] == decision_id
                    and record["job_id"] == self.job_id and record["task_id"] == TASK
                    and record["method_id"] == record["effective_method_id"] == self.method_id
                    and record["request_body_sha256"] == pack["leakage_audit"]["request_body_sha256"],
                    "RAW_RECEIPT_BINDING_CHANGED", decision_id)
        require(request["leakage_audit"] == pack["leakage_audit"]
                and digest(request["request_body"]) == digest(pack["request_body"])
                and request["retrieval_audit"] is None,
                "NATIVE_RAW_REQUEST_CHANGED", decision_id)
        if reparse and resp["parse_status"] == "selected":
            data = context.data
            replayed = probe.parse_choice_transport_outcome(
                outcome("OK", canonical(resp["raw_response_json"]).encode(), http_status=resp["http_status"]),
                criteria_labels=list(data["criteria"]), display_mapping=data["display_mapping"],
            )
            keys = ("parse_status", "selected_display_id", "selected_candidate_id", "selected_candidate_digest",
                    "selected_pick_item_id", "selected_probability", "usage", "confidence", "served_model")
            require(resp["served_model"] == probe.DEFAULT_MODEL and resp["http_status"] == 200
                    and all(resp[key] == replayed[key] for key in keys), "RAW_RESPONSE_REPARSE_CHANGED", decision_id)
        self.raw_files.update((req_path.name, resp_path.name))
        return resp

    def select(self, context, *, decision_id):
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
        row = {"request_digest": audit["request_body_sha256"], "native_status": native["status"],
               "native_choice": native["selected_display_id"], "network_attempted": native["network_attempted"],
               "usage": native["usage"], "latency_s": native["latency_s"], "error": native["error"],
               "served_model": native["served_model"], "http_status": resp["http_status"] if resp else None,
               "transport_origin": resp["transport_origin"] if resp else None}
        self.records[decision_id] = row
        if native["status"] != "selected":
            return raw_selection
        original = native["selected_display_id"]
        chosen, decision = choose_after_response(context.data, self.plan, self.method_id, original,
                                                  native["probabilities"])
        row.update(decision, selected=chosen, native_candidate_id=native["selected_candidate_id"],
                   selected_candidate_id=context.data["display_mapping"][chosen]["candidate_id"],
                   native_probability=native["probabilities"][original],
                   selected_native_probability=native["probabilities"][chosen])
        if chosen == original:
            return raw_selection
        attempt = {"attempt_id": decision_id, "transport": {
            "raw_sha256": native["raw_response_digest"], "latency_s": native["latency_s"],
            "network_attempted": native["network_attempted"], "error_stage": native["error_stage"],
        }}
        return selector.result(context, status="selected", source=native["source"], label=chosen,
                               attempt=attempt, payload=resp["raw_response_json"])


def assert_post_monitor_contract(event):
    monitor = event.get("monitor")
    if monitor and monitor["status"] in REFUSALS:
        require(event["event"] == "STOP" and event["action"] is None and event["before"] == event["after"],
                "REFUSED_ACTION_MUST_NOT_BE_COMMITTED", event.get("decision_id"))


def episode_record(plan, repeat, arm, raw, budget, transport):
    job = f"E3M_R{repeat:02d}__{arm}"
    task, config, state = (plan[key] for key in ("task", "runtime", "state"))
    seed = {"version": e3.PREFIX_PROTOCOL, "task_digest": digest(task), "config_digest": digest(config),
            "state": state, "cursor": state["arrival_count"], "evidence": plan["frozen"]["start"]}
    runner = ClosedLoopSelector(plan, job, arm, raw, budget, transport)
    ep = episode.run_episode(task, runner, config, job_id=job, method="jev_no_memory", training_fork=seed)
    rows = []
    events = [event for event in ep["events"] if event.get("decision_id")]
    require(events and digest(events[0]["before"]) == plan["frozen"]["start"]["state_digest"]
            and events[0]["bundle"]["selectable_digest"] == plan["frozen"]["start"]["pool_digest"]
            and digest(events[0]["context"]["display_mapping"]) == plan["frozen"]["start"]["display_mapping_digest"],
            "CLOSED_LOOP_START_CHANGED", job)
    for event in events:
        did = event["decision_id"]
        assert_post_monitor_contract(event)
        result, monitor = event["selection"], event.get("monitor")
        row = runner.records.get(did, {})
        if result and result["status"] in ("selected", "singleton"):
            require(monitor is not None and monitor["status"] != "DISABLED", "POST_SELECTION_MONITOR_MISSING", did)
        if row.get("native_status") == "selected":
            require(row["selected"] == result["selected_display_id"], "PROJECTED_ACTION_CHANGED", did)
        rows.append({"decision_id": did, "route": event["route"], "event": event["event"], "reason": event["reason"],
                     "state_digest": digest(event["before"]), "after_digest": digest(event["after"]),
                     "pool_digest": event["bundle"]["selectable_digest"],
                     "display_digest": digest(event["context"]["display_mapping"]),
                     "selected": result["selected_display_id"] if result else None,
                     "selected_candidate_id": result["selected_candidate_id"] if result else None,
                     "commit_action": event["action"], "monitor_status": monitor["status"] if monitor else None,
                     "monitor_reason": monitor["result"]["reason_code"] if monitor else None,
                     "placed_count": event["after"]["placed_count"]} | row)
    reason = ep["checkpoint"]["reason"]
    require(reason is not None and ep["checkpoint"]["phase"] == "TERMINATED", "ORDER_DID_NOT_TERMINATE", job)
    if reason not in NONTECHNICAL_STOPS:
        budget.batch_stopped_early = True
    if reason in {"PREDICTED_STATIC_INSTABILITY", "STABILITY_UNASSESSABLE", "STABILITY_MONITOR_ERROR"}:
        require(rows[-1]["monitor_status"] in REFUSALS and rows[-1]["event"] == "STOP",
                "MONITOR_STOP_NOT_TERMINAL", job)
    return {
        "repeat": repeat, "arm": arm, "job": job, "executed": True, "termination": reason,
        "order_endpoint": reason in NONTECHNICAL_STOPS,
        "geometry": e3._compute_geometry_metrics(ep["final_state"], task), "decisions": rows,
        "monitors": dict(Counter(row["monitor_status"] for row in rows if row["monitor_status"])),
        "projections": sum(row.get("projection") == "PROJECTED" for row in rows),
    }, runner.raw_files


def run_batch(plan, raw, transport, *, cap=MAX_SENDS):
    budget = e3._SharedBudgetState(max_sends=cap, existing_slot_ids=set())
    records, raw_files = [], set()
    for repeat, arm in plan["frozen"]["counterbalanced_schedule"]:
        if budget.batch_stopped_early:
            records.append({"repeat": repeat, "arm": arm, "executed": False, "termination": "NOT_RUN"})
            continue
        row, files = episode_record(plan, repeat, arm, raw, budget, transport)
        records.append(row)
        raw_files |= files
    require({path.name for path in raw.iterdir()} == raw_files, "RAW_DIRECTORY_HAS_UNREPLAYED_FILES")
    return records, budget.attempted_sends

def judgment(baseline, projection_row):
    if not baseline.get("order_endpoint") or not projection_row.get("order_endpoint"):
        return {"outcome": "INCOMPLETE"}
    a, b = baseline["geometry"], projection_row["geometry"]
    delta = {key: round(b[key] - a[key], 6) if a[key] is not None and b[key] is not None else None
             for key in ("placed_items", "max_height_mm", "envelope_utilization")}
    new_refusal = any(projection_row["monitors"].get(status, 0) > baseline["monitors"].get(status, 0)
                      for status in REFUSALS)
    n, height, utilization = (delta[key] for key in ("placed_items", "max_height_mm", "envelope_utilization"))
    if new_refusal or n < 0 or (n == 0 and (height > 0 or (utilization is not None and utilization < 0))):
        label = "REGRESSION"
    elif n > 0 or (n == 0 and utilization is not None and (height < 0 or utilization > 0)):
        label = "IMPROVED"
    else:
        label = "TIE"
    return {"outcome": label, "delta": delta, "new_monitor_stop": new_refusal}


def summarize(plan, records, attempts):
    index = {(row["repeat"], row["arm"]): row for row in records}
    pairs = {str(rep): judgment(index[rep, M0], index[rep, M4]) for rep in range(1, REPEATS + 1)}
    outcomes = {row["outcome"] for row in pairs.values()}
    if "INCOMPLETE" in outcomes:
        verdict = "INCOMPLETE_EVIDENCE"
    elif "IMPROVED" in outcomes and "REGRESSION" not in outcomes:
        verdict = "GO_PREPARE_TIER_P"
    else:
        verdict = "NO_GO_STOP_LOSS"
    usage = {}
    for arm in (M0, M4):
        rows = [step for row in records if row["arm"] == arm for step in row.get("decisions", [])
                if step.get("usage") is not None]
        totals = {key: sum(row["usage"][key] for row in rows) for key in ("input_tokens", "output_tokens")}
        usage[arm] = {
            "token_reported_steps": len(rows), **totals,
            "average_input_tokens": round(totals["input_tokens"] / len(rows), 3) if rows else None,
            "average_output_tokens": round(totals["output_tokens"] / len(rows), 3) if rows else None,
            "response_latency_s": round(sum(row["latency_s"] or 0 for row in rows), 6),
        }
    sent = [step for row in records for step in row.get("decisions", [])
            if step.get("native_status") is not None and step["native_status"] != "budget_exhausted"]
    require(len(sent) == attempts, "ARCHIVED_SEND_COUNT_CHANGED")
    first = [row["decisions"][0]["request_digest"] for row in records if row.get("decisions")
             and "request_digest" in row["decisions"][0]]
    require(all(sha == plan["frozen"]["baseline_request_digest"] for sha in first), "FIRST_REQUEST_BYTES_CHANGED")
    return {
        "decision": verdict, "pairs": pairs, "planned_orders": 4,
        "orders_at_endpoint": sum(row.get("order_endpoint", False) for row in records),
        "send_reservations": attempts, "network_attempts": sum(row.get("network_attempted") is True for row in sent),
        "unknown_network_outcomes": sum(row.get("network_attempted") is None for row in sent),
        "max_sends": MAX_SENDS, "max_retries": 0, "extra_prompt_tokens_at_same_state": 0,
        "first_requests_matching_native": len(first), "token_usage_by_arm": usage,
        "isolation": plan["frozen"]["isolation"],
    }


def card():
    return (
        "# E3m · 池 2 单组件真实 Jev 闭环配对\n\n"
        "起点 00100555/D0002，jev-1.14.0，两臂各两次，第二组反转顺序。"
        "每步发送该状态的原生 M0 请求。M4 只在模型返回后按公开信息及严格跨源双门做同箱保层投影。"
        "物理候选器、展示映射和真实选后监测保持原协议。空池、失稳及不可评估均按合同结束当前订单。\n\n"
        "硬上限 44 次发送，0 重试。HTTP、解析、发送结果未知和其他技术错误停批，保留未跑分母。"
        "池 1 永久冻结。\n\n" + RULE + "\n"
    )


def render(records, metrics):
    lines = [
        "# E3m · 真实闭环后缀配对", "",
        f"**{metrics['decision']}**。到达订单终点 {metrics['orders_at_endpoint']}/4，"
        f"发送预留 {metrics['send_reservations']}/44，确认尝试 {metrics['network_attempts']}，"
        f"结果未知 {metrics['unknown_network_outcomes']}，重试 0。池 1 零读取、零枚举、零回放。",
        "", RULE, "",
        "| 重复 | 臂 | 装入 / 18 | 垛高 mm | 包络利用率 | 终止 | v2 | 投影 |",
        "|---|---|---:|---:|---:|---|---|---:|",
    ]
    for row in sorted(records, key=lambda rec: (rec["repeat"], rec["arm"])):
        geo = row.get("geometry", {})
        if not geo:
            lines.append(f"| {row['repeat']} | {row['arm']} | — | — | — | {row['termination']} | — | — |")
            continue
        util = geo["envelope_utilization"]
        util_text = f"{util:.4f}" if util is not None else "—"
        v2 = ", ".join(f"{status} {n}" for status, n in sorted(row["monitors"].items()))
        lines.append(f"| {row['repeat']} | {row['arm']} | {geo['placed_items']}/18 | {geo['max_height_mm']:g} | "
                     f"{util_text} | {row['termination']} | {v2} | {row['projections']} |")
    lines += ["", "| 重复 | 装入差 | 垛高差 mm | 包络利用率差 | 判定 |", "|---|---:|---:|---:|---|"]
    for rep, pair in metrics["pairs"].items():
        delta = pair.get("delta", {})
        lines.append(f"| {rep} | {delta.get('placed_items', '—')} | {delta.get('max_height_mm', '—')} | "
                     f"{delta.get('envelope_utilization', '—')} | {pair['outcome']} |")
    lines += ["", "| 臂 | token 统计步 | 平均输入 | 平均输出 | 响应耗时合计 s |",
              "|---|---:|---:|---:|---:|"]
    for arm, data in metrics["token_usage_by_arm"].items():
        lines.append(f"| {arm} | {data['token_reported_steps']} | {data['average_input_tokens']} | "
                     f"{data['average_output_tokens']} | {data['response_latency_s']:.3f} |")
    lines += ["", "| 重复 / 臂 | 逐步 原生→实际（双门与 v2） |", "|---|---|"]
    for row in records:
        details = []
        for decision in row.get("decisions", []):
            step_id = decision["decision_id"].rsplit("_", 1)[-1]
            if decision.get("native_status") == "selected":
                gate = "门中" if decision["gate_hit"] else "门未中"
                details.append(f"{step_id} {decision['native_choice']}→{decision['selected']} "
                               f"({gate}, {decision['monitor_status']})")
            elif decision["selected"] is not None:
                details.append(f"{step_id} {decision['selected']} (单候选, {decision['monitor_status']})")
            else:
                details.append(f"{step_id} {decision['reason']}")
        lines.append(f"| {row['repeat']} / {row['arm']} | {' · '.join(details) or '—'} |")
    lines += [
        "", f"共有 {metrics['first_requests_matching_native']} 个首步请求与冻结 M0 的正文摘要一致。"
        "同状态输入模板和候选完全相同，额外提示 token 为 0。平均输入 token 随两臂轨迹和上下文长度而变，"
        "实际费用记 UNKNOWN。逐步门控、原生动作、投影动作、监测和 token 见 [results.json](results.json)。",
        "",
        {"GO_PREPARE_TIER_P": "可以规划并冻结一份 Tier-P 方案，实际启用须另行决定；本批证据限一个开发组件。",
         "NO_GO_STOP_LOSS": "保留负例，停止以该结果推进正式池；优先定位首步之后的轨迹差异。",
         "INCOMPLETE_EVIDENCE": "保留全部计划分母和停止原因，现有样本不足以判 GO。"}[metrics["decision"]],
        "数据为 BED-BPP 池 2 组件级开发样本。实验沿用合成冻结承载属性，整单可行性与基础模型曝光未知。",
    ]
    return "\n".join(lines) + "\n"


def dry_run(repo):
    with step.offline() as guard:
        plan = load_plan(repo)
        ctx = plan["ctx"]
        pack = public_pack(ctx, plan)
        require(pack["leakage_audit"]["request_body_sha256"] == M0_REQUEST_DIGEST, "START_PACKET_CHANGED")
        raw = read(repo / pool.LIVE / "raw" / f"E3I_{DEV}__R01__{M0}.response.json")
        require(raw["request_body_sha256"] == M0_REQUEST_DIGEST and raw["parse_status"] == "selected"
                and raw["served_model"] == probe.DEFAULT_MODEL and raw["transport_origin"] == "jev",
                "PREFLIGHT_RESPONSE_CHANGED")
        answer = raw["raw_response_json"]["answers"]["next_action"]
        labels = {arm: choose_after_response(ctx, plan, arm, answer["choice"], answer["probabilities"])
                  for arm in (M0, M4)}
        require(labels[M0][0] == "C26" and labels[M4][0] == "C09", "PREFLIGHT_PROJECTION_CHANGED")
        _, _, bundle, _ = episode.decision_inputs(plan["state"], plan["task"], plan["runtime"],
                                                   "E3M_PREFLIGHT", "E3M_PREFLIGHT_D0000")
        candidates = {row["candidate_id"]: row for row in bundle.data["selectable_candidates"]}
        checks = {arm: step.stable_record(plan["state"], candidates[ctx["display_mapping"][label]["candidate_id"]])
                  for arm, (label, _) in labels.items()}
        require(all(row["status"] == "STABLE" for row in checks.values()), "PREFLIGHT_MONITOR_NOT_STABLE")
    return plan, {"plan_digest": digest(plan["frozen"]), "offline_guard": dict(guard), "api_calls": 0,
                  "checked_orders": 4, "reference_choices": {arm: data[0] for arm, data in labels.items()},
                  "post_selection": checks}


def write_preflight(output, plan, proof):
    output.mkdir(parents=True)
    probe._atomic_write_json(output / "config.json", {"plan": plan["frozen"], "preflight": proof})
    probe._atomic_write_text(output / "exp_card.md", card())


def check_preflight(repo, output):
    plan, proof = dry_run(repo)
    require(proof["offline_guard"] == {"credential_reads": 0, "network_attempts": 0}
            and read(output / "config.json") == {"plan": plan["frozen"], "preflight": proof}
            and (output / "exp_card.md").read_text() == card(), "PREFLIGHT_RECORD_CHANGED")
    return plan, proof


def execute(output, plan, proof, transport_factory):
    write_preflight(output, plan, proof)
    raw = output / "raw"
    raw.mkdir()
    # Match the terse platform fingerprint collected by the offline preflight.
    # Unlike step.offline(), this scope leaves the authorized transport enabled.
    with patch.object(platform, "platform", partial(platform.platform, terse=True)):
        records, attempts = run_batch(plan, raw, transport_factory())
    metrics = summarize(plan, records, attempts)
    probe._atomic_write_json(output / "results.json", {"orders": records})
    probe._atomic_write_json(output / "metrics.json", metrics)
    probe._atomic_write_text(output / "summary.md", render(records, metrics))
    return metrics


def analyze(repo, output):
    with step.offline() as guard:
        plan, _ = check_preflight(repo, output)
        records, attempts = run_batch(plan, output / "raw", None)
        metrics = summarize(plan, records, attempts)
        require(read(output / "results.json") == {"orders": records} and read(output / "metrics.json") == metrics
                and (output / "summary.md").read_text() == render(records, metrics), "ARCHIVE_RECOMPUTE_MISMATCH")
    return {"offline_guard": dict(guard), "api_calls": 0, "byte_identical_outputs_checked": True,
            "replayed_requests": attempts, "metrics": metrics}


def main(argv=None):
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
        require(subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip() == BASE,
                "LIVE_BASE_CHANGED")
        plan, proof = check_preflight(repo, (repo / args.preflight).resolve())
        require((repo / "typesafe_api_key.md").is_file(), "MISSING_CREDENTIAL_FILE")
        metrics = execute(output, plan, proof, lambda: e3.build_live_e3_transport(
            plan["config"], api_key_file=repo / "typesafe_api_key.md",
        ))
        print(canonical({key: metrics[key] for key in
                         ("decision", "orders_at_endpoint", "send_reservations", "network_attempts")}))
        return 1 if metrics["decision"] == "INCOMPLETE_EVIDENCE" else 0
    else:
        result = analyze(repo, output)
        print(canonical({key: value for key, value in result.items() if key != "metrics"}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

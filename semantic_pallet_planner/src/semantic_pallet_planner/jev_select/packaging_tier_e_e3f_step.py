"""Frozen E3f single-step paired probe with a hard 12-send experimental budget."""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import contextmanager
from decimal import Decimal
from functools import partial
from pathlib import Path
import platform
import subprocess
from unittest.mock import patch

from . import episode, packaging_remote
from . import packaging_tier_e_e3_episode as e3
from . import packaging_tier_e_e3f_cross_source_diag as diag
from . import packaging_tier_e_memory as memory
from . import packaging_tier_e_probe as probe
from .contracts import DecisionContext, canonical, digest
from .dataset_j4 import offline_dataset_guard
from .transport import outcome

BASE = "3d8fe84f89c22fe7e7a5bd06d41e629a17cc1e4f"
LIVE = diag.OUTPUTS / "EXP_TIER_E_20261210_E3F_STEP_LIVE"
MODEL_DOC = "https://docs.typesafe.ai/models"
REFERENCE_DOC = "https://docs.typesafe.ai/api/system-one"
DATA_IDENTITY = "9cf6d039543df402d04d406f45cd8cff00ee0a5ab49540190662e7f0d18f21de"
LIBRARY_DIGEST = "8634f0a65f9ddac3513f2cdae8ae4a1a169d6fa85ad263b02ab97d0b55bd1d81"
STARTS = {
    "NEW_00100090_controlled_capacity_tight": {
        "source": "00100090", "expected_card": "EXP_FS_FLOOR_FIT_C1_V1",
        "state_digest": "6c57666e90ddf2b369269c20e86ab9540fe81c8c981a66e2f4c7cc69a813d416",
        "pool_digest": "c3b3c8d00a3f50feb7ce6165f60ebdc424b980f1e205a0770f8888779161ef87",
        "display_mapping_digest": "780d510feb69c5fb41045ccfae4ef6bda8571ec25eda78bf2c8aa916cf26595a",
        "fixture_labels": ["C01", "C08"],
    },
    "NEW_00100150_controlled_base": {
        "source": "00100150", "expected_card": "EXP_FS_FLOOR_FIT_P01_V1",
        "state_digest": "af3b529aa8ed28e40ede765e9bf4b506a432d758458af51bc5746701ad891b95",
        "pool_digest": "2289e5b434f889e59e5489c13ee6b1b2026d2348ccaedeb1fba1fc7f8954ed67",
        "display_mapping_digest": "461462ce923f623b548c79c5f2f72e2e3b34592959bfb62f46d45784789e00ad",
        "fixture_labels": ["C01", "C23"],
    },
}
ARMS = ("M0_F0_N", e3.GATED_F1_METHOD)
LOCAL_METHOD = "local_first_test_double"
REPEATS = 3
MAX_SENDS = 12
ROUNDING_MARGIN = Decimal("0.01")
MIN_CLEAR_STRICT = 2
require = probe._require


@contextmanager
def offline():
    # Darwin's full platform fingerprint copies the inherited environment.
    terse_platform = partial(platform.platform, terse=True)
    with offline_dataset_guard() as guard, patch.object(platform, "platform", terse_platform):
        yield guard


class PrefixReady(Exception):
    """Unwind the local replay before D0003 makes any selection."""


def replay_prefix(task, data_identity):
    job = f"{task['task_id']}__{LOCAL_METHOD}"
    decision = f"{job}_D0003"
    config = packaging_remote.load_remote_config(
        data_identity=data_identity, task_digest=digest(task), enabled=True,
    )
    require(config["per_object_top_k"] == 16, "FROZEN_CANDIDATE_TOP_K_CHANGED")
    captured = {}

    def hook(phase, event):
        if phase == "decision_ready" and event["decision_id"] == decision:
            require(event["route"] == "CHOICE_REQUIRED", "FROZEN_ROUTE_CHANGED")
            captured.update(event)
            raise PrefixReady

    try:
        episode.run_episode(task, diag.LocalSelector(LOCAL_METHOD), config, job_id=job,
                            method="jev_no_memory", hook=hook)
    except PrefixReady:
        require(captured["before"]["placed_count"] == 3, "FROZEN_PREFIX_LENGTH_CHANGED")
        return captured
    raise probe.TierEProbeError("FROZEN_D0003_NOT_REACHED", decision)


def selector_for(slot, plan, target, raw_dir, budget, transport=None):
    return e3.TierEE3Selector(
        job_id=slot["slot_id"], task_meta=target["meta"], method_id=slot["arm"],
        config=plan["config"], library=plan["library"], retrieval_cfg=plan["retrieval"],
        raw_dir=raw_dir, budget=budget, transport=transport,
    )


def plan_slots():
    slots = []
    for repeat in range(1, REPEATS + 1):
        for source, task_id in enumerate(STARTS):
            order = ARMS if (repeat + source) % 2 else ARMS[::-1]
            for arm in order:
                slots.append({"slot_id": f"{task_id}__R{repeat:02d}__{arm}", "task_id": task_id,
                              "repeat": repeat, "arm": arm})
    require(len(slots) == MAX_SENDS, "FROZEN_SLOT_COUNT_CHANGED")
    return slots


def build_plan(repo):
    cfg = e3.make_e3_config(
        dry_run=False, allow_network=True, max_sends=MAX_SENDS, max_retries=0,
        task_ids=list(STARTS), methods=ARMS, repeats=REPEATS, library_scope="fs_only",
        exclude_same_source=True, retrieval_preset="G2_gated_compact_full_cross_source",
        experiment_kind="same_state_single_step_cross_source_pair",
        hard_budget_ceiling=MAX_SENDS, stop_condition="One selection per slot. Stop on technical failure. No retry.",
    )
    dataset = e3.load_e3_dataset_bundle(repo, cfg)
    library = memory.build_default_tier_e_library(repo)
    require(dataset["data_identity"] == DATA_IDENTITY and
            library["library_digest"] == LIBRARY_DIGEST, "FROZEN_INPUT_IDENTITY_CHANGED")
    retrieval = diag.retrieval_config(0.86)
    require(retrieval["exclude_same_source"] and retrieval["library_scope"] == "fs_only"
            and memory.TIER_E_FEATURE_WEIGHTS == diag.WEIGHTS, "FROZEN_RETRIEVAL_CHANGED")
    plan = {"config": cfg, "retrieval": retrieval, "library": library, "targets": {}}
    starts = {}
    slots = plan_slots()
    for task in dataset["selected_tasks"]:
        task_id = task["task_id"]
        event = replay_prefix(task, dataset["data_identity"])
        recorded = STARTS[task_id]
        context = DecisionContext.from_dict(event["context"])
        ctx = context.data
        require(digest(event["before"]) == recorded["state_digest"]
                and event["bundle"]["selectable_digest"] == recorded["pool_digest"]
                and digest(ctx["display_mapping"]) == recorded["display_mapping_digest"],
                "FROZEN_PREFIX_POOL_OR_DISPLAY_CHANGED", task_id)
        source_meta = dataset["task_metadata"][task_id]
        require(recorded["source"] == source_meta["source_order_key"], "FROZEN_SOURCE_CHANGED", task_id)
        geometry = diag.floor_geometry(ctx["model_state"], ctx["criteria"])
        fit = {row["candidate_id"]: set(row["fit_ids"]) for row in geometry["actions"] if row["status"] == "VALUE"}
        strict = diag.strict_pairs(ctx["criteria"], fit)
        cand_by_id = {row["candidate_id"]: row for row in event["bundle"]["selectable_candidates"]}
        candidates = {label: cand_by_id[row["candidate_id"]] for label, row in ctx["display_mapping"].items()}
        require(all(row["candidate_digest"] == digest(candidates[label])
                    for label, row in ctx["display_mapping"].items()), "INVALID_CANDIDATE_BINDING", task_id)
        target = {"context": context, "state": event["before"], "candidates": candidates,
                  "meta": source_meta, "strict": set(strict), "fit": fit, "requests": {}}
        for arm in ARMS:
            slot = next(row for row in slots if row["task_id"] == task_id and row["arm"] == arm)
            local = selector_for(slot, plan, target, None, None)
            target["requests"][arm] = local._build_and_audit_choice_request(context, decision_id=slot["slot_id"])
        m0, m3 = (target["requests"][arm] for arm in ARMS)
        ret = m3["retrieval_audit"]
        require(m0["injected_entries"] == [] and ret["selected_card_ids"] == [recorded["expected_card"]]
                and ret["injection_nonempty"] and m3["is_cross_source_hit"], "FROZEN_EXPECTED_CROSS_SOURCE_HIT_MISSING", task_id)
        labels = list(ctx["criteria"])
        require(all(list(req["request_body"]["questions"]["next_action"]["criteria"]) == labels
                    and req["leakage_audit"]["passed"] for req in (m0, m3)),
                "FROZEN_DISPLAY_ORDER_OR_LEAKAGE_CHANGED", task_id)
        starts[task_id] = {
            **recorded, "record_id": event["decision_id"], "display_mapping": ctx["display_mapping"],
            "display_order": labels,
            "prefix_state": event["before"], "source_tags": source_meta["source_tags"],
            "strict_floor_pairs": [list(pair) for pair in strict],
            "candidate_count": len(labels),
            "request_audits": {arm: target["requests"][arm]["leakage_audit"] for arm in ARMS},
            "retrieval_audit": ret,
        }
        plan["targets"][task_id] = target
    plan["frozen"] = {
        "experiment": cfg, "base_git_commit": BASE, "runner_sha256": digest(Path(__file__).read_text()),
        "data_identity": dataset["data_identity"], "library_digest": library["library_digest"],
        "retrieval": retrieval, "feature_weights": memory.TIER_E_FEATURE_WEIGHTS,
        "starts": starts, "slots": slots,
        "clear_top_margin_above": float(ROUNDING_MARGIN), "min_clear_stable_strict_flips": MIN_CLEAR_STRICT,
        "official_api_docs": {"model": MODEL_DOC, "reference": REFERENCE_DOC, "accessed": "2026-12-10"},
    }
    return plan


def stable_record(state, candidate):
    return {key: value for key, value in diag.assess_action(state, candidate).items() if key != "duration_s"}


def dry_run(repo):
    with offline() as guard:
        plan = build_plan(repo)
        checks = {}
        for task_id, target in plan["targets"].items():
            # Choose from the frozen diagnostic labels, then validate the exact selected actions.
            start = plan["frozen"]["starts"][task_id]
            labels = tuple(start["fixture_labels"])
            require(labels in target["strict"], "DRY_RUN_STRICT_PAIR_CHANGED", task_id)
            checks[task_id] = {}
            for arm, label in zip(ARMS, labels):
                assessment = stable_record(target["state"], target["candidates"][label])
                require(assessment["status"] == "STABLE", "DRY_RUN_SELECTED_ACTION_NOT_STABLE", task_id)
                checks[task_id][arm] = {"fixture_choice": label, "post_selection": assessment}
        return plan, {"plan_digest": digest(plan["frozen"]), "checked_slots": MAX_SENDS,
                      "offline_guard": dict(guard), "api_calls": 0, "checks": checks}


def classify_choice(target, label):
    dominated = any(label == low for low, _ in target["strict"])
    if label not in target["fit"]:
        return "NONFLOOR"
    return "DOMINATED_FLOOR" if dominated else "UNDOMINATED_FLOOR"


def inspect_slot(slot, plan, raw_dir):
    target = plan["targets"][slot["task_id"]]
    slot_id = slot["slot_id"]
    expected = target["requests"][slot["arm"]]
    req_path = raw_dir / f"{slot_id}.request.json"
    resp_path = raw_dir / f"{slot_id}.response.json"
    require(req_path.exists() or not resp_path.exists(), "RAW_RESPONSE_WITHOUT_REQUEST", slot_id)
    if not req_path.exists():
        return {**slot, "status": "NOT_RUN"}
    req = diag.read_json(req_path)
    probe.assert_desensitized_artifact(req)
    require(req["slot_id"] == slot_id and req["method_id"] == slot["arm"]
            and req["task_id"] == slot["task_id"] and req["request_body"] == expected["request_body"]
            and req["request_body_sha256"] == expected["leakage_audit"]["request_body_sha256"]
            and req["leakage_audit"] == expected["leakage_audit"]
            and req["retrieval_audit"] == expected["retrieval_audit"]
            and req["is_cross_source_hit"] == expected["is_cross_source_hit"],
            "RAW_REQUEST_AUDIT_CHANGED", slot_id)
    if not resp_path.exists():
        return {**slot, "status": "UNKNOWN_SEND"}
    raw = diag.read_json(resp_path)
    probe.assert_desensitized_artifact(raw)
    require(raw["slot_id"] == slot_id and raw["method_id"] == slot["arm"]
            and raw["task_id"] == slot["task_id"] and raw["request_body_sha256"] == req["request_body_sha256"],
            "RAW_RESPONSE_BINDING_CHANGED", slot_id)
    if raw["parse_status"] != "selected":
        return {**slot, "status": raw["parse_status"], "error": raw["error"],
                "network_attempted": raw["network_attempted"], "http_status": raw["http_status"],
                "error_stage": raw["error_stage"]}
    ctx = target["context"].data
    parsed = probe.parse_choice_transport_outcome(
        outcome("OK", canonical(raw["raw_response_json"]).encode(), http_status=raw["http_status"]),
        criteria_labels=list(ctx["criteria"]), display_mapping=ctx["display_mapping"],
    )
    fields = ("parse_status", "served_model", "selected_display_id", "selected_candidate_id",
              "selected_candidate_digest", "selected_probability", "confidence", "usage")
    require(all(parsed[key] == raw[key] for key in fields), "RAW_RESPONSE_REPARSE_CHANGED", slot_id)
    label = parsed["selected_display_id"]
    answer = parsed["raw_response_json"]["answers"]["next_action"]
    probs = answer["probabilities"]
    leader = Decimal(str(probs[label]))
    runner = max(Decimal(str(value)) for option, value in probs.items() if option != label)
    return {
        **slot, "status": "selected", "choice": label, "candidate_id": parsed["selected_candidate_id"],
        "choice_category": classify_choice(target, label), "confidence": parsed["confidence"],
        "probabilities": probs, "top_margin": float(leader - runner), "usage": parsed["usage"],
        "network_attempted": raw["network_attempted"], "http_status": raw["http_status"],
        "transport_origin": raw["transport_origin"],
        "v2": stable_record(target["state"], target["candidates"][label]),
    }


def pair_result(left, right, strict):
    if left["status"] != "selected" or right["status"] != "selected":
        return {"classification": "INCOMPLETE"}
    old, new = left["choice"], right["choice"]
    changed = old != new
    relation = ("STRICT_GAIN" if (old, new) in strict else
                "STRICT_LOSS" if (new, old) in strict else "OTHER_CHANGE" if changed else "SAME_LABEL")
    a, b = left["probabilities"], right["probabilities"]
    ambiguous = changed and any(Decimal(str(row["top_margin"])) <= ROUNDING_MARGIN for row in (left, right))
    classification = "ROUNDING_SENSITIVE" if ambiguous else relation
    both_stable = all(row["v2"]["status"] == "STABLE" for row in (left, right))
    return {
        "classification": classification, "floor_relation": relation, "label_changed": changed,
        "both_v2_stable": both_stable,
        "clear_stable_strict_flip": classification == "STRICT_GAIN" and both_stable,
        "delta_probability": {key: float(Decimal(str(b[key])) - Decimal(str(a[key]))) for key in a},
        "m0_choice": old, "m3_choice": new,
    }


def summarize(plan, rows):
    counts = Counter(row["status"] for row in rows)
    summary = {"planned_slots": MAX_SENDS, "reserved_slots": MAX_SENDS - counts["NOT_RUN"],
               "actual_network_attempts_flagged": sum(row.get("network_attempted") is True for row in rows),
               "unknown_network_outcomes": sum(row["status"] == "UNKNOWN_SEND" or (
                   row["status"] != "NOT_RUN" and row.get("network_attempted") is None) for row in rows),
               "max_retries": 0, "slot_statuses": dict(counts),
               "v2_statuses": dict(Counter(row["v2"]["status"] for row in rows if row["status"] == "selected")),
               "tokens": {key: sum((row.get("usage") or {}).get(key, 0) for row in rows)
                          for key in ("input_tokens", "output_tokens")},
               "by_task": {}}
    for task_id, target in plan["targets"].items():
        by_repeat_arm = {(row["repeat"], row["arm"]): row for row in rows if row["task_id"] == task_id}
        pairs = [{**pair_result(by_repeat_arm[rep, ARMS[0]], by_repeat_arm[rep, ARMS[1]], target["strict"]),
                  "repeat": rep} for rep in range(1, REPEATS + 1)]
        complete = [pair for pair in pairs if pair["classification"] != "INCOMPLETE"]
        clear = sum(pair.get("clear_stable_strict_flip", False) for pair in pairs)
        summary["by_task"][task_id] = {
            "completed_pairs": len(complete),
            "m0_categories": dict(Counter(by_repeat_arm[rep, ARMS[0]].get("choice_category", "NOT_SELECTED")
                                          for rep in range(1, REPEATS + 1))),
            "label_flips": sum(pair["label_changed"] for pair in complete),
            "rounding_sensitive_flips": sum(pair["classification"] == "ROUNDING_SENSITIVE" for pair in complete),
            "clear_stable_strict_flips": clear,
            "label_flip_rate": sum(pair["label_changed"] for pair in complete) / len(complete) if complete else None,
            "clear_stable_strict_flip_rate": clear / len(complete) if complete else None,
            "pairs": pairs,
        }
    qualified = [task_id for task_id, row in summary["by_task"].items()
                 if row["clear_stable_strict_flips"] >= MIN_CLEAR_STRICT]
    summary["fast_fail"] = ({"recommendation": "TARGETED_SINGLE_SOURCE_CLOSED_LOOP", "tasks": qualified}
                            if qualified else {"recommendation": "PREPARE_UNSEEN_JN4" if counts["selected"] == MAX_SENDS
                                               else "INCOMPLETE_EVIDENCE", "tasks": []})
    return summary


def render_summary(plan, rows, metrics):
    lines = [
        "# Tier-E E3f 跨源 F-S 单步配对",
        "",
        f"已暴露来源（EXPOSED_EXPLORATION）。基线 `{BASE[:9]}`，模型 `{probe.DEFAULT_MODEL}`。"
        "两臂共用原生 v2 前缀、候选池和展示映射，M3 联合加入公开地板特征与跨源 F-S 经验。"
        "每个槽只作一次选择和选后 v2 检查，整单终值未测。",
        "",
        f"计划 {MAX_SENDS} 槽，已保留发送位 {metrics['reserved_slots']}，传输记录网络尝试 "
        f"{metrics['actual_network_attempts_flagged']}，发送结果不明 {metrics['unknown_network_outcomes']}，重试 0。"
        f"输入 / 输出 token 为 {metrics['tokens']['input_tokens']} / {metrics['tokens']['output_tokens']}，实扣 UNKNOWN。",
        "",
        "| 来源 | 完成配对 | M0 严格被支配地板位 | M0 未被支配地板位 / 非地板 | 标签改选 | 两位小数敏感 | 明确且双臂 v2 STABLE 的严格翻盘 |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for task_id, row in metrics["by_task"].items():
        source = plan["frozen"]["starts"][task_id]["source"]
        categories = row["m0_categories"]
        m0_selected = REPEATS - categories.get("NOT_SELECTED", 0)
        lines.append(f"| {source} | {row['completed_pairs']}/{REPEATS} | "
                     f"{categories.get('DOMINATED_FLOOR', 0)}/{m0_selected} | "
                     f"{categories.get('UNDOMINATED_FLOOR', 0)} / {categories.get('NONFLOOR', 0)} | "
                     f"{row['label_flips']}/{row['completed_pairs']} | {row['rounding_sensitive_flips']} | "
                     f"{row['clear_stable_strict_flips']}/{row['completed_pairs']} |")
    lines += ["", "### 各重复的概率与选后稳定性", "",
              "改选只有在两臂首选各自领先次席超过 0.01 时才计为明确。"
              "严格翻盘要求 M3 同箱、同朝向，且地板还能容纳的可见箱集合严格扩大。",
              "",
              "| 来源 / 重复 | M0→M3 | 原首选概率 M0→M3 | M3 首选概率 M0→M3 | 首选领先次席 M0 / M3 | 判别 | v2 M0 / M3 |",
              "|---|---|---|---|---|---|---|"]
    for task_id, row in metrics["by_task"].items():
        source = plan["frozen"]["starts"][task_id]["source"]
        task_rows = {(slot["repeat"], slot["arm"]): slot for slot in rows if slot["task_id"] == task_id}
        for pair in row["pairs"]:
            repeat = pair["repeat"]
            a, b = (task_rows[repeat, arm] for arm in ARMS)
            if pair["classification"] == "INCOMPLETE":
                lines.append(f"| {source} / {repeat} | {a['status']}→{b['status']} | — | — | — | INCOMPLETE | — |")
                continue
            old, new = a["choice"], b["choice"]
            pa, pb = a["probabilities"], b["probabilities"]
            lines.append(f"| {source} / {repeat} | {old}→{new} | {pa[old]:g}→{pb[old]:g} | "
                         f"{pa[new]:g}→{pb[new]:g} | {a['top_margin']:g} / {b['top_margin']:g} | "
                         f"{pair['classification']} | {a['v2']['status']} / {b['v2']['status']} |")
    lines.extend(["", "各槽完整分布在 [results.json](results.json)，逐标签配对概率差在 [metrics.json](metrics.json)。"])
    recommendation = metrics["fast_fail"]
    if recommendation["recommendation"] == "TARGETED_SINGLE_SOURCE_CLOSED_LOOP":
        tasks = "、".join(recommendation["tasks"])
        action = f"建议另行授权 `{tasks}` 的精准单源闭环，验证首步严格改选能否改善紧凑度终值。"
    elif recommendation["recommendation"] == "PREPARE_UNSEEN_JN4":
        action = "两个来源均未达到三对中至少两次明确稳定的严格翻盘。建议转向独立未见来源 JN4 的准备工作。"
    else:
        action = "配对分母未完成，证据不足以判断下一步。已记录失败和未运行槽。"
    lines.extend(["", f"**Fast-Fail。** {action}", "", f"[TypeSafe System One API]({REFERENCE_DOC}) · [模型]({MODEL_DOC})"])
    return "\n".join(lines) + "\n"


def render_card():
    return (
        "# E3f 单步实验卡\n\n"
        "假设：跨源 F-S 经验与公开地板特征能纠正同状态下 Jev 选择的严格被支配地板位。"
        "两处已暴露原生 D0003 同状态、同池、同展示，比较 M0_F0_N 与 M3_GatedF1E。"
        "两臂发送顺序按重复与来源交错。每源三对，总上限 12 次，零重试。"
        "每槽只做首步选择和选后 v2 检查，技术错误停批。"
        "领先次席超过 0.01 的同箱同朝向严格增益，且两臂 v2 STABLE，计为一次明确翻盘。"
        "一个来源至少两次明确翻盘才建议后续单源闭环；否则准备独立未见来源 JN4。\n"
    )


def write_results(output, plan, rows):
    metrics = summarize(plan, rows)
    probe._atomic_write_json(output / "results.json", {"slots": rows})
    probe._atomic_write_json(output / "metrics.json", metrics)
    probe._atomic_write_text(output / "summary.md", render_summary(plan, rows, metrics))
    return metrics


def collect_slots(output, plan):
    slots = plan["frozen"]["slots"]
    raw_dir = output / "raw"
    expected_files = {f"{slot['slot_id']}.{kind}.json" for slot in slots for kind in ("request", "response")}
    require(raw_dir.is_dir() and set(path.name for path in raw_dir.iterdir()) <= expected_files,
            "UNPLANNED_RAW_ARTIFACT")
    return [inspect_slot(slot, plan, raw_dir) for slot in slots]


def execute(output, plan, receipt, transport_factory):
    output.mkdir(parents=True)
    raw_dir = output / "raw"
    raw_dir.mkdir()
    probe._atomic_write_json(output / "config.json", {"plan": plan["frozen"], "preflight": receipt})
    probe._atomic_write_text(output / "exp_card.md", render_card())
    transport = transport_factory()
    budget = e3._SharedBudgetState(max_sends=MAX_SENDS, existing_slot_ids=set())
    rows = []
    for slot in plan["frozen"]["slots"]:
        if budget.batch_stopped_early:
            rows.append({**slot, "status": "NOT_RUN"})
            continue
        target = plan["targets"][slot["task_id"]]
        runner = selector_for(slot, plan, target, raw_dir, budget, transport)
        runner.select(target["context"], decision_id=slot["slot_id"])
        with offline():
            row = inspect_slot(slot, plan, raw_dir)
        rows.append(row)
        if row.get("v2", {}).get("status") in {"ERROR", "PHYSICAL_REJECTED"}:
            budget.batch_stopped_early = True
    return write_results(output, plan, rows)


def verify_preflight(repo, output):
    plan, receipt = dry_run(repo)
    require(diag.read_json(output / "config.json") == {"plan": plan["frozen"], "preflight": receipt},
            "PREFLIGHT_BINDING_CHANGED")
    require(receipt["offline_guard"] == {"credential_reads": 0, "network_attempts": 0},
            "PREFLIGHT_NOT_OFFLINE")
    return plan, receipt


def analyze(repo, output):
    with offline() as guard:
        plan, _ = verify_preflight(repo, output)
        rows = collect_slots(output, plan)
        metrics = summarize(plan, rows)
        require(diag.read_json(output / "results.json") == {"slots": rows}, "RESULTS_RECOMPUTE_MISMATCH")
        require(diag.read_json(output / "metrics.json") == metrics, "METRICS_RECOMPUTE_MISMATCH")
        require((output / "summary.md").read_text() == render_summary(plan, rows, metrics),
                "SUMMARY_RECOMPUTE_MISMATCH")
    return {"metrics": metrics, "offline_guard": dict(guard), "api_calls": 0, "byte_identical_inputs_checked": True}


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
        parser.error("Live authorization options apply only to live.")
    if args.mode == "dry-run":
        plan, receipt = dry_run(repo)
        output.mkdir(parents=True)
        probe._atomic_write_json(output / "config.json", {"plan": plan["frozen"], "preflight": receipt})
        probe._atomic_write_text(output / "exp_card.md", render_card())
        print(canonical(receipt))
    elif args.mode == "live":
        if args.authorize_live_sends != MAX_SENDS or not args.preflight or output != repo / LIVE or output.exists():
            parser.error("Live requires explicit authorization for 12 sends, a verified preflight, and the new registered directory.")
        require(subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip() == BASE,
                "LIVE_BASE_CHANGED")
        plan, receipt = verify_preflight(repo, (repo / args.preflight).resolve())
        require((repo / "typesafe_api_key.md").is_file(), "MISSING_CREDENTIAL_FILE")
        metrics = execute(output, plan, receipt, lambda: e3.build_live_e3_transport(
            plan["config"], api_key_file=repo / "typesafe_api_key.md",
        ))
        print(canonical({key: metrics[key] for key in ("reserved_slots", "actual_network_attempts_flagged", "slot_statuses", "v2_statuses")}))
        return 0 if metrics["slot_statuses"] == {"selected": MAX_SENDS} else 1
    else:
        print(canonical(analyze(repo, output)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

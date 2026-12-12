"""E3i paired Jev probe on three authorized BED-BPP development prefixes."""
from __future__ import annotations

import argparse
from collections import Counter
import json
import mmap
from pathlib import Path
import re
import subprocess

from . import dataset_packaging, episode, packaging_remote
from . import packaging_tier_e_e3_episode as e3
from . import packaging_tier_e_e3f_cross_source_diag as diag
from . import packaging_tier_e_e3f_step as step
from . import packaging_tier_e_e3h_bedbpp_holdout_audit as holdout
from . import packaging_tier_e_memory as memory
from . import packaging_tier_e_probe as probe
from .contracts import DecisionContext, canonical, digest

BASE = "a9c34d7d710742f78522c0d096f1854db94674c5"
LIVE = diag.OUTPUTS / "EXP_TIER_E_20261210_E3I_POOL2_STEP_LIVE"
POOL2 = holdout.OUTPUT / "pool2_tier_e_development.json"
ARCHIVE = holdout.OUTPUT / "metrics.json"
SEALED_INPUTS = {
    POOL2: "cd820c624f38ba53f43ad11ea9bc2d4b686a8aa157f1080f746cd5afa6ca0f0f",
    ARCHIVE: "89abaf444bfcd01ac7f7c48b2d53703389dba853ef5783ed7ce46bc23b236915",
}
TARGETS = {
    "00100555": (2, "EXP_FS_FLOOR_FIT_P01_V1", ("C48", "C15")),
    "00102102": (3, "EXP_FS_FLOOR_FIT_C1_V1", ("C03", "C43")),
    "00101121": (4, "EXP_FS_FLOOR_FIT_P01_V1", ("C15", "C42")),
}
MAX_SENDS = 18
ARMS = step.ARMS
REPEATS = 3
KEY_PREFIX = re.compile(rb'"[0-9]{8}": \{"item_sequence":')
require = probe._require
read = diag.read_json


def authorize_targets(ids, formal_ids, development_ids, history):
    ids = set(ids)
    require(ids == set(TARGETS) and ids <= set(development_ids), "UNAUTHORIZED_E3I_TARGETS")
    require(not ids & (set(formal_ids) | set(history)), "TARGET_INTERSECTS_HOLDOUT_OR_HISTORY")
    holdout.assert_isolation(list(formal_ids), list(development_ids), set(history))


def split_metadata(repo):
    """Rebuild exclusions from the sealed historical component index alone."""
    rel = holdout.HISTORY / "source_audit.json"
    require(holdout.file_sha(repo / rel) == holdout.INPUT_SHA[rel], "HISTORICAL_COMPONENT_INDEX_CHANGED")
    audit = read(repo / rel)
    components = {
        row["component"]: holdout.Component(
            row["component"], tuple(row["raw_keys"]), tuple(row["identities"]),
            row["exposure_status"], audit["descriptors"][row["component"]]["item_count"],
        )
        for row in audit["components"]
    }
    formal, development, history, _ = holdout.split_components(components)
    require((len(formal), len(development), len(history)) == (6, 12, 126), "FROZEN_SPLIT_DENOMINATOR_CHANGED")
    return components, [row.component_id for row in formal], [row.component_id for row in development], history


def load_target_order(corpus, entry):
    """Decode just one allowlisted order from the immutable BED-BPP serialization."""
    key = entry["representative_raw_key"]
    require(entry["component_id"] in TARGETS and key == entry["component_id"], "UNAUTHORIZED_RAW_ORDER")
    marker = f'"{key}": {{"item_sequence":'.encode()
    with corpus.open("rb") as stream, mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ) as data:
        start = data.find(marker)
        require(start >= 0 and data.find(marker, start + len(marker)) == -1, "AMBIGUOUS_RAW_TARGET")
        following = KEY_PREFIX.search(data, start + len(marker))
        end = following.start() if following else len(data)
        order, _ = json.JSONDecoder().raw_decode(data[start + len(key) + 4:end].decode("utf-8"))
    require(digest(order) == entry["representative_order_digest"], "AUTHORIZED_RAW_ORDER_CHANGED", key)
    return order


def replay_prefix(task, identity, ordinal):
    decision_id = f"{task['task_id']}_D{ordinal:04d}"
    cfg = packaging_remote.load_remote_config(data_identity=identity, task_digest=digest(task), enabled=True)
    require(cfg["per_object_top_k"] == 16 and cfg["display_order_seed"] == probe.DEFAULT_DISPLAY_ORDER_SEED,
            "CANDIDATE_OR_DISPLAY_CONFIG_CHANGED")
    capture = {}

    def hook(phase, event):
        if phase == "decision_ready" and event["decision_id"] == decision_id:
            require(event["route"] == "CHOICE_REQUIRED", "FROZEN_ROUTE_CHANGED", decision_id)
            capture.update(event)
            raise step.PrefixReady

    try:
        episode.run_episode(task, diag.LocalSelector(holdout.LOCAL_METHOD), cfg, job_id=task["task_id"],
                            method="jev_no_memory", hook=hook)
    except step.PrefixReady:
        return capture
    raise probe.TierEProbeError("FROZEN_PREFIX_NOT_REACHED", decision_id)


def planned_slots():
    return [{"slot_id": f"E3I_{cid}__R{repeat:02d}__{arm}", "task_id": f"E3H_DEV_{cid}",
             "repeat": repeat, "arm": arm}
            for repeat in range(1, REPEATS + 1)
            for pos, cid in enumerate(TARGETS)
            for arm in (ARMS if (repeat + pos) % 2 else ARMS[::-1])]


def requests_for(ctx, cfg, gate, library, tags, expected_card):
    state, criteria = ctx["model_state"], ctx["criteria"]
    base = ctx["request_body"]
    query = memory.query_from_online_public(state, criteria, route=ctx["route"])
    injected, audit = memory.retrieve_experience(query, library, gate, excluded_sources=tags,
                                                  public_criteria=criteria)
    require(audit["selected_card_ids"] == [expected_card] and audit["injection_nonempty"]
            and audit["floor_geometry_gate"]["passed"], "EXPECTED_GATED_HIT_CHANGED")
    card = next(card for card in library["cards"] if card["card_id"] == expected_card)
    require(not set(tags) & e3._card_source_tags(card), "SAME_SOURCE_EXPERIENCE_FORBIDDEN")
    enriched = probe.enrich_public_criteria_with_2d_floor_features(state, criteria)

    def request(features, entries):
        return memory.inject_into_public_request_state(state, features, route=ctx["route"], model=cfg["model"],
                                                       injected_entries=entries, max_request_bytes=cfg["max_request_bytes"])
    variant = request(enriched, injected)
    require(base == request(criteria, []) and state["memories"] == [], "M0_BASELINE_CHANGED")
    labels = list(criteria)
    require(list(base["questions"]["next_action"]["criteria"]) ==
            list(variant["questions"]["next_action"]["criteria"]) == labels, "DISPLAY_ORDER_CHANGED")

    def pack(body, ref, retrieval=None):
        return {"request_body": body, "retrieval_audit": retrieval,
                "is_cross_source_hit": True if retrieval else None,
                "nonhit_byte_equal_to_f1_n": None, "nonhit_byte_equal_to_f0_n": None,
                "f1_feature_summary": None if retrieval is None else {
                    "floor_candidate_count": sum(row["pose"]["z_base_mm"] == 0 for row in enriched.values()),
                    "nonfloor_candidate_count": sum(row["pose"]["z_base_mm"] > 0 for row in enriched.values()),
                    "nonfloor_all_fit_null": all(row["features"]["visible_buffer_floor_fit_count"] is None
                                                   for row in enriched.values() if row["pose"]["z_base_mm"] > 0),
                },
                "leakage_audit": probe.audit_request_body_zero_leakage(
                    body, expected_criteria_labels=labels, reference_no_memory_body=ref,
                    base_f0_body=base if retrieval else None, max_request_bytes=cfg["max_request_bytes"],
                )}
    return {ARMS[0]: pack(base, base), ARMS[1]: pack(variant, request(enriched, []), audit)}, enriched


def archive_breakdown(archive):
    groups = []
    for low, high in holdout.BANDS:
        orders = [order for order in archive["development_orders"] if low <= order["planned_items"] <= high]
        rows = [row for order in orders for row in order["steps"]]
        negatives = Counter(row["classification"] for row in rows if not row["legal_trigger"])
        misses = [card["score"] for row in rows if row["classification"] == "REJECTED_LOW_SIMILARITY"
                  for card in row["card_evaluations"] if card["reject_reason"] == "REJECTED_LOW_SIMILARITY"]
        groups.append({"band": f"{low}–{high}", "orders": len(orders), "steps": len(rows),
                       "choice_steps": sum(row["route"] == "CHOICE_REQUIRED" for row in rows),
                       "legal": sum(row["legal_trigger"] for row in rows), "negative_reasons": dict(negatives),
                       "low_similarity_scores": misses,
                       "orders_with_trigger": sum(any(row["legal_trigger"] for row in order["steps"]) for order in orders)})
    return groups


def build_plan(repo):
    for relative, sha in SEALED_INPUTS.items():
        require(holdout.file_sha(repo / relative) == sha, "E3H_ARCHIVE_CHANGED", relative.as_posix())
    pool, archive = read(repo / POOL2), read(repo / ARCHIVE)
    entries = {row["component_id"]: row for row in pool["orders"]}
    components, formal, development, history = split_metadata(repo)
    require(pool["pool"] == holdout.DEVELOPMENT and list(entries) == development
            and set(pool["recorded_exposure_and_test_component_ids"]) == history, "E3H_DEVELOPMENT_POOL_CHANGED")
    authorize_targets(TARGETS, formal, development, history)
    # The raw corpus is searched for the three sealed order slices only; the
    # formal pool manifest and formal source-order objects are never loaded.
    archived_starts = {row["decision_id"]: row for order in archive["development_orders"] for row in order["steps"]}
    cfg = e3.make_e3_config(
        dry_run=False, allow_network=True, max_sends=MAX_SENDS, max_retries=0,
        task_ids=[f"E3H_DEV_{cid}" for cid in TARGETS], methods=ARMS, repeats=REPEATS, library_scope="fs_only",
        exclude_same_source=True, retrieval_preset="G2_gated_compact_full_cross_source",
        experiment_kind="pool2_same_state_single_step_cross_source_pair", hard_budget_ceiling=MAX_SENDS,
        stop_condition="One choice per frozen slot; stop on technical failure; zero retries.",
    )
    gate = diag.retrieval_config(.86) | {"max_upper_geometry_advantage": 0.0}
    library = memory.build_default_tier_e_library(repo)
    require(library["library_digest"] == archive["library_digest"] and gate == archive["gate_config"],
            "GATE_OR_TRAINING_LIBRARY_CHANGED")
    require(all(card["private_provenance"]["original_order"] in
                {alias for cid in history for alias in components[cid].identities}
                for card in memory._select_library_cards(library, "fs_only")[0]), "NONHISTORICAL_CARD")
    spec = dataset_packaging.packaging_spec()
    src_cfg = read(repo / "semantic_pallet_dataset_v1/configs/mvd_v0.1.json")
    weights = read(repo / "semantic_pallet_dataset_v1/statistics/dataset_summary.json")["weight_class_thresholds_kg"]
    normalizer = holdout.load_normalizer(repo)
    plan = {"config": cfg, "library": library, "retrieval": gate, "targets": {}}
    starts = {}
    for cid, (ordinal, card, fixture_pair) in TARGETS.items():
        holdout.authorize_development(cid, {holdout.FORMAL: {"orders": [{"component_id": key} for key in formal]},
                                             holdout.DEVELOPMENT: pool})
        entry = entries[cid]
        order = load_target_order(repo / holdout.RAW, entry)
        task = holdout.development_task(entry, order, spec, src_cfg, weights, normalizer)
        event = replay_prefix(task, digest(pool), ordinal)
        ctx = DecisionContext.from_dict(event["context"])
        archived = archived_starts[event["decision_id"]]
        mapping = ctx.data["display_mapping"]
        hashes = {"state_digest": digest(event["before"]), "pool_digest": event["bundle"]["selectable_digest"],
                  "display_mapping_digest": digest(mapping)}
        require(all(archived[key] == sha for key, sha in hashes.items())
                and archived["legal_trigger"] and archived["cards"] == [card], "E3H_PREFIX_OR_DISPLAY_CHANGED", cid)
        aliases = set(components[cid].identities)
        tags = sorted(aliases | {cid, f"BEDBPP_COMPONENT_{cid}"} | {f"SG_{alias}" for alias in aliases})
        requests, enriched = requests_for(ctx.data, cfg, gate, library, tags, card)
        criteria = ctx.data["criteria"]
        fit = {row["candidate_id"]: set(row["fit_ids"]) for row in diag.floor_geometry(ctx.data["model_state"], criteria)["actions"]
               if row["status"] == "VALUE"}
        strict = diag.strict_pairs(criteria, fit)
        require(fixture_pair in strict, "EXPECTED_STRICT_PAIR_CHANGED", cid)
        candidate_ids = {row["candidate_id"]: row for row in event["bundle"]["selectable_candidates"]}
        candidates = {label: candidate_ids[row["candidate_id"]] for label, row in mapping.items()}
        require(all(digest(candidates[label]) == row["candidate_digest"] for label, row in mapping.items()),
                "CANDIDATE_BINDING_CHANGED", cid)
        task_id = task["task_id"]
        plan["targets"][task_id] = {"context": ctx, "state": event["before"], "strict": set(strict),
                                     "fit": fit, "enriched": enriched, "candidates": candidates, "requests": requests}
        starts[task_id] = {"component_id": cid, "decision_id": event["decision_id"], **hashes,
                           "display_order": list(criteria), "display_mapping": mapping,
                           "prefix": event["before"], "candidate_count": len(mapping),
                           "expected_card": card, "strict_pair_fixture": list(fixture_pair),
                           "strict_floor_pairs": [list(pair) for pair in strict],
                           "request_audits": {arm: pack["leakage_audit"] for arm, pack in requests.items()},
                           "gated_retrieval": requests[ARMS[1]]["retrieval_audit"],
                           "injected_public_entries": requests[ARMS[1]]["request_body"]["state"]["memories"]}
    slots = planned_slots()
    require(len({slot["slot_id"] for slot in slots}) == MAX_SENDS, "SLOT_COUNT_CHANGED")
    plan["frozen"] = {"experiment": cfg, "base_git_commit": BASE, "runner_sha256": holdout.file_sha(Path(__file__)),
                      "development_pool_digest": digest(pool), "source_inputs": {rel.as_posix(): sha for rel, sha in SEALED_INPUTS.items()},
                      "isolation": {"development_components": list(TARGETS), "formal_intersection": 0,
                                    "historical_intersection": 0, "formal_order_objects_loaded": 0,
                                    "formal_replays": 0, "formal_candidate_enumerations": 0},
                      "library_digest": library["library_digest"], "retrieval": gate, "starts": starts,
                      "e3h_breakdown": archive_breakdown(archive), "slots": slots,
                      "api_docs": {"contract": step.REFERENCE_DOC, "model": step.MODEL_DOC, "accessed": "2026-12-10"}}
    return plan

class FrozenSelector(e3.TierEE3Selector):
    def __init__(self, request_pack, **kwargs):
        super().__init__(**kwargs)
        self.request_pack = request_pack

    def _build_and_audit_choice_request(self, context, *, decision_id):
        require(decision_id == self.job_id, "UNPLANNED_DECISION")
        return self.request_pack


def selector_for(slot, plan, target, raw_dir, budget, transport):
    return FrozenSelector(
        target["requests"][slot["arm"]], job_id=slot["slot_id"],
        task_meta={"task_id": slot["task_id"], "source_tags": []}, method_id=slot["arm"],
        config=plan["config"], library=plan["library"], retrieval_cfg=plan["retrieval"],
        raw_dir=raw_dir, budget=budget, transport=transport,
    )


def dry_run(repo):
    with step.offline() as guard:
        plan = build_plan(repo)
        checks = {}
        for task_id, target in plan["targets"].items():
            pair = plan["frozen"]["starts"][task_id]["strict_pair_fixture"]
            checks[task_id] = {}
            for arm, label in zip(ARMS, pair):
                assessment = step.stable_record(target["state"], target["candidates"][label])
                require(assessment["status"] == "STABLE", "REFERENCE_ACTION_NOT_STABLE", task_id)
                checks[task_id][arm] = {"label": label, "post_selection": assessment}
        receipt = {"plan_digest": digest(plan["frozen"]), "checks": checks, "checked_slots": MAX_SENDS,
                   "offline_guard": dict(guard), "api_calls": 0}
    return plan, receipt


def inspect_slot(slot, plan, raw_dir):
    row = step.inspect_slot(slot, plan, raw_dir)
    if row["status"] != "selected":
        return row
    target = plan["targets"][slot["task_id"]]
    label = row["choice"]
    raw = read(raw_dir / f"{slot['slot_id']}.response.json")
    features = target["enriched"][label]["features"]
    return row | {"selected_probability": row["probabilities"][label],
                  "fit_count": features["visible_buffer_floor_fit_count"],
                  "wall_mm": features["min_wall_clearance_mm"],
                  "latency_s": raw["latency_s"], "served_model": raw["served_model"]}

def summarize(plan, rows):
    counts = Counter(row["status"] for row in rows)
    selected = [row for row in rows if row["status"] == "selected"]
    metrics = {
        "planned_slots": MAX_SENDS, "reserved_slots": MAX_SENDS - counts["NOT_RUN"], "max_retries": 0,
        "actual_network_attempts_flagged": sum(row.get("network_attempted") is True for row in rows),
        "unknown_network_outcomes": sum(row["status"] != "NOT_RUN" and row.get("network_attempted") is None
                                        for row in rows),
        "slot_statuses": dict(counts), "v2_statuses": dict(Counter(row["v2"]["status"] for row in selected)),
        "tokens": {key: sum((row["usage"] or {}).get(key, 0) for row in selected)
                   for key in ("input_tokens", "output_tokens")},
        "total_response_latency_s": round(sum(row["latency_s"] or 0 for row in selected), 4),
        "e3h_breakdown": plan["frozen"]["e3h_breakdown"], "isolation": plan["frozen"]["isolation"],
        "by_task": {},
    }
    index = {(row["task_id"], row["repeat"], row["arm"]): row for row in rows}
    for task_id, target in plan["targets"].items():
        pairs, categories = [], Counter()
        for repeat in range(1, REPEATS + 1):
            left, right = (index[task_id, repeat, arm] for arm in ARMS)
            categories[left.get("choice_category", "NOT_SELECTED")] += 1
            pair = step.pair_result(left, right, target["strict"])
            if pair["classification"] != "INCOMPLETE":
                pair["fit_count_delta"] = (right["fit_count"] - left["fit_count"]
                                           if left["fit_count"] is not None and right["fit_count"] is not None else None)
                pair["closer_to_wall_mm"] = round(left["wall_mm"] - right["wall_mm"], 6)
            pairs.append({"repeat": repeat, **pair})
        metrics["by_task"][task_id] = {
            "pairs": pairs, "completed_pairs": sum(p["classification"] != "INCOMPLETE" for p in pairs),
            "m0_categories": dict(categories),
            "label_changes": sum(p.get("label_changed", False) for p in pairs),
            "strict_gains_including_rounding": sum(p.get("floor_relation") == "STRICT_GAIN" for p in pairs),
            "rounding_sensitive": sum(p["classification"] == "ROUNDING_SENSITIVE" for p in pairs),
            "clear_stable_strict_flips": sum(p.get("clear_stable_strict_flip", False) for p in pairs),
        }
    qualified = [task for task, row in metrics["by_task"].items() if row["clear_stable_strict_flips"] >= 2]
    if len(selected) != MAX_SENDS:
        next_step = "INCOMPLETE_EVIDENCE"
    elif qualified:
        next_step = "TARGETED_POOL2_SUFFIX"
    elif any(row["m0_categories"].get("DOMINATED_FLOOR", 0) for row in metrics["by_task"].values()):
        next_step = "REFINE_M3_EXPRESSION"
    else:
        next_step = "HOLD_TIER_P_LOW_OPPORTUNITY"
    metrics["fast_fail"] = {"recommendation": next_step, "qualified_tasks": qualified}
    return metrics


NEGATIVE_REASONS = ("REJECTED_STAGE_GATE", "REJECTED_TRADEOFF_GATE", "STOP_NO_PHYSICAL_CANDIDATE",
                    "REJECTED_LOW_SIMILARITY", "REJECTED_FLOOR_GEOMETRY_GATE")


def render_summary(plan, rows, metrics):
    lines = [
        "# Tier-E E3i · BED-BPP 开发池单步配对",
        "",
        f"计划 18 槽，已保留发送位 {metrics['reserved_slots']}，网络尝试 "
        f"{metrics['actual_network_attempts_flagged']}，结果不明 {metrics['unknown_network_outcomes']}，重试 0。"
        f"模型 {probe.DEFAULT_MODEL}，输入 / 输出 token {metrics['tokens']['input_tokens']} / "
        f"{metrics['tokens']['output_tokens']}，响应耗时合计 {metrics['total_response_latency_s']:.3f} s。",
        "",
        "结论限 BED-BPP v1 内已记录组件级留出开发样本。模型预训练曝光与订单可行性为 UNKNOWN，"
        "承载参数为训练冻结的合成值。池 1 订单读取、候选枚举及回放均为 0。",
        "",
        "| 组件 | 完成配对 | M0 被支配 / 其余地板 / 非地板 | 标签改选 | 严格几何改善 | 两位小数敏感 | 明确且双臂 v2 STABLE 的严格翻盘 |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    index = {(row["task_id"], row["repeat"], row["arm"]): row for row in rows}
    pair_lines = []
    for task_id, data in metrics["by_task"].items():
        start = plan["frozen"]["starts"][task_id]
        component = start["component_id"]
        n = data["completed_pairs"]
        categories = "/".join(str(data["m0_categories"].get(key, 0))
                              for key in ("DOMINATED_FLOOR", "UNDOMINATED_FLOOR", "NONFLOOR"))
        lines.append(f"| {component} | {n}/3 | {categories} | {data['label_changes']}/{n} | "
                     f"{data['strict_gains_including_rounding']}/{n} | {data['rounding_sensitive']} | "
                     f"{data['clear_stable_strict_flips']}/{n} |")
        for pair in data["pairs"]:
            repeat = pair["repeat"]
            a, b = (index[task_id, repeat, arm] for arm in ARMS)
            if pair["classification"] == "INCOMPLETE":
                pair_lines.append(f"| {component} / {repeat} | {a['status']}→{b['status']} | — | — | — | INCOMPLETE | — | — |")
                continue
            old, new = a["choice"], b["choice"]
            pa, pb = a["probabilities"], b["probabilities"]
            timings = []
            for row in (a, b):
                usage = row["usage"] or {}
                seconds = row["latency_s"]
                time_text = f"{seconds:.2f}s" if seconds is not None else "—"
                timings.append(f"{usage.get('input_tokens', '—')}/{usage.get('output_tokens', '—')}, {time_text}")
            pair_lines.append(f"| {component} / {repeat} | {old}→{new} | "
                              f"{pa[old]:.2f}→{pb[old]:.2f} / {pa[new]:.2f}→{pb[new]:.2f} | "
                              f"{a['fit_count']}→{b['fit_count']} | {a['wall_mm']:g}→{b['wall_mm']:g} | "
                              f"{pair['classification']} | {a['v2']['status']}/{b['v2']['status']} | "
                              f"{' / '.join(timings)} |")
    lines += [
        "", "严格翻盘要求同箱同朝向、公开可见地板 fit 集合严格扩大，且两臂各自首选领先次席超过 0.01。"
        "两臂同池同序，M3 同时加入公开地板特征与冻结经验。选后 v2 只监测当步，无回流；整单终值未测。",
        "",
        "| 组件 / 重复 | M0→M3 | 原首选概率 / M3 首选概率（均为 M0→M3） | fit 数 | 墙距 mm | 判别 | v2 | M0 / M3（输入/输出 token，响应耗时） |",
        "|---|---|---|---|---|---|---|---|", *pair_lines,
        "", "### E3h 开发池未触发原因（归档汇总）", "",
        "| 箱数档 | 合法 / 总步 | 有触发订单 | 阶段 | 无取舍 | 空池 | 相似度低 | 地板竞争力 |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for band in metrics["e3h_breakdown"]:
        rejected = " | ".join(str(band["negative_reasons"].get(code, 0)) for code in NEGATIVE_REASONS)
        lines.append(f"| {band['band']} | {band['legal']}/{band['steps']} | "
                     f"{band['orders_with_trigger']}/{band['orders']} | {rejected} |")
    lines += ["", "31–40 档的唯一相似度拒识步最高分 0.841293。该档的主要拒识码为阶段与无取舍，"
              "地板几何门槛拒识 0 步。14–30 档的多候选步命中 10/62（16.1%）。"]
    recommendation = metrics["fast_fail"]
    next_step = {
        "INCOMPLETE_EVIDENCE": "有未完成槽。保留原分母，等待评估技术故障和现有结果。",
        "TARGETED_POOL2_SUFFIX": "建议针对三对中至少两次明确且稳定翻盘的开发组件，另行批准后缀验证"
                                 f"（{'、'.join(recommendation['qualified_tasks'])}）。",
        "REFINE_M3_EXPRESSION": "观察到真实 M0 选择被支配地板位，但无组件达到三对中至少两次明确且稳定的严格翻盘。"
                                "建议在开发池改进 M3 表达与公开证据的联系。",
        "HOLD_TIER_P_LOW_OPPORTUNITY": "本矩阵的真实 M0 未选择严格被支配地板位。建议保留池 1 冻结并复核开发机会。",
    }[recommendation["recommendation"]]
    return "\n".join(lines + ["", "### Fast-Fail 判断", "", next_step,
                              "本轮证据来自开发池，池 1 保持冻结。",
                              "", "详见 [逐槽概率和 v2](results.json) 与 [配对统计](metrics.json)。", ""])


def render_card():
    return (
        "# E3i 预注册实验卡\n\n"
        "冻结三处 E3h 开发池前缀，三重复、两臂，每槽单步。Gate-1 上层优势上限 0.00，"
        "Gate-2 0.86，严格排同源，训练冻结 fs_only。max_sends=18，max_retries=0。"
        "技术故障即停，保留未跑分母。池 1 永久隔离。\n\n"
        "严格几何改善、两位小数敏感与双臂选后 v2 单列。仅当同组件三对中至少两次明确且稳定"
        "的严格翻盘时，建议另行申请该组件的后缀验证。\n"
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
        with step.offline():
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
    with step.offline() as guard:
        plan, _ = verify_preflight(repo, output)
        require((output / "exp_card.md").read_text() == render_card(), "EXPERIMENT_CARD_CHANGED")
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
            parser.error("Live requires explicit authorization for 18 sends, a verified preflight, and the new registered directory.")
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
        result = analyze(repo, output)
        print(canonical({key: value for key, value in result.items() if key != "metrics"}
                        | {"checked_slots": result["metrics"]["planned_slots"]}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

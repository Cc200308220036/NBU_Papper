"""Offline Tier-E audit of cross-source F-S retrieval and the archived E3e opening."""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from fractions import Fraction
from functools import partial
import json
from pathlib import Path
import platform
from unittest.mock import patch

from semantic_pallet_planner.evaluation.geometry_oracle import check_candidate
from semantic_pallet_planner.o4.buffer.buffer_state import physical

from . import episode, packaging_fs_geometry as fs, packaging_remote, packaging_runtime
from . import packaging_tier_e_e3_episode as e3
from . import packaging_tier_e_memory as memory
from . import packaging_tier_e_probe as probe
from . import selector
from .contracts import digest
from .dataset_j4 import offline_dataset_guard

OUTPUTS = Path("semantic_pallet_planner/outputs")
DEFAULT_OUTPUT = OUTPUTS / "EXP_TIER_E_20261210_E3F_CROSS_SOURCE_DIAG"
LIVE = OUTPUTS / "EXP_TIER_E_20261209_E3E_LIVE"
FAMILY = "F_S_FLOOR_FIT"
THRESHOLDS = (0.86, 0.84, 0.82, 0.80, 0.78, 0.76, 0.74, 0.72, 0.70)
WEIGHTS = dict(memory.TIER_E_FEATURE_WEIGHTS)
PROFILES = {
    "default": WEIGHTS,
    "uniform": dict.fromkeys(WEIGHTS, 1.0),
    "floor_geometry_x2": {
        key: weight * (2 if key in {
            "placed_footprint_coverage", "candidate_floor_fraction",
            "buffer_mean_footprint_ratio", "buffer_max_footprint_ratio",
        } else 1) for key, weight in WEIGHTS.items()
    },
}
METHODS = packaging_runtime.METHODS


def read_json(path):
    return json.loads(path.read_bytes())


class LocalSelector:
    """Select the same action as the corresponding E3 dry-run double."""
    def __init__(self, method):
        self.method = method

    def select(self, context, *, decision_id):
        label = (selector.baseline_label(context, "shared_geometry")
                 if self.method == METHODS[0] else min(context.data["criteria"]))
        return selector.result(context, status="selected", source="test_double", label=label)


def floor_geometry(model_state, criteria):
    """Use the public exact 2D geometry evaluator to retain identities and rectangle areas."""
    scenario_state = {key: value for key, value in model_state.items()
                      if key != "packaging_top_load_limit_enabled"}
    scenario = memory.scenario.from_current_public(
        scenario_state, criteria, expected_candidate_labels=list(criteria),
    )
    state = scenario["state"]
    payload = {
        "version": fs.JM_FS_INPUT,
        "coordinate": fs.COORDINATE,
        "precision": "SAVED_LEXEMES",
        "state": {"container": {key: state["container"][key] for key in ("length_mm", "width_mm", "max_height_mm")},
                  "buffer": [{key: row[key] for key in ("item_id", "size_mm")} for row in state["buffer"]],
                  "placed_objects": [{key: row[key] for key in ("item_id", "size_mm", "pose", "oriented_size_mm")}
                                     for row in state["placed_objects"]]},
        "pool": scenario["pool"],
        "descriptor_scope": {"mode": "FULL_POOL", "contrast": None},
        "provenance": {"state_sha256": "0" * 64, "pool_sha256": "0" * 64},
    }
    raw = json.dumps(fs.normalize(payload), sort_keys=True, separators=(",", ":")).encode()
    result = fs.evaluate(raw, expected_sha256=fs.sha(raw))["semantic"]
    if result["status"] != "VALUE":
        raise ValueError(f"Expected evaluable floor geometry: {result['reason']}")
    return result


def strict_pairs(criteria, fit_by_label):
    groups = defaultdict(list)
    for label in fit_by_label:
        row = criteria[label]
        groups[(row["pick_object"], row["pose"]["yaw_deg"])].append(label)
    return [(low, high) for labels in groups.values() for low in labels for high in labels
            if criteria[low]["pose"] != criteria[high]["pose"] and fit_by_label[low] < fit_by_label[high]]


def assess_action(state, candidate):
    errors = check_candidate(
        physical(state, candidate["pick_item_id"]), {"container": state["container"]}, candidate,
        packaging_top_load_limit_enabled=True,
    )
    if errors:
        return {"status": "PHYSICAL_REJECTED", "physical_errors": errors}
    return {key: value for key, value in probe.evaluate_post_selection_stability_v2(state, candidate).items()
            if key != "duration_s"}


def audit_opportunity(event, expected_pairs):
    ctx = event["context"]
    criteria = ctx["criteria"]
    geom = floor_geometry(ctx["model_state"], criteria)
    fit = {row["candidate_id"]: set(row["fit_ids"]) for row in geom["actions"] if row["status"] == "VALUE"}
    pairs = strict_pairs(criteria, fit)
    if len(pairs) != expected_pairs:
        raise ValueError("Public retrieval and floor geometry strict-pair counts differ")
    mapping = {label: row["candidate_id"] for label, row in ctx["display_mapping"].items()}
    candidates = {row["candidate_id"]: row for row in event["bundle"]["selectable_candidates"]}
    baseline = event["selection"]["selected_display_id"]
    labels = sorted({label for pair in pairs for label in pair} | {baseline})
    checks = {label: assess_action(event["before"], candidates[mapping[label]]) for label in labels}
    low_labels = {low for low, _ in pairs}
    high_labels = {high for _, high in pairs}
    stable_pairs = [(low, high) for low, high in pairs if checks[low]["status"] == checks[high]["status"] == "STABLE"]
    return {
        "baseline_label": baseline,
        "baseline_is_floor": baseline in fit,
        "baseline_is_strictly_dominated": baseline in low_labels,
        "baseline_is_undominated_strict_improvement": baseline in high_labels - low_labels,
        "baseline_has_v2_legal_strict_alternative": any(low == baseline for low, _ in stable_pairs),
        "strict_pairs": pairs,
        "v2_stable_floor_pairs": stable_pairs,
        "actions": {
            label: {"candidate_id": mapping[label], "pick_object": criteria[label]["pick_object"],
                    "pose": criteria[label]["pose"],
                    "fit_ids": sorted(fit[label]) if label in fit else None, **checks[label]}
            for label in labels
        },
    }


def row_from_event(event, info, query=None):
    ctx = event["context"]
    if query is None:
        query = memory.query_from_online_public(ctx["model_state"], ctx["criteria"], route=event["route"])
    count = query["structural_indicators"]["fs_strict_pair_count"]
    monitor_record = event.get("monitor") or {}
    return {
        **info,
        "record_id": event["decision_id"],
        "query": query,
        "pool_digest": event["bundle"]["selectable_digest"],
        "v2_trajectory_monitor_status": monitor_record.get("status") if info["corpus"] == "native" else None,
        "opportunity": audit_opportunity(event, count) if count and event["route"] == "CHOICE_REQUIRED" else None,
    }


def load_c1(repo, tasks_by_id):
    archive = repo / OUTPUTS / "JEV_JM1_B2_FREEZE_CLOSURE_20261112_01/materials/future_runs"
    events = {}
    for index in range(1, 7):
        doc = read_json(archive / f"baseline_{index}" / "episode.json")
        events.update((event["decision_id"], event) for event in doc["events"] if "decision_id" in event)
    rows = []
    for saved in memory._load_c1_saved_corpus(repo):
        event = events[saved["decision_id"]]
        c1_name = saved["record_id"]
        if event["selection"]["selected_candidate_id"] != saved["offline_baseline_choice_id"]:
            raise ValueError(f"Historical action mismatch: {c1_name}")
        public = event["context"]
        projected = memory.query_from_online_public(public["model_state"], public["criteria"], route=event["route"])
        archived = saved["query"]
        for key in ("tier_e_features", "structural_indicators"):
            if projected[key] != archived[key]:
                raise ValueError(f"Historical public projection mismatch: {c1_name} {key}")
        task = tasks_by_id[saved["task_id"]]
        rows.append(row_from_event(event, {
            "corpus": "C1", "saved_start": c1_name, "task_id": task["task_id"],
            "source": saved["original_order"], "source_tags": saved["source_tags"],
            "placed": event["before"]["placed_count"], "planned": len(task["items"]),
            "state_digest": digest(event["before"]),
        }, projected))
    if len(rows) != 44:
        raise ValueError(f"Expected 44 C1 states, found {len(rows)}")
    return rows


def native_trajectories(dataset):
    rows, traces = [], []
    for task in dataset["selected_tasks"]:
        task_id = task["task_id"]
        meta = dataset["task_metadata"][task_id]
        config = packaging_remote.load_remote_config(
            data_identity=dataset["data_identity"], task_digest=digest(task), enabled=True,
        )
        for method in METHODS:
            job = f"{task_id}__{method}"
            run = episode.run_episode(task, LocalSelector(method), config, job_id=job, method="jev_no_memory")
            choices = [event for event in run["events"] if event.get("context") is not None]
            if run["summary"] is None:
                raise ValueError(f"Missing native termination: {job}")
            reason = run["checkpoint"]["reason"]
            final = run["final_state"]
            evaluation = packaging_runtime.evaluate_state(final, packaging_top_load_limit_enabled=True)
            if evaluation["violations"] or reason in ("STABILITY_MONITOR_ERROR", "DECISION_ERROR"):
                raise ValueError(f"Native physical or technical error: {job}: {reason}")
            traces.append({
                "task_id": task_id, "source": meta["source_order_key"], "method": method,
                "decision_steps": len(choices),
                "choice_steps": sum(event["route"] == "CHOICE_REQUIRED" for event in choices),
                "placed": final["placed_count"], "termination": reason, "physical_valid": True,
            })
            for event in choices:
                rows.append(row_from_event(event, {
                    "corpus": "native", "task_id": task_id, "source": meta["source_order_key"],
                    "source_tags": meta["source_tags"], "method": method,
                    "placed": event["before"]["placed_count"], "planned": len(task["items"]),
                    "state_digest": digest(event["before"]),
                }))
    return rows, traces


def retrieval_config(threshold, *, scope="fs_only"):
    return memory.make_retrieval_config(
        "G2_gated_compact_full_cross_source", min_score=threshold, library_scope=scope,
    )


def blocked_by_threshold(card):
    return (card["family_id"] == FAMILY and not card["source_excluded"]
            and card["stage_ok"] and card["tradeoff_ok"] and card["gap_ok"] and not card["score_ok"])


def result_for_row(row, library, config):
    _, audit = memory.retrieve_experience(row["query"], library, config, excluded_sources=row["source_tags"])
    return audit


def run_sweep(rows, library):
    cards_by_id = {card["card_id"]: card for card in library["cards"]}
    baseline = {}
    results = []
    safe_hits = {}
    for profile, weights in PROFILES.items():
        with patch.object(memory, "TIER_E_FEATURE_WEIGHTS", weights):
            for threshold in THRESHOLDS:
                config = retrieval_config(threshold)
                injections = Counter()
                false_injections = Counter()
                legal_hits, dominated_hits = [], []
                for row in rows:
                    audit = result_for_row(row, library, config)
                    key = f"{row['corpus']}:{row['record_id']}"
                    if profile == "default" and threshold == THRESHOLDS[0]:
                        f_s = [card for card in audit["candidates"] if card["family_id"] == FAMILY]
                        blocked = [card for card in f_s if blocked_by_threshold(card)]
                        baseline[key] = {
                            "gate_outcome": audit["gate_outcome"],
                            "f_s_cards": f_s,
                            "threshold_blocked_cards": [card["card_id"] for card in blocked],
                            "weighted_distance_terms": {
                                card["card_id"]: distance_terms(row["query"], cards_by_id[card["card_id"]])
                                for card in blocked
                            },
                            "selected_card_ids": audit["selected_card_ids"],
                        }
                    if not audit["injection_nonempty"]:
                        continue
                    injections[row["corpus"]] += 1
                    accepted = [card for card in audit["candidates"] if card["card_id"] in audit["selected_card_ids"]]
                    for label, invalid in (
                        ("same_source", any(set(row["source_tags"]) & e3._card_source_tags(
                            cards_by_id[card["card_id"]]) for card in accepted)),
                        ("cross_stage", any(not card["stage_ok"] for card in accepted)),
                        ("no_tradeoff", row["query"]["structural_indicators"]["fs_strict_pair_count"] == 0
                         or any(not card["tradeoff_ok"] or card["family_id"] != FAMILY for card in accepted)),
                    ):
                        if invalid:
                            false_injections[f"{row['corpus']}:{label}"] += 1
                    opportunity = row.get("opportunity")
                    if opportunity and opportunity["v2_stable_floor_pairs"]:
                        legal_hits.append(key)
                        if opportunity["baseline_has_v2_legal_strict_alternative"]:
                            dominated_hits.append(key)
                cases = [f"{corpus}:{label}" for corpus in ("C1", "JN4", "native")
                         for label in ("same_source", "cross_stage", "no_tradeoff")]
                results.append({
                    "profile": profile, "min_score": threshold, "injections": dict(injections),
                    "false_injections": {case: false_injections[case] for case in cases},
                    "legal_hits": legal_hits, "dominated_baseline_hits": dominated_hits,
                })
                if not false_injections:
                    safe_hits[profile, threshold] = set(dominated_hits)
    return baseline, results, safe_hits


def distance_terms(query, card):
    indexed = card["index_query"]["tier_e_features"]
    total_weight = sum(WEIGHTS.values())
    return {
        field: round(weight * abs(query["tier_e_features"][field] - indexed[field]) / total_weight, 8)
        for field, weight in WEIGHTS.items()
    }


def metrics_for_start(row):
    return {key: row[key] for key in (
        "record_id", "corpus", "task_id", "source", "placed", "planned", "state_digest", "pool_digest",
    )} | {key: row[key] for key in ("saved_start", "method") if key in row} | {
        "baseline_label": row["opportunity"]["baseline_label"],
        "v2_legal_alternative_labels": [high for low, high in row["opportunity"]["v2_stable_floor_pairs"]
                                        if low == row["opportunity"]["baseline_label"]],
    }


def matrix_for_rows(rows_by_key, safe_hits):
    """Require an actionable baseline mismatch at a fixed start across adjacent thresholds."""
    for profile in PROFILES:
        for conservative, relaxed in zip(THRESHOLDS, THRESHOLDS[1:]):
            stable = safe_hits.get((profile, conservative), set()) & safe_hits.get((profile, relaxed), set())
            by_source = defaultdict(list)
            for key in sorted(stable):
                row = rows_by_key[key]
                by_source[row["source"]].append(row)
            if len(by_source) < 2:
                continue
            best_per_source = [
                min(values, key=lambda row: (
                    row.get("saved_start", "").split("/")[0] not in e3.PREFIX_TASKS
                    or e3.PREFIX_TASKS[row["saved_start"].split("/")[0]][1] != int(row["saved_start"].split("/")[1][1:]),
                    row["planned"] - row["placed"], row["record_id"],
                ))
                for values in by_source.values()
            ]
            selected = sorted(best_per_source, key=lambda row: (row["planned"] - row["placed"], row["source"]))[:2]
            return {
                "profile": profile, "min_score": conservative, "adjacent_confirmation": relaxed,
                "stable_starts_by_source": {key: len({row["state_digest"] for row in value})
                                            for key, value in sorted(by_source.items())},
                "starts": [metrics_for_start(row) for row in selected],
                "repeats": 3, "arms": ["M0_F0_N", "M3_GatedF1E"], "max_retries": 0,
                "paired_one_step_calls": 2 * 2 * 3,
                "uncapped_suffix_worst_case_calls": 2 * 3 * sum(row["planned"] - row["placed"] for row in selected),
                "suffix_hard_cap": 60,
            }
    return None


def analyze_opening(repo):
    root = repo / LIVE
    result_file = root / "results.json"
    if not result_file.is_file():
        return {"status": "ARCHIVE_MISSING", "verdict": "UNVERIFIED"}
    episodes = [row for row in read_json(result_file)["episodes"]
                if row["task_id"] == e3.PREFIX_TASKS["baseline_2"][0]]
    arms = {}
    for row in episodes:
        method = row["method_id"]
        step = row["steps"][0]
        if (row["saved_prefix"]["baseline"] != "baseline_2" or
                not row["saved_prefix"]["historical_decision_id"].endswith("_D0000")):
            raise ValueError("Unexpected E3e opening prefix")
        decision = step["decision_id"]
        body = read_json(root / "raw" / f"{decision}.request.json")["request_body"]
        response = read_json(root / "raw" / f"{decision}.response.json")
        answer = response["raw_response_json"]["answers"]["next_action"]
        criteria = body["questions"]["next_action"]["criteria"]
        if set(criteria) != set(answer["probabilities"]) or answer["choice"] != response["selected_display_id"]:
            raise ValueError("Archived probabilities do not match request pool or choice")
        arms[method] = (body, criteria, answer)
    m0_body, m0_criteria, m0 = arms["M0_F0_N"]
    m3_body, m3_criteria, m3 = arms["M3_GatedF1E"]
    state = {**m0_body["state"], "memories": []}
    if state != {**m3_body["state"], "memories": []} or set(m0_criteria) != set(m3_criteria):
        raise ValueError("E3e opening requests are not from the same pool and state")
    expected_f1 = probe.enrich_public_criteria_with_2d_floor_features(state, m0_criteria)
    if expected_f1 != m3_criteria:
        raise ValueError("E3e opening archived F1 features differ from public recomputation")
    geometry = floor_geometry(state, m0_criteria)
    areas = defaultdict(set)
    for descriptor in geometry["descriptors"]:
        for label in descriptor["action_ids"]:
            areas[label].add(Fraction(descriptor["maximum_area_mm2"]))
    fits = {row["candidate_id"]: row["fit_ids"] for row in geometry["actions"]}
    objects = {row["object_id"]: row for row in state["available_objects"]}
    candidates = {}
    for label, row in m3_criteria.items():
        obj = objects[row["pick_object"]]
        candidates[label] = {
            "box": row["pick_object"], "stackable": obj["stackable"],
            "effective_top_permission_kg": obj["effective_top_permission_kg"],
            "height_mm": row["features"]["resulting_max_height_mm"],
            "visible_floor_fit_count": row["features"]["visible_buffer_floor_fit_count"],
            "visible_floor_fit_ids": fits[label],
            "smallest_of_remaining_height_max_free_rectangles_mm2": float(min(areas[label])),
            "p_m0": m0["probabilities"][label], "p_m3": m3["probabilities"][label],
        }
    chosen = candidates[m0["choice"]]
    cross_box = {label: row for label, row in candidates.items() if row["box"] != chosen["box"]}
    key = "smallest_of_remaining_height_max_free_rectangles_mm2"
    challengers = [label for label, row in cross_box.items()
                   if row["effective_top_permission_kg"] >= chosen["effective_top_permission_kg"]
                   and row["visible_floor_fit_count"] >= chosen["visible_floor_fit_count"]
                   and row[key] >= chosen[key] and row["height_mm"] <= chosen["height_mm"]
                   and any(row[field] != chosen[field] for field in (
                       "effective_top_permission_kg", "visible_floor_fit_count", key, "height_mm",
                   ))]
    return {
        "status": "VERIFIED", "verdict": "NO_GO_RERUN_THIS_START" if not challengers else "GO_PUBLIC_FEATURE_PROBE",
        "m0_choice": m0["choice"], "m3_choice": m3["choice"], "candidate_count": len(candidates),
        "m0_candidate_feature_keys": sorted(next(iter(m0_criteria.values()))["features"]),
        "m3_candidate_feature_keys": sorted(next(iter(m3_criteria.values()))["features"]),
        "m3_memory_families": [entry["family"] for entry in m3_body["state"]["memories"]],
        "local_public_dominating_cross_box_alternatives": challengers,
        "candidates": candidates,
    }


def summarize_rows(rows, baseline):
    summary = {}
    for corpus in ("C1", "native"):
        for source in sorted({row["source"] for row in rows if row["corpus"] == corpus}):
            selected = [row for row in rows if row["corpus"] == corpus and row["source"] == source]
            opportunities = [row["opportunity"] for row in selected if row["opportunity"]]
            cards = [card for row in selected for card in baseline[f"{corpus}:{row['record_id']}"]["f_s_cards"]
                     if not card["source_excluded"] and card["stage_ok"] and card["tradeoff_ok"]]
            scores = sorted(card["score"] for card in cards)
            summary[f"{corpus}:{source}"] = {
                "decision_steps": len(selected),
                "gate1_strict_states": len(opportunities),
                "v2_legal_strict_states": sum(bool(row["v2_stable_floor_pairs"]) for row in opportunities),
                "baseline_strict_mismatch_states": sum(row["baseline_is_strictly_dominated"] for row in opportunities),
                "v2_legal_baseline_mismatch_states": sum(row["baseline_has_v2_legal_strict_alternative"] for row in opportunities),
                "cross_source_stage_tradeoff_scores": scores,
                "strict_gate2_reasons": dict(sorted(Counter(card["reject_reason"] or "QUALIFIED" for card in cards).items())),
                "threshold_only_blocked_states": sum(bool(baseline[f"{corpus}:{row['record_id']}"]["threshold_blocked_cards"])
                                                     for row in selected),
            }
    return summary


def render_diagnosis(metrics):
    lines = [
        "# Tier-E E3f 跨来源 F-S 离线诊断", "",
        f"基线 `{metrics['git_commit']}`。EXPOSED_EXPLORATION。"
        "4 个来源均已暴露，包装承载是合成属性，可满足性 UNKNOWN。"
        "使用公共候选器 per-object top-k=16、原物理检查和选后 v2 监测。"
        f"离线守护为 {metrics['offline_guard']['credential_reads']} 次凭证读取尝试、"
        f"{metrics['offline_guard']['network_attempts']} 次网络尝试。", "",
        "## F-S 起点与误注入", "",
        f"复核 {metrics['coverage']['C1']} 个保存状态和 16 任务 × 2 本地策略"
        f"的 {metrics['coverage']['native']} 个决策状态（含空池）。"
        "严格对是同箱、同朝向、不同地板位置且当前可放箱 ID 集合严格包含。"
        "v2 合法对要求两个动作都通过公共物理复核和 v2 STABLE。", "",
        "| 数据 / 来源 | 状态 | Gate-1 严格 | v2 合法 | 基线误选且有 v2 合法替代 | 仅 0.86 阻断 | 跨源 Gate-1 得分范围 |",
        "|---|---:|---:|---:|---:|---:|---|",
    ]
    for key, row in metrics["by_corpus_source"].items():
        scores = row["cross_source_stage_tradeoff_scores"]
        bounds = f"{scores[0]:.4f}–{scores[-1]:.4f}" if scores else "无"
        lines.append(f"| {key} | {row['decision_steps']} | {row['gate1_strict_states']} | "
                     f"{row['v2_legal_strict_states']} | {row['v2_legal_baseline_mismatch_states']} | "
                     f"{row['threshold_only_blocked_states']} | {bounds} |")
    lines.extend([
        "",
        f"固定排除同源，保留阶段、取舍、关键特征差距和字节限制。"
        "检索范围为 F-S，开局跨箱卡单独复核。"
        f"扫描 0.86–0.70 的 9 个阈值与 {len(PROFILES)} 套权重。"
        f"每组检查 JN4 {metrics['coverage']['JN4']} 步及 C1 "
        f"{metrics['coverage']['C1_no_fs_tradeoff']} 个无 F-S 取舍状态。"
        f"误注入总数为 {sum(sum(row['false_injections'].values()) for row in metrics['sweep'])}。"
        "逐卡拒因、逐状态分数、基线动作与 v2 检查见 [metrics.json](metrics.json)。", "",
    ])
    matrix = metrics["matrix"]
    if matrix:
        labels = "、".join(f"`{row.get('saved_start', row['record_id'])}`（{row['source']}）" for row in matrix["starts"])
        lines.extend([
            f"**矩阵 GO。** {labels} 在 {matrix['profile']} 权重、阈值 "
            f"{matrix['min_score']:.2f} 与 {matrix['adjacent_confirmation']:.2f} 均命中，"
            "且各有一个可从基线严格改进的 v2 合法动作。",
            f"两起点 × 两臂 × repeats=3 的单步诊断为 {matrix['paired_one_step_calls']} 次。"
            f"全后缀未封顶最坏 {matrix['uncapped_suffix_worst_case_calls']} 次。"
            "若使用 60 次硬上限，按实际发送计数、零重试，达到上限停批并保留未运行分母。"
            "单步设计只能检验改选，终值需闭环配对。"
            "原生轨迹需要固定对应的 v2 前缀与展示映射后才能用于后续实验。", "",
        ])
    else:
        sources = "、".join(metrics["v2_legal_mismatch_sources"]) or "无"
        lines.extend([
            f"**矩阵 NO-GO。** 扫描范围内带 v2 合法严格替代的基线误选来源为 {sources}。"
            "未得到两个来源在相邻阈值均命中的起点。推荐准备新的独立未见来源（JN4），"
            "预先冻结来源和起点。现有 JN4 216 步用于负对照。", "",
        ])
    opening = metrics["opening"]
    lines.extend(["## E3e baseline_2/D0000 开局跨箱归因", ""])
    if opening["status"] != "VERIFIED":
        lines.append("本地 E3e 原始归档缺失，开局归因未复验。")
    else:
        label = opening["m0_choice"]
        chosen = opening["candidates"][label]
        top = sorted(opening["candidates"].items(), key=lambda row: (-row[1]["p_m3"], row[0]))[:3]
        m3_top = "、".join(f"{label} {row['p_m3']:.2f}" for label, row in top)
        loads = sorted({row["effective_top_permission_kg"] for row in opening["candidates"].values()})
        box = chosen["box"]
        cross_box = [row for row in opening["candidates"].values() if row["box"] != box]
        best_other_height = min(row["height_mm"] for row in cross_box)
        area_key = "smallest_of_remaining_height_max_free_rectangles_mm2"
        best_same_area = max(row[area_key] for row in opening["candidates"].values() if row["box"] == box)
        lines.extend([
            f"M0→M3 选择为 **{label}→{opening['m3_choice']}**，该动作概率 "
            f"{chosen['p_m0']:.2f}→{chosen['p_m3']:.2f}，M3 概率前三为 {m3_top}。"
            f"M3 已添加逐候选地板可放箱数与墙距，{label} 的可放箱数为 "
            f"{chosen['visible_floor_fit_count']}。候选箱的公开有效承载额度集合为 {loads} kg。"
            "载荷信息可以按 pick_object 关联。原请求未显式列出逐候选剩余矩形及可放箱身份。",
            f"首选箱 `{box}` 高 {chosen['height_mm']:g} mm，其他箱最低 {best_other_height:g} mm。"
            f"首选位置的剩余最大空矩形为 {chosen[area_key]:,.0f} mm²，"
            f"同箱最佳备选可达 {best_same_area:,.0f} mm²。"
            "公开特征支持保留首选箱，精确位置仍有比较空间。",
            f"**{opening['verdict']}。** 逐候选复算得到 "
            f"{len(opening['local_public_dominating_cross_box_alternatives'])} 个在承载、"
            "当前地板可放箱数、最大空矩形面积和初始高度上共同占优的跨箱动作。"
            "证据只描述当前公开几何与两次已归档响应，长期终值与单个特征的因果效应未测。",
        ])
    return "\n".join(lines) + "\n"


def run_diagnostic(repo):
    # macOS full platform introspection copies os.environ for the file subprocess.
    # Terse mode preserves informational platform metadata without that copy.
    terse_platform = partial(platform.platform, terse=True)
    with offline_dataset_guard() as guard, patch.object(platform, "platform", terse_platform):
        env = memory._git_environment_metadata(repo)
        data = packaging_runtime.load_runtime_dataset(repo / e3.DEFAULT_DATASET_REL)
        tasks = {task["task_id"]: task for task in data["tasks"]}
        dataset = e3.load_e3_dataset_bundle(repo, {"task_ids": sorted(tasks), "dataset_rel": e3.DEFAULT_DATASET_REL})
        source_keys = {task["source_order_key"] for task in tasks.values()}
        if len(tasks) != 16 or source_keys != {"00100027", "00100090", "00100150", "00100153"}:
            raise ValueError("Expected the frozen four-source / 16-task dataset")
        library = memory.build_default_tier_e_library(repo)
        c1 = load_c1(repo, tasks)
        jn4 = [
            {**row, "corpus": "JN4", "source_tags": [row["task_id"], *row["source_tags"]]}
            for row in memory._load_jn4_saved_corpus(repo)
        ]
        if len(jn4) != 216:
            raise ValueError(f"Expected 216 JN4 states, found {len(jn4)}")
        native, traces = native_trajectories(dataset)
        opening = analyze_opening(repo)
        rows = c1 + native
        baseline, sweep, safe_hits = run_sweep(rows + jn4, library)
        indexed = {f"{row['corpus']}:{row['record_id']}": row for row in rows}
        matrix = matrix_for_rows(indexed, safe_hits)
        summary = summarize_rows(rows, baseline)
        return {
            "git_commit": env["git_commit"], "data_identity": dataset["data_identity"],
            "library_digest": library["library_digest"], "offline_guard": dict(guard), "api_calls": 0,
            "coverage": {
                "C1": len(c1), "JN4": len(jn4), "native": len(native),
                "C1_no_fs_tradeoff": sum(not row["query"]["structural_indicators"]["fs_strict_pair_count"] for row in c1),
            },
            "retrieval_config_at_baseline": retrieval_config(0.86),
            "profiles": PROFILES, "thresholds": THRESHOLDS,
            "traces": traces, "by_corpus_source": summary,
            "state_audit": [
                {key: value for key, value in row.items() if key != "query"} | {
                    "query_stage": row["query"]["stage"],
                    "baseline_retrieval": baseline[f"{row['corpus']}:{row['record_id']}"],
                } for row in rows
            ],
            "sweep": sweep, "matrix": matrix, "opening": opening,
            "v2_legal_mismatch_sources": sorted({row["source"] for row in rows if row["opportunity"]
                                                 and row["opportunity"]["baseline_has_v2_legal_strict_alternative"]}),
        }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-root", type=Path, default=Path.cwd())
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    args = parser.parse_args(argv)
    repo = args.repo_root.resolve()
    output = (repo / args.output).resolve()
    if output.exists():
        parser.error(f"Output must be a new directory: {output}")
    metrics = run_diagnostic(repo)
    diagnosis = render_diagnosis(metrics)
    output.mkdir(parents=True)
    probe._atomic_write_json(output / "metrics.json", metrics)
    probe._atomic_write_text(output / "diagnosis.md", diagnosis)
    print(f"{output} | offline guard {metrics['offline_guard']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

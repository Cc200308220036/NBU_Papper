"""Read-only Tier-E archive reconciliation and frozen-holdout planning arithmetic."""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import contextmanager
from decimal import Decimal, ROUND_CEILING
import hashlib
import json
import os
from pathlib import Path
import re
import sys
from unittest.mock import patch


OUTPUTS = Path("semantic_pallet_planner/outputs")
OUTPUT = OUTPUTS / "EXP_TIER_E_20261212_E3_EVIDENCE_ATLAS"
REPORT = Path("docs/03_阶段产出分析/Jev/Jev_E3证据图谱与池1终态决策_20261212.md")
START, END = "<!-- atlas-evidence:start -->", "<!-- atlas-evidence:end -->"
BASE = "70817bb3b"
SOURCES = {
    "RETRIEVAL_DIAG": "20261208_RETRIEVAL_DIAG",
    "E2_DRYRUN": "20261208_E2_DRYRUN", "E2_LIVE": "20261208_E2_LIVE",
    "E2b_DRYRUN": "20261208_E2B_DRYRUN", "E2b_LIVE": "20261208_E2B_LIVE",
    "E3_DRYRUN": "20261208_E3_DRYRUN", "E3_LIVE": "20261209_E3_LIVE",
    "E3b_DRYRUN": "20261209_E3B_DRYRUN", "E3b_LIVE": "20261209_E3B_LIVE",
    "E3c": "20261209_E3C_DIAG", "E3d": "20261209_E3D_TOPK_DIAG",
    "E3e_DRYRUN": "20261209_E3E_DRYRUN", "E3e_LIVE": "20261209_E3E_LIVE",
    "E3f_DIAG": "20261210_E3F_CROSS_SOURCE_DIAG", "E3f_LIVE": "20261210_E3F_STEP_LIVE",
    "E3g": "20261210_E3G_GATE_AND_JN4_PREP", "E3h": "20261210_E3H_BEDBPP_HOLDOUT_AUDIT",
    "E3i": "20261210_E3I_POOL2_STEP_LIVE", "E3j": "20261210_E3J_M3V2_ALIGNMENT_DESIGN",
    "E3k": "20261211_E3K_M3V2_ABLATION_LIVE", "E3l": "20261211_E3L_POSTERIOR_PROJECTION_OFFLINE",
    "E3m": "20261211_E3M_M4_POOL2_CLOSED_LOOP_LIVE", "E3n": "20261211_E3N_COMPACT_REQUEST_AND_4XX_AUDIT",
    "E3o": "20261211_E3O_M4_COMPACT_CLOSED_LOOP_LIVE", "E3p": "20261212_E3P_D0002_BIFURCATION_AND_LAYER_AUDIT",
}
OFFLINE_TYPES = {"E3g": "DESIGN", "E3h": "AUDIT", "E3j": "DESIGN", "E3n": "AUDIT", "E3p": "AUDIT"}
SCENARIOS = ("FROZEN_NOT_RUN", "MINIMAL_TWO_REMOTE_ARMS", "HISTORICAL_SIX_METHOD_MATRIX")
SOURCE_SCOPE = {
    "E3f_DIAG": "已暴露/历史来源回读与开发诊断",
    "E3f_LIVE": "相对经验来源错开，仍属项目已知来源",
    "E3g": "历史回执与来源清点，未执行正式留出",
    "E3h": "仅池 2 开发回放，池 1 仅引用历史静态聚合",
    "E3i": "BED-BPP v1 池 2 开发组件",
    "E3j": "已暴露历史对照与池 2 开发状态",
    "E3k": "已暴露对照 00100090 与池 2 00100555",
    "E3l": "已暴露历史对照与池 2 开发状态",
    "E3m": "BED-BPP v1 池 2 组件 00100555",
    "E3n": "池 2 全单开发预检与 E3m 归档",
    "E3o": "BED-BPP v1 池 2 组件 00100555",
    "E3p": "池 2 开发压力评估与历史真实 M0 归档",
}
STATUSES = ("STABLE", "UNSTABLE", "UNASSESSABLE", "ERROR", "DISABLED")
CONCLUSION = re.compile(r"Fast.Fail|裁决|证据边界|^\*\*(?:NO_GO|INCOMPLETE|PIVOT)|^推荐|^本轮未形成")
PRIVATE_TEXT = re.compile(r"(?:file://|(?<!\w)/(?:Users|home|private|tmp|var|Volumes|opt|mnt|root|etc)/|[A-Z]:\\|\bBearer\s+|\bsk-[\w-]{12,})", re.I)

_guard = None
_installed = False


def _audit(event, args):
    if _guard is None:
        return
    if event.startswith("socket.") or event in {"subprocess.Popen", "os.system"}:
        _guard["blocked_network_or_process"] += 1
        raise PermissionError("Atlas runs without sockets or subprocesses")
    if event not in {"open", "os.listdir", "os.scandir"} or not isinstance(args[0], (str, bytes, os.PathLike)):
        return
    path = Path(os.fsdecode(args[0]))
    parts = tuple(part.lower() for part in (*path.parts, *path.resolve().parts))
    if "raw" in parts or any(part.startswith("pool1") for part in parts):
        _guard["blocked_pool1_or_raw"] += 1
        raise PermissionError("Atlas does not open or enumerate raw inputs or pool 1 paths")
    if any(part.startswith((".env", "credentials", "typesafe_api_key"))
           or part in {".netrc", "deepseek_api.md"} for part in parts):
        _guard["blocked_credentials"] += 1
        raise PermissionError("Atlas does not open credential paths")


@contextmanager
def offline_guard():
    global _guard, _installed
    if _guard is not None:
        raise RuntimeError("Atlas isolation guard is already active")
    if not _installed:
        sys.addaudithook(_audit)
        _installed = True
    counters = dict.fromkeys(("blocked_network_or_process", "blocked_pool1_or_raw", "blocked_credentials"), 0)
    _guard = counters
    getitem = type(os.environ).__getitem__

    def guarded_get(env, key):
        if any(term in os.fsdecode(key).lower() for term in ("api_key", "secret", "token", "credential", "password")):
            counters["blocked_credentials"] += 1
            raise PermissionError("Atlas does not read credential environment variables")
        return getitem(env, key)

    try:
        with patch.object(type(os.environ), "__getitem__", guarded_get):
            yield counters
    finally:
        _guard = None


def require(ok, detail):
    if not ok:
        raise ValueError(detail)


def safe(value):
    """Keep derived source data portable. Historical machine-local strings stay in place."""
    if isinstance(value, str):
        return "[REDACTED]" if PRIVATE_TEXT.search(value) else value
    if isinstance(value, list):
        return [safe(item) for item in value]
    if isinstance(value, dict):
        return {key: safe(item) for key, item in value.items() if not PRIVATE_TEXT.search(key)}
    return value


def pick(mapping, keys):
    return {key: mapping[key] for key in keys if key in mapping}


def counts(values):
    return dict(Counter(value for value in values if value in STATUSES))


def sum_counts(groups):
    total = Counter()
    for group in groups:
        total.update({key: value for key, value in group.items() if key in STATUSES and value})
    return dict(total)


def source_files(repo, suffix):
    root = OUTPUTS / f"EXP_TIER_E_{suffix}"
    data, files = {}, {}
    for name in ("metrics.json", "results.json", "config.json", "summary.md", "diagnosis.md", "exp_card.md"):
        relative = root / name
        path = repo / relative
        if not path.is_file():
            continue
        raw = path.read_bytes()
        files[name] = {"path": relative.as_posix(), "sha256": hashlib.sha256(raw).hexdigest()}
        data[name] = json.loads(raw) if name.endswith(".json") else raw.decode("utf-8")
    require("metrics.json" in data, f"Missing required archive metrics for {suffix}")
    return data, files


def report_refs(data, files):
    refs = []
    for name in ("summary.md", "diagnosis.md"):
        for line, text in enumerate(data.get(name, "").splitlines(), 1):
            if CONCLUSION.search(text) and len(refs) < 8:
                refs.append({"file": files[name]["path"], "line": line, "statement": safe(text)})
    return refs


def archive_git(metrics, config):
    keys = ("git_commit", "git_short_commit", "base_git_commit", "base_commit", "source_base", "base")
    refs = {}
    for source, mapping in (("metrics", metrics), ("metrics.environment", metrics.get("environment", {})),
                            ("config.plan", config.get("plan", {})), ("config.environment", config.get("environment", {}))):
        digests = {key: mapping[key] for key in keys if isinstance(mapping.get(key), str)
                   and re.fullmatch(r"[a-f0-9]{7,40}", mapping[key])}
        if digests:
            refs[source] = digests
    return refs


OUTCOME_FIELDS = ("planned_items", "placed_items", "placed_volume_ratio", "placed_mass_ratio", "max_height_mm",
                  "envelope_utilization", "fixed_container_volume_utilization", "completed", "termination",
                  "termination_reason", "termination_category")


def normalize_results(tag, metrics, results):
    """Use historical result type to define its denominator and v2 population."""
    if "episodes" in results:
        episodes = results["episodes"]
        steps = [step for episode in episodes for step in episode["steps"]]
        attempted = sum(step["network_attempted"] is True for step in steps)
        require(attempted == metrics["total_network_calls_recorded"] == metrics["total_api_calls_attempted"],
                f"{tag} episode call counts differ")
        require(len(episodes) == metrics["denominator_planned_episodes"] == results["planned_episode_count"],
                f"{tag} episode denominator differs")
        monitor = counts(step.get("monitor_status") for step in steps)
        require(monitor == sum_counts(episode["monitor_statuses"] for episode in episodes),
                f"{tag} episode monitor counts differ")
        native = sum(step["network_attempted"] is True and step["selection_status"] == "selected"
                     for episode in episodes if episode["method_id"] == "M0_F0_N" for step in episode["steps"])
        orders = [pick(row, OUTCOME_FIELDS + ("task_id", "job_id", "method_id", "execution_status", "executed",
                                             "api_calls_attempted", "repeat_idx", "monitor_statuses"))
                  for row in episodes]
        return attempted, {"unit": "episode_steps", "counts": monitor}, {"episodes": orders, "native_m0": native}

    if "orders" in results:
        orders = results["orders"]
        steps = [step for row in orders for step in (row.get("decisions") or [])]
        attempted = sum(step.get("network_attempted") is True for step in steps)
        require(attempted == metrics["network_attempts"] and len(orders) == metrics["planned_orders"],
                f"{tag} closed-loop denominator differs")
        monitor = counts(step.get("monitor_status") for step in steps)
        require(monitor == sum_counts(row.get("monitors") or {} for row in orders),
                f"{tag} closed-loop monitor counts differ")
        native = sum(step.get("network_attempted") is True and step["native_status"] == "selected"
                     for row in orders if row["arm"] == "M0_F0_N" for step in (row.get("decisions") or []))
        clean = [pick(row, ("repeat", "job", "arm", "termination", "monitors", "projections", "executed", "order_endpoint"))
                 | pick(row.get("geometry") or {}, OUTCOME_FIELDS) for row in orders]
        return attempted, {"unit": "suffix_steps", "counts": monitor}, {"orders": clean, "native_m0": native}

    if "slots" in results:
        slots = results["slots"]
        attempted = sum(row["network_attempted"] is True for row in slots)
        is_probe = "planned_slot_count" in metrics
        call_key = "network_calls_recorded" if is_probe else "actual_network_attempts_flagged"
        count_key = "planned_slot_count" if is_probe else "planned_slots"
        require(attempted == metrics[call_key] and len(slots) == metrics[count_key], f"{tag} slot denominator differs")
        monitor_key = "post_selection_stability_v2" if is_probe else "v2"
        monitor = counts((row.get(monitor_key) or {}).get("status") for row in slots)
        if not is_probe:
            require(monitor == sum_counts([metrics["v2_statuses"]]), f"{tag} slot monitor counts differ")
        native = sum(row.get("arm") == "M0_F0_N" and row["network_attempted"] is True and row["status"] == "selected"
                     for row in slots)
        clean = [pick(row, ("slot_id", "state_id", "task_id", "arm", "condition_id", "choice", "selection_status",
                           "status", "parse_status", "action_category", "selected_display_id", "execution_status",
                           "network_attempted", "http_status", "usage", "top_margin", "choice_category"))
                 | {"v2_status": (row.get(monitor_key) or {}).get("status")} for row in slots]
        return attempted, {"unit": "slots", "counts": monitor}, {"slots": clean, "native_m0": native}

    require(not results or tag == "RETRIEVAL_DIAG", f"{tag} has an unrecognized results denominator")
    attempts = metrics.get("real_api_calls_executed", metrics.get("api_calls_attempted", metrics.get("api_calls")))
    if tag == "E3p":
        attempts = metrics["isolation"]["model_api_calls"]
    require(attempts == 0, f"{tag} offline API count is not explicitly zero")
    return attempts, offline_monitors(tag, metrics), {}


def offline_monitors(tag, metrics):
    if tag == "E3c":
        branches = metrics["question_a_counterfactual_upper_bound"]["branches_by_fallback"]
        return {"unit": "counterfactual_branch_steps",
                "counts": sum_counts(row["monitor_statuses"] for rows in branches.values() for row in rows)}
    if tag == "E3d":
        rows = metrics["question_2_baseline_upper_bound_deltas"]["per_task_runs"]
        return {"unit": "local_steps_across_top_k_arms", "counts": sum_counts(row["monitor_statuses"] for row in rows)}
    if tag == "E3f_DIAG":
        return {"unit": "archived_state_trajectory_checks",
                "counts": counts(row["v2_trajectory_monitor_status"] for row in metrics["state_audit"])}
    if tag == "E3h":
        return {"unit": "development_trajectory_steps",
                "counts": counts(step["monitor_status"] for row in metrics["development_orders"] for step in row["steps"])}
    if tag == "E3l":
        return {"unit": "separate_same_state_projection_arms",
                "by_arm": {arm: row["v2_counts"] for arm, row in metrics["single_step"].items()}}
    if tag == "E3p":
        return {"unit": "stress_steps_by_policy_and_arm", "by_arm": {
            policy: {arm: sum_counts(row[arm]["v2"] for row in metrics["stress_orders"] if row["policy"] == policy)
                     for arm in ("reference", "floor_only", "layer_deck")}
            for policy in metrics["stress_summary"]
        }}
    return {"unit": "NOT_RECORDED_FOR_THIS_SCOPE"}


KEY_METRICS = {
    "RETRIEVAL_DIAG": ("corpus_C1_44_STATES_summary", "corpus_JN4_216_STEPS_summary", "historical_jn4_archived_baseline"),
    "E2": ("rollup_mistake_states_by_condition", "rollup_retention_state_by_condition", "control_state_byte_equality"),
    "E3": ("by_method", "by_task", "nonhit_f0_check_count", "nonhit_byte_equal_to_f0_n_all_passed",
           "nonhit_byte_equal_to_f1_n_all_passed"),
    "E3c": ("question_a_counterfactual_upper_bound", "question_b_cross_source_prevalence", "question_c_public_features_and_fast_fail"),
    "E3d": ("equivalence_verification", "question_3_go_nogo_decision"),
    "E3f_DIAG": ("coverage", "by_corpus_source", "matrix", "opening"),
    "E3f_LIVE": ("by_task", "fast_fail", "tokens"),
    "E3g": ("e3f_attribution", "gate"),
    "E3h": ("summary", "scope", "isolation"),
    "E3i": ("by_task", "fast_fail", "tokens"),
    "E3j": ("diagnosis", "dry_run"),
    "E3k": ("by_state", "decision", "consumption_by_arm"),
    "E3l": ("single_step", "suffix_by_scope", "extra_input_tokens"),
    "E3m": ("decision", "pairs", "orders_at_endpoint", "planned_orders", "token_usage_by_arm"),
    "E3n": ("equivalence_counts", "calibration", "http_error_capture", "peaks", "recommendation", "development_counts"),
    "E3o": ("decision", "pairs", "orders_at_endpoint", "planned_orders", "tokenization_calibration", "token_usage_by_arm"),
    "E3p": ("decision", "stress_summary", "stress_vs_floor_only", "historical_new_monitor_stops"),
}


def task_ids(metrics, results, config):
    ids = set()
    for key in ("by_task", "by_state", "per_state_condition", "frozen", "diagnosis", "dry_run"):
        mapping = metrics.get(key)
        if isinstance(mapping, dict):
            ids.update(mapping)
    ids.update(metrics.get("tasks_covered", []))
    for key in ("episodes", "slots", "orders"):
        for row in results.get(key, []):
            ids.update(row[field] for field in ("task_id", "state_id", "job") if row.get(field))
    for key in ("state_audit", "development_orders", "development", "stress_orders"):
        for row in metrics.get(key, []):
            ids.update(row[field] for field in ("task_id", "component_id", "component") if row.get(field))
    if "component" in config.get("plan", {}):
        ids.add(config["plan"]["component"])
    if "question_a_counterfactual_upper_bound" in metrics:
        ids.add(metrics["question_a_counterfactual_upper_bound"]["task_id"])
    ids.update(metrics.get("e3f_attribution", {}).get("by_task", {}))
    for corpora in results.get("per_preset_records", {}).values():
        for rows in corpora.values():
            ids.update(row["task_id"] for row in rows)
    return sorted(ids)


def archive_row(repo, tag, suffix):
    data, files = source_files(repo, suffix)
    metrics = data["metrics.json"]
    results, config = data.get("results.json", {}), data.get("config.json", {})
    attempts, monitor, observations = normalize_results(tag, metrics, results)
    mode = "DRYRUN" if suffix.endswith("_DRYRUN") else "LIVE" if suffix.endswith("_LIVE") else OFFLINE_TYPES.get(tag, "DIAG")
    plan = config.get("plan", {})
    budget = metrics.get("max_sends_budget", metrics.get("max_sends", plan.get("experiment", {}).get("max_sends")))
    retries = metrics.get("max_retries", plan.get("experiment", {}).get("max_retries"))
    if mode not in {"LIVE", "DRYRUN"}:
        budget = 0
    if mode == "LIVE":
        require(budget is not None and attempts <= budget and retries == 0, f"{tag} real budget contract differs")
    family = "E2" if tag.startswith("E2") else "E3"
    fields = KEY_METRICS.get(tag, KEY_METRICS[family])
    decision = (metrics.get("decision") or metrics.get("fast_fail", {}).get("recommendation")
                or metrics.get("question_3_go_nogo_decision", {}).get("decision")
                or metrics.get("question_c_public_features_and_fast_fail", {}).get("fast_fail_decision")
                or metrics.get("opening", {}).get("verdict"))
    exposure = metrics.get("exposure_disclosure", metrics.get("exposure"))
    if exposure is None:
        exposure = "BED_BPP_V1_COMPONENT_DEVELOPMENT" if tag in {"E3h", "E3i", "E3m", "E3o"} else "MIXED_OR_NOT_EXPLICITLY_LABELED"
    key_metrics = pick(metrics, fields)
    if tag == "E3n":
        key_metrics["http_error_capture"] = {
            code: pick(row, ("retained_bytes",)) for code, row in metrics["http_error_capture"].items()
        }
    return safe({
        "id": tag, "mode": mode, "exposure": exposure, "tasks": task_ids(metrics, results, config),
        "source_scope": SOURCE_SCOPE.get(tag, "历史项目已暴露探索"),
        "archive_experiment_id": metrics.get("experiment_id"),
        "calls": {"attempted": attempts, "historical_budget_cap": budget,
                  "reserved": metrics.get("send_reservations", metrics.get("reserved_slots")),
                  "unknown": metrics.get("unknown_network_outcomes"),
                  "new_this_run": metrics.get("new_sends_this_run"),
                  "configured_max_retries": retries,
                  "retries_reported": 0 if attempts == 0 or retries == 0 else None},
        "monitor": monitor, "git": archive_git(metrics, config), "files": files,
        "decision": decision, "report_evidence": report_refs(data, files),
        "frozen_decision_rule": plan.get("decision_rule"),
        "key_metrics": key_metrics, "observations": observations,
    }), metrics, data


def holdout_budget(diagnosis, e3o, orders):
    """Use E3h published aggregate and E3o telemetry; no formal inputs are opened."""
    static = re.search(r"正式池 (\d+) 单仅做静态必要条件检查，(\d+) 单未通过", diagnosis)
    cap = re.search(r"保守上限 `(\d+) × (\d+) = (\d+)`", diagnosis)
    require(static and cap, "E3h published holdout aggregate is missing")
    orders_frozen, static_failures = map(int, static.groups())
    old_arms, items, old_cap = map(int, cap.groups())
    require(old_arms * items == old_cap, "E3h historical cap is inconsistent")
    calibration = e3o["tokenization_calibration"]
    steps = calibration["steps"]
    starting_placements = {}
    by_arm = Counter()
    for step in steps:
        key = (step["repeat"], step["arm"])
        starting_placements[key] = min(starting_placements.get(key, step["placed_before"]), step["placed_before"])
        by_arm[step["arm"]] += 1
    opportunities = Counter()
    for order in orders:
        key = (order["repeat"], order["arm"])
        opportunities[order["arm"]] += order["geometry"]["planned_items"] - starting_placements[key]
    require(sum(by_arm.values()) == calibration["observed_steps"] == e3o["network_attempts"],
            "E3o denominator differs from historical attempts")
    rate = Decimal(sum(by_arm.values())) / sum(opportunities.values())
    scenarios = {}
    for label, arms in zip(SCENARIOS, (0, 2, old_arms)):
        hard_cap = arms * items
        scenarios[label] = {"remote_arms": arms, "hard_cap": hard_cap,
                            "planning_proxy_ceiling": int((rate * hard_cap).to_integral_value(rounding=ROUND_CEILING)),
                            "sensitivity_25_to_60_percent": [
                                int((fraction * hard_cap).to_integral_value(rounding=ROUND_CEILING))
                                for fraction in (Decimal("0.25"), Decimal("0.60"))],
                            "actual_calls": 0, "authorized_calls": 0, "max_retries": 0}
    return {
        "formal_order_count": orders_frozen, "static_necessary_condition_failures": static_failures,
        "formal_planned_items": items, "observed_e3o_calls_by_arm": dict(by_arm),
        "observed_e3o_remaining_item_opportunities_by_arm": dict(opportunities),
        "e3o_call_fraction": float(rate), "scenarios": scenarios,
        "recommendation": "FROZEN_NOT_RUN",
        "tokenization": pick(calibration, ("observed_steps", "min_tok_per_byte", "max_tok_per_byte",
                                           "weighted_mean_tok_per_byte", "peak_input_tokens", "peak_compact_bytes",
                                           "headroom_projection")),
    }


def reconcile_near_tie(rows, e3p):
    original = e3p["historical_m0"]
    mapping = {"E3b": "E3b_LIVE", "E3f": "E3f_LIVE", "E3i": "E3i", "E3k": "E3k", "E3m": "E3m", "E3o": "E3o"}
    baseline = {stage: rows[tag]["observations"]["native_m0"] for stage, tag in mapping.items()}
    require(baseline == {stage: row["archived"] for stage, row in original.items()},
            "E3p's native M0 denominators differ from archived tracked result rows")
    early = {tag: rows[tag]["observations"]["native_m0"] for tag in ("E3_LIVE", "E3e_LIVE")}
    return {"included_by_stage": baseline, "included_total": sum(baseline.values()),
            "near_ties": sum(row["near_ties"] for row in original.values()),
            "changes": sum(row["changed"] for row in original.values()),
            "earlier_native_m0_counts_outside_e3p": early,
            "earlier_native_m0_count": sum(early.values()),
            "earlier_near_tie_outcomes": "NOT_REPLAYED_IN_E3P",
            "historical_changed_suffixes": e3p["historical_changed_suffixes"]}


def run(repo):
    with offline_guard() as guards:
        expected = {f"EXP_TIER_E_{suffix}" for suffix in SOURCES.values()}
        observed = {path.name for path in (repo / OUTPUTS).glob("EXP_TIER_E_*")
                    if path.is_dir() and path.name != OUTPUT.name}
        require(expected == observed, f"Archive coverage changed (missing {sorted(expected - observed)}, extra {sorted(observed - expected)})")
        rows, metrics, data = {}, {}, {}
        for tag, suffix in SOURCES.items():
            rows[tag], metrics[tag], data[tag] = archive_row(repo, tag, suffix)
        near_tie = reconcile_near_tie(rows, metrics["E3p"])
        budget = holdout_budget(data["E3h"]["diagnosis.md"], metrics["E3o"], data["E3o"]["results.json"]["orders"])
        fit = metrics["E3l"]["single_step"]
        token = metrics["E3o"]["tokenization_calibration"]
        e3p = metrics["E3p"]
        atlas = {
            "version": 1, "baseline": BASE,
            "inventory": {"archives": len(rows), "by_mode": dict(Counter(row["mode"] for row in rows.values())),
                          "recorded_live_attempts": sum(row["calls"]["attempted"] for row in rows.values() if row["mode"] == "LIVE")},
            "isolation": {"model_api_calls": 0, "network_requests": 0, "credential_reads": 0,
                          "pool1_manifest_opens": 0, "pool1_raw_order_opens": 0, "pool1_candidate_enumerations": 0,
                          "blocked_accesses": dict(guards)},
            "archives": rows, "near_tie_scope": near_tie, "holdout_decision": budget,
            "figure_data": {
                "retrieval_and_ablation": {"E2b": metrics["E2b_LIVE"]["rollup_mistake_states_by_condition"],
                                           "E3k": metrics["E3k"]["by_state"], "E3l": fit,
                                           "projection_extra_tokens": metrics["E3l"]["extra_input_tokens"]},
                "compact": {"steps": token["steps"], "calibration": budget["tokenization"],
                            "development_equivalence": metrics["E3n"]["equivalence_counts"]},
                "closed_loop": {"E3e": rows["E3e_LIVE"]["observations"]["episodes"],
                                "E3m": rows["E3m"]["observations"]["orders"], "E3m_decision": metrics["E3m"]["decision"],
                                "E3o": rows["E3o"]["observations"]["orders"], "E3o_pairs": metrics["E3o"]["pairs"],
                                "E3o_http_200": sum(step.get("http_status") == 200 for order in data["E3o"]["results.json"]["orders"]
                                                   for step in order["decisions"]),
                                "E3p_bifurcation": e3p["bifurcation"], "E3p_decision": e3p["decision"]},
                "development": {"E3h": metrics["E3h"]["summary"], "E3p_vs_baseline": e3p["stress_summary"],
                                "E3p_vs_floor": e3p["stress_vs_floor_only"], "E3p_orders": e3p["stress_orders"]},
            },
        }
        return safe(atlas)


def number(value):
    return "UNKNOWN" if value is None else str(value)


def render_report_evidence(atlas):
    """Single source for the numeric block embedded in the tracked report."""
    figs, holdout = atlas["figure_data"], atlas["holdout_decision"]
    transport = holdout["tokenization"]
    projection = figs["retrieval_and_ablation"]
    strict = projection["E3l"]["same_object_id"]
    naive = projection["E3l"]["M4-NaiveMask"]
    scope = atlas["near_tie_scope"]
    e3o = figs["closed_loop"]["E3o_pairs"]
    e3p = figs["development"]["E3p_vs_floor"]
    frozen = holdout["formal_order_count"]
    failures = holdout["static_necessary_condition_failures"]
    total = holdout["formal_planned_items"]
    entries = [
        f"归档 {atlas['inventory']['archives']} 包，历史确认尝试 {atlas['inventory']['recorded_live_attempts']} 次。",
        f"E3o 紧凑版 {transport['observed_steps']} 步，HTTP 200 {figs['closed_loop']['E3o_http_200']} 次。"
        f" 输入峰值 {transport['peak_input_tokens']:,} tokens / {transport['peak_compact_bytes']:,} B。"
        f" 实测区间 {transport['min_tok_per_byte']:.6f}–{transport['max_tok_per_byte']:.6f} tok/B，"
        f" 加权均值 {transport['weighted_mean_tok_per_byte']:.6f} tok/B。",
        f"E3l 焦点槽的上层逃逸为 NaiveMask {naive['focus_floor_to_upper']}/{naive['focus_slots']}、"
        f"同箱投影 {strict['focus_floor_to_upper']}/{strict['focus_slots']}。"
        f"同箱投影广义改善 {strict['focus_broad_gains']}/{strict['focus_slots']}、"
        f"严格改善 {strict['focus_strict_gains']}/{strict['focus_slots']}、"
        f"对照改选 {strict['control_changes']}/{strict['control_slots']}，额外输入 {projection['projection_extra_tokens']} tokens。",
        "E3o 两组 M4 相对 M0 的装入差为 "
        + "、".join(f"{e3o[repeat]['delta']['placed_items']:+d} 件" for repeat in sorted(e3o))
        + f"。E3p 裁决 `{figs['closed_loop']['E3p_decision']}`。",
        f"E3p 原生 M0 审计 {scope['included_total']} 条，近打平 {scope['near_ties']} 条，改选 {scope['changes']} 条。"
        f"早期 E3/E3e 另有 {scope['earlier_native_m0_count']} 条，只登记存在与覆盖口径。",
        f"池 1 静态聚合为 {frozen} 单、{total} 件，{failures} 单未通过静态必要条件。"
        f" E3o 发送比例代理为 {holdout['e3o_call_fraction']:.2%}。",
    ]
    for policy in ("local_geometry", "local_first_test_double"):
        whole, large = e3p[policy]["all"], e3p[policy]["31–40"]
        entries.append(f"E3p 相对仅地板规则，`{policy}` 全 12 单胜/平/负 "
                       f"{whole['win']}/{whole['tie']}/{whole['loss']}，净增 {whole['net_placed']:+d} 件。"
                       f"31–40 件档胜/平/负 {large['win']}/{large['tie']}/{large['loss']}。")
    table = ["| 终态 | 远程臂 | 硬上限 | 规划代理 | 25%–60% 情景 | 本轮授权 |",
             "|---|---:|---:|---:|---:|---:|"]
    for index, scenario in enumerate(SCENARIOS, 1):
        row = holdout["scenarios"][scenario]
        low, high = row["sensitivity_25_to_60_percent"]
        table.append(f"| {index} | {row['remote_arms']} | {row['hard_cap']} | "
                     f"{row['planning_proxy_ceiling']} | {low}–{high} | {row['authorized_calls']} |")
    return "\n".join([START, *[f"- {line}" for line in entries], "", *table, END])


def render_atlas(atlas):
    rows = ["# Tier-E E2–E3p 证据图谱", "",
            "历史发送与监测按原包计数。离线预检的配置上限只表示模拟中的预算参数。"
            "历史证据复用和替身轨迹独立保留，监测计数跨包不可累加。"
            "主表与投稿边界见仓库阶段总结。", "",
            "| 阶段 | 类别 | 暴露口径 | 调用 / 配置上限 | 重试 | v2 范围与计数 | 原归档判定 | Git |",
            "|---|---|---|---|---:|---|---|---|"]
    for tag in SOURCES:
        row = atlas["archives"][tag]
        call = row["calls"]
        monitor = row["monitor"]
        count_objects = monitor.get("counts", monitor.get("by_arm"))
        status = monitor["unit"]
        if count_objects is not None:
            status += " " + json.dumps(count_objects, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        verdict = row["decision"] or ("见归档结论" if row["report_evidence"] else "未结构化登记")
        git_map = row["git"]
        git = next((git_map[source][key] for source in ("metrics", "metrics.environment", "config.plan", "config.environment")
                    for key in ("git_commit", "git_short_commit", "base_git_commit", "base_commit", "source_base", "base")
                    if key in git_map.get(source, {})), "UNKNOWN")
        metric_path = "../" + Path(row["files"]["metrics.json"]["path"]).relative_to(OUTPUTS).as_posix()
        rows.append(f"| [{tag}]({metric_path}) | {row['mode']} | {row['exposure']} "
                    f"| {call['attempted']}/{number(call['historical_budget_cap'])} "
                    f"| {number(call['retries_reported'])} | {status} | {verdict} | `{git[:9]}` |")
    rows.extend(["", render_report_evidence(atlas).replace(START + "\n", "").replace("\n" + END, ""), ""])
    return "\n".join(rows)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=Path.cwd())
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument("--check", action="store_true", help="Compare recomputed artifacts and tracked evidence block without writing")
    selection.add_argument("--section", help="Print a dot-separated JSON path from the recomputed atlas")
    selection.add_argument("--report-evidence", action="store_true", help="Print the generated tracked-report evidence block")
    opts = parser.parse_args(argv)
    atlas = run(opts.repo)
    if opts.section:
        value = atlas
        for key in opts.section.split("."):
            value = value[key]
        print(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True))
        return
    if opts.report_evidence:
        print(render_report_evidence(atlas))
        return
    artifacts = {"metrics.json": json.dumps(atlas, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False) + "\n",
                 "atlas.md": render_atlas(atlas)}
    output = opts.repo / OUTPUT
    if opts.check:
        for name, expected in artifacts.items():
            require((output / name).read_text(encoding="utf-8") == expected, f"Atlas artifact differs: {name}")
        text = (opts.repo / REPORT).read_text(encoding="utf-8")
        require(text.count(START) == text.count(END) == 1 and render_report_evidence(atlas) in text,
                "Tracked report evidence block differs")
    else:
        output.mkdir(parents=True, exist_ok=True)
        for name, contents in artifacts.items():
            (output / name).write_text(contents, encoding="utf-8")
    print(f"Verified atlas with {atlas['inventory']['archives']} historical archives")


if __name__ == "__main__":
    main()

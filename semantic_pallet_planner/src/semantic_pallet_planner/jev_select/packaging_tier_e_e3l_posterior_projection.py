"""Public posterior projection and frozen-prefix counterfactuals, entirely offline."""
from __future__ import annotations

import argparse
from collections import Counter
from decimal import Decimal
from pathlib import Path

from . import dataset_packaging, episode, packaging_remote, selector
from . import packaging_tier_e_e3f_step as step
from . import packaging_tier_e_e3k_m3v2_ablation as ablation
from .contracts import digest

e3, diag, pool, design = ablation.e3, ablation.diag, ablation.pool, ablation.design
holdout, memory, probe = pool.holdout, ablation.memory, ablation.probe
require, read = probe._require, diag.read_json
OUTPUT = diag.OUTPUTS / "EXP_TIER_E_20261211_E3L_POSTERIOR_PROJECTION_OFFLINE"
BASELINE = "baseline_4/D0002"
SUFFIX_STATES = (BASELINE, "00100090/D0003", "00100555/D0002")
NAIVE = "M4-NaiveMask"
SCOPES = ("any_floor", "same_physical_spec", "same_object_id")
METHODS = (NAIVE, *SCOPES)
M0, V1, V2 = ablation.ARMS
POLICIES = ("local_geometry", "local_first_test_double")
CONTROL_STATES = ("00100150/D0003", "00101121/D0004", "00102102/D0003")
FOCUS_STATES = SUFFIX_STATES[1:]


def physical_spec(row):
    size = row["dimensions_mm"]
    return (size["length"], size["width"], size["height"], row["mass_kg"], row["max_top_load_kg"])


def project(criteria, specs, probabilities, original, gate_hit, method):
    """Select once using only observable candidate features and the returned M0 distribution."""
    require(method in METHODS, "UNKNOWN_PROJECTION_METHOD")
    require(original in criteria and probabilities.keys() == criteria.keys(), "PROBABILITY_POOL_MISMATCH")
    if not gate_hit:
        return original, "GATE_MISS"
    start = criteria[original]
    start_features = start["features"]
    start_box = start["pick_object"]
    floor_start = start["pose"]["z_base_mm"] == 0
    if method != NAIVE and not (floor_start and start_features["is_floor_fit_dominated"]):
        return original, "M0_NOT_DOMINATED_FLOOR"

    def eligible(row):
        floor = row["pose"]["z_base_mm"] == 0
        if not floor:
            return method == NAIVE
        if row["features"]["is_floor_fit_dominated"]:
            return False
        box = row["pick_object"]
        if method == "same_object_id":
            return box == start_box
        if method == "same_physical_spec":
            return specs[box] == specs[start_box]
        return True

    options = [label for label, row in criteria.items() if eligible(row)]
    if not options:
        return original, "NO_ADMISSIBLE_REPLACEMENT"

    def rank(label):
        feat = criteria[label]["features"]
        return (-Decimal(str(probabilities[label])), -feat["geometry_score"], feat["min_wall_clearance_mm"],
                label)

    best = min(options, key=rank)
    return best, "PROJECTED" if best != original else "UNCHANGED_AFTER_MASK"


def development_inputs(repo):
    components, formal, development, history = pool.split_metadata(repo)
    pool.authorize_targets(pool.TARGETS, formal, development, history)
    require(holdout.file_sha(repo / pool.POOL2) == pool.SEALED_INPUTS[pool.POOL2], "POOL2_MANIFEST_CHANGED")
    manifest = read(repo / pool.POOL2)
    entries = {row["component_id"]: row for row in manifest["orders"]}
    require(list(entries) == development and set(manifest["recorded_exposure_and_test_component_ids"]) == history,
            "POOL2_SPLIT_CHANGED")
    source_cfg = read(repo / "semantic_pallet_dataset_v1/configs/mvd_v0.1.json")
    weights = read(repo / "semantic_pallet_dataset_v1/statistics/dataset_summary.json")["weight_class_thresholds_kg"]
    spec, normalizer = dataset_packaging.packaging_spec(), holdout.load_normalizer(repo)
    tasks = {cid: holdout.development_task(entries[cid], pool.load_target_order(repo / holdout.RAW, entries[cid]),
                                           spec, source_cfg, weights, normalizer) for cid in pool.TARGETS}
    aliases = {cid: set(components[cid].identities) for cid in pool.TARGETS}
    return tasks, digest(manifest), aliases


def archive_v2_pairs(repo, cid, target, repeats):
    base_archive = ablation.LIVE
    slots = read(repo / base_archive / "config.json")["plan"]["slots"]
    selected = [row for row in slots if row["task_id"] == cid]
    require(len(selected) == 9, "E3K_ARCHIVE_DENOMINATOR_CHANGED", cid)
    index = {}
    for row in selected:
        arm, repeat, slot = row["arm"], row["repeat"], row["slot_id"]
        raw = repo / base_archive / "raw"
        request = read(raw / f"{slot}.request.json")
        response = read(raw / f"{slot}.response.json")
        for record in (request, response):
            probe.assert_desensitized_artifact(record)
            require(record["slot_id"] == slot and record["method_id"] == arm
                    and record["request_body_sha256"] == digest(request["request_body"]),
                    "E3K_REQUEST_RESPONSE_BINDING_CHANGED", slot)
        answer = response["raw_response_json"]["answers"]["next_action"]
        public = request["request_body"]
        require(response["parse_status"] == "selected" and response["transport_origin"] == "jev"
                and response["network_attempted"] is True and response["http_status"] == 200
                and response["served_model"] == probe.DEFAULT_MODEL and answer["choice"] == response["selected_display_id"]
                and answer["probabilities"].keys() == target["criteria"].keys()
                and response["selected_candidate_digest"] == digest(target["candidates"][answer["choice"]]),
                "E3K_RESPONSE_CHANGED", slot)
        if arm != V2:
            require(digest(public) == digest(repeats[repeat - 1][arm != M0]["request"]),
                    "E3K_LEGACY_ARM_DIFFERS", slot)
        else:
            require(digest(public) == target["aligned_digest"], "E3K_V2_ANCHOR_CHANGED", slot)
        index[repeat, arm] = {"slot": slot, "answer": answer, "response_digest": digest(response), "request": public}
    return [(index[repeat, M0], index[repeat, V1], index[repeat, V2]) for repeat in range(1, 4)]


def load_targets(repo):
    old_ids = [stem for archive, _, stem, _ in design.STATES.values() if archive != design.E3I]
    config = e3.make_e3_config(dry_run=True, allow_network=False, max_sends=0, task_ids=old_ids)
    dataset = e3.load_e3_dataset_bundle(repo, config)
    require(dataset["data_identity"] == step.DATA_IDENTITY, "EXPOSED_DATA_IDENTITY_CHANGED")
    tasks = {row["task_id"]: row for row in dataset["selected_tasks"]}
    dev_tasks, dev_identity, dev_aliases = development_inputs(repo)
    i_starts = read(repo / pool.LIVE / "config.json")["plan"]["starts"]
    aligned = read(repo / design.OUTPUT / "metrics.json")
    library = memory.build_default_tier_e_library(repo)
    require(library["library_digest"] == step.LIBRARY_DIGEST == aligned["library_digest"], "TRAINING_CARDS_CHANGED")
    gate = diag.retrieval_config(.86) | {"max_upper_geometry_advantage": 0.0}
    targets = {}
    for name, (archive, cid, stem, _) in design.STATES.items():
        identity = dev_identity if archive == design.E3I else dataset["data_identity"]
        task = dev_tasks[cid] if archive == design.E3I else tasks[stem]
        cfg = packaging_remote.load_remote_config(data_identity=identity, task_digest=digest(task), enabled=True)
        require(cfg["per_object_top_k"] == 16 and cfg["stability_monitor"]["algorithm"] == "pct_contact_network_v2",
                "OFFLINE_RUNTIME_CHANGED")
        if archive == design.E3I:
            ordinal = pool.TARGETS[cid][0]
            event = pool.replay_prefix(task, identity, ordinal)
            frozen = i_starts[task["task_id"]]
            aliases = dev_aliases[cid] | {cid}
            tags = aliases | {f"SG_{alias}" for alias in aliases} | {f"BEDBPP_COMPONENT_{cid}"}
        elif archive == design.E3F:
            event = step.replay_prefix(task, identity)
            frozen = step.STARTS[stem]
            tags = set(dataset["task_metadata"][stem]["source_tags"])
        else:
            binding = e3.load_saved_prefix(repo, "baseline_4", task, cfg)
            state = binding["state"]
            _, _, bundle, ctx = episode.decision_inputs(state, task, cfg, "E3L_C1", "E3L_C1_D0000")
            event = {"before": state, "bundle": bundle.data, "context": ctx.data}
            frozen = binding["evidence"]
            tags = set(dataset["task_metadata"][stem]["source_tags"])
        base, state = event["context"], event["before"]
        mapping = base["display_mapping"]
        hashes = {"state_digest": digest(state), "display_mapping_digest": digest(mapping),
                  "pool_digest": event["bundle"]["selectable_digest"]}
        require(all(hashes[key] == frozen[key] for key in hashes), "FROZEN_STATE_CHANGED", name)
        raw = design.archive_pairs(repo, archive, stem)
        require(all(digest(left["request"]) == digest(base["request_body"]) for left, _ in raw),
                "FROZEN_M0_BODY_CHANGED", name)
        geom = base["criteria"]
        candidate_by_id = {row["candidate_id"]: row for row in event["bundle"]["selectable_candidates"]}
        candidates = {label: candidate_by_id[row["candidate_id"]] for label, row in mapping.items()}
        require(all(digest(candidates[label]) == row["candidate_digest"] for label, row in mapping.items()),
                "CANDIDATE_BINDING_CHANGED", name)
        enriched = probe.enrich_public_criteria_with_2d_floor_features(base["model_state"], geom)
        criteria = memory.add_public_floor_fit_relations(enriched)
        fit = {row["candidate_id"]: set(row["fit_ids"])
               for row in diag.floor_geometry(base["model_state"], geom)["actions"] if row["status"] == "VALUE"}
        require(set(fit) == {label for label, row in criteria.items()
                             if row["pose"]["z_base_mm"] == 0}
                and all(len(ids) == criteria[label]["features"]["visible_buffer_floor_fit_count"]
                        for label, ids in fit.items()), "PUBLIC_FIT_RECOMPUTE_CHANGED", name)
        strict, broad = design.comparisons(geom, fit)
        query = memory.query_from_online_public(base["model_state"], geom, route="CHOICE_REQUIRED")
        entries, audit = memory.retrieve_experience(query, library, gate, excluded_sources=tags, public_criteria=geom)
        require(audit["gate_outcome"] == aligned["dry_run"][name]["retrieval"]["gate_outcome"]
                and audit["selected_card_ids"] == aligned["dry_run"][name]["retrieval"]["selected_card_ids"],
                "E3J_GATE_REFERENCE_CHANGED", name)
        specs = {row["object_id"]: physical_spec(row) for row in base["model_state"]["available_objects"]}
        target = {"name": name, "cid": cid, "task": task, "config": cfg, "state": state, "hashes": hashes,
                  "candidates": candidates, "criteria": criteria, "specs": specs, "fit": fit, "strict": strict,
                  "broad": broad, "gate_hit": bool(entries), "gate": audit,
                  "aligned_digest": aligned["dry_run"][name]["request_digest"], "archive": archive.name,
                  "raw": raw}
        if name in FOCUS_STATES:
            target["e3k_raw"] = archive_v2_pairs(repo, cid, target, raw)
        targets[name] = target
    return targets

def action(target, label):
    row = design.choice_details(target["criteria"], label)
    fit = target["fit"].get(label)
    return row | {"fit_ids": sorted(fit) if fit is not None else None,
                  "dominated_floor": target["criteria"][label]["features"].get("is_floor_fit_dominated", False)}


def describe_choice(target, original, label):
    selected = action(target, label)
    before = target["criteria"][original]["pick_object"]
    after = selected["box"]
    return selected | {
        "changed": label != original, "changed_box": after != before,
        "same_physical_spec": target["specs"][before] == target["specs"][after],
        "floor_to_upper": original in target["fit"] and label not in target["fit"],
        "strict_fs_gain": (original, label) in target["strict"],
        "broad_fs_gain": (original, label) in target["broad"],
    }


def single_steps(targets):
    slots = []
    for name, target in targets.items():
        batches = [(target["archive"], target["raw"])]
        if "e3k_raw" in target:
            batches.append((ablation.LIVE.name, target["e3k_raw"]))
        for archive, repeats in batches:
            for rep, arms in enumerate(repeats, 1):
                original = arms[0]["answer"]["choice"]
                probabilities = arms[0]["answer"]["probabilities"]
                actions = {}
                for arm, record in zip(ablation.ARMS, arms):
                    label = record["answer"]["choice"]
                    actions[arm] = describe_choice(target, original, label) | {
                        "status": "OBSERVED", "archive_slot": record["slot"],
                        "response_digest": record["response_digest"],
                        "m0_probability": probabilities[label],
                        "observed_probability": record["answer"]["probabilities"][label],
                        "v2": step.stable_record(target["state"], target["candidates"][label]),
                    }
                if V2 not in actions:
                    actions[V2] = {"status": "NOT_AVAILABLE", "reason": "NO_SAME_BATCH_V2_ARCHIVE"}
                projected = {method: project(target["criteria"], target["specs"], probabilities,
                                             original, target["gate_hit"], method) for method in METHODS}
                for method, (label, reason) in projected.items():
                    actions[method] = describe_choice(target, original, label) | {
                        "status": "OFFLINE_COUNTERFACTUAL", "reason": reason, "m0_probability": probabilities[label],
                        "v2": step.stable_record(target["state"], target["candidates"][label]),
                    }
                slots.append({"state": name, "archive": archive, "repeat": rep, "actions": actions,
                              "m0_probabilities": probabilities})
    return slots


class ForcedFirst:
    """Dispatch the frozen head action, then one fixed public local selector."""
    def __init__(self, label, policy, mapping_digest):
        self.label = label
        self.mapping_digest = mapping_digest
        self.continuation = diag.LocalSelector(
            "local_geometry_test_double" if policy == "local_geometry" else policy,
        )
        self.used = False

    def select(self, context, *, decision_id):
        if self.used:
            return self.continuation.select(context, decision_id=decision_id)
        require(digest(context.data["display_mapping"]) == self.mapping_digest, "SUFFIX_FIRST_POOL_CHANGED")
        self.used = True
        return selector.result(context, status="selected", source="test_double", label=self.label)


def replay_suffix(target, label, policy):
    task, cfg, state, hashes = (target[key] for key in ("task", "config", "state", "hashes"))
    job = f"E3L_{task['task_id']}__{label}__{policy}"
    seed = {"version": e3.PREFIX_PROTOCOL, "task_digest": digest(task), "config_digest": digest(cfg),
            "state": state, "cursor": state["arrival_count"], "evidence": hashes}
    runner = ForcedFirst(label, policy, hashes["display_mapping_digest"])
    outcome = episode.run_episode(task, runner, cfg, job_id=job, method="jev_no_memory", training_fork=seed)
    decisions = [event for event in outcome["events"] if event.get("decision_id")]
    require(runner.used and decisions and digest(decisions[0]["before"]) == hashes["state_digest"]
            and decisions[0]["bundle"]["selectable_digest"] == hashes["pool_digest"]
            and decisions[0]["selection"]["selected_display_id"] == label, "FORCED_SUFFIX_BINDING_CHANGED")
    reason = outcome["checkpoint"]["reason"]
    require(outcome["checkpoint"]["phase"] == "TERMINATED", "SUFFIX_DID_NOT_TERMINATE")
    trajectory = []
    for event in decisions:
        chosen = event["selection"]
        monitor = event["monitor"]
        if chosen:
            require(monitor is not None and monitor["status"] != "DISABLED", "SUFFIX_MONITOR_MISSING")
        trajectory.append({
            "decision_id": event["decision_id"], "event": event["event"], "reason": event["reason"],
            "label": chosen["selected_display_id"] if chosen else None,
            "candidate_id": chosen["selected_candidate_id"] if chosen else None,
            "monitor_status": monitor["status"] if monitor else None,
            "monitor_reason": monitor["result"]["reason_code"] if monitor else None,
            "placed_count": event["after"]["placed_count"],
        })
    if reason == "PREDICTED_STATIC_INSTABILITY":
        require(trajectory[-1]["monitor_status"] == "UNSTABLE"
                and decisions[-1]["action"] is None
                and decisions[-1]["before"] == decisions[-1]["after"], "UNSTABLE_SUFFIX_MUST_STOP_WITHOUT_COMMIT")
    return e3._compute_geometry_metrics(outcome["final_state"], task) | {
        "termination_reason": reason, "termination_category": e3.normalize_termination_category(reason),
        "v2": dict(Counter(row["monitor_status"] for row in trajectory if row["monitor_status"])),
        "first_label": label, "policy": policy, "trajectory": trajectory,
    }


def suffix_runs(targets, slots):
    variants, comparisons = {}, []
    for state in SUFFIX_STATES:
        target = targets[state]
        archive = ablation.LIVE.name if state in FOCUS_STATES else design.E3B.name
        observations = [row for row in slots if row["state"] == state and row["archive"] == archive]
        require(len(observations) == 3, "SUFFIX_REPEATS_CHANGED", state)
        for policy in POLICIES:
            for row in observations:
                baseline_key = None
                for method in (M0, V1, V2, *SCOPES):
                    action_row = row["actions"][method]
                    comparison = {"state": state, "policy": policy, "repeat": row["repeat"], "method": method,
                                  "archive": archive}
                    if action_row["status"] == "NOT_AVAILABLE":
                        comparisons.append(comparison | {"status": "NOT_AVAILABLE", "reason": "NO_V2_RESPONSE_FOR_PREFIX"})
                        continue
                    label = action_row["label"]
                    key = f"{state}|{policy}|{label}"
                    if key not in variants:
                        variants[key] = replay_suffix(target, label, policy)
                    result = variants[key]
                    if baseline_key is None:
                        baseline_key = key
                    baseline = variants[baseline_key]
                    delta = {metric: round(result[metric] - baseline[metric], 6)
                             if result[metric] is not None and baseline[metric] is not None else None
                             for metric in ("placed_items", "max_height_mm", "envelope_utilization")}
                    comparisons.append(comparison | {"status": "EXECUTED", "trajectory_key": key,
                                                      "baseline_key": baseline_key, "delta_vs_m0": delta})
    return {"unique_trajectories": variants, "comparisons": comparisons}


def twin_evidence(target):
    c15, c45 = (action(target, label) for label in ("C15", "C45"))
    b5, b4 = c15["box"], c45["box"]
    spec = target["specs"][b5]
    require((b5, b4) == ("B005", "B004") and spec == target["specs"][b4], "TWIN_SPEC_CHANGED")
    first, second = (target["criteria"][label]["pose"] for label in ("C15", "C45"))
    require(first == second and c15["fit_count"] == c45["fit_count"] == 2, "TWIN_POSE_OR_FIT_CHANGED")
    return {"boxes": [b5, b4], "size_lwh_mm": list(spec[:3]), "mass_kg": spec[3], "top_load_kg": spec[4],
            "same_pose": first, "candidates": [c15, c45],
            "same_fit_count": True, "same_fit_ids": c15["fit_ids"] == c45["fit_ids"],
            "e3k_preregistered_decision": "NO_GO_STOP_PROMPT_TUNING"}


def summarize(targets, slots, suffix):
    per_method = {}
    for method in METHODS:
        rows = [(slot["state"], slot["actions"][method]) for slot in slots]
        statuses = Counter(row["v2"]["status"] for _, row in rows)
        focus = [row for state, row in rows if state in FOCUS_STATES]
        controls = [row for state, row in rows if state in CONTROL_STATES]
        per_method[method] = {
            "slots": len(rows), "changed_slots": sum(row["changed"] for _, row in rows),
            "focus_slots": len(focus), "focus_floor_to_upper": sum(row["floor_to_upper"] for row in focus),
            "focus_strict_gains": sum(row["strict_fs_gain"] for row in focus),
            "focus_broad_gains": sum(row["broad_fs_gain"] for row in focus),
            "control_slots": len(controls), "control_changes": sum(row["changed"] for row in controls),
            "v2_counts": dict(statuses), "v2_stable_rate": statuses["STABLE"] / len(rows),
            "changed_v2_counts": dict(Counter(row["v2"]["status"] for _, row in rows if row["changed"])),
        }
    independent = {}
    for method in SCOPES:
        selected = [row for row in suffix["comparisons"] if row["method"] == method]
        # Multiple archived responses selecting the same head action share one deterministic outcome.
        unique = {(row["trajectory_key"], row["baseline_key"]): row for row in selected}
        by_state = {}
        for (key, base_key), item in unique.items():
            state = item["state"]
            result = suffix["unique_trajectories"][key]
            baseline = suffix["unique_trajectories"][base_key]
            d = item["delta_vs_m0"]
            stable = result["termination_category"] in {"COMPLETED", "EMPTY_POOL"}
            same_items = d["placed_items"] == 0
            comparable_env = d["envelope_utilization"] is not None
            improves = stable and (d["placed_items"] > 0 or (
                same_items and comparable_env and d["max_height_mm"] <= 0 and d["envelope_utilization"] >= 0
                and (d["max_height_mm"] < 0 or d["envelope_utilization"] > 0)
            ))
            regresses = (d["placed_items"] < 0 or
                         (same_items and comparable_env and (d["max_height_mm"] > 0 or d["envelope_utilization"] < 0))
                         or (not stable and baseline["termination_category"] in {"COMPLETED", "EMPTY_POOL"}))
            status = "MIXED" if improves and regresses else "POSITIVE" if improves else "NEGATIVE" if regresses else "NEUTRAL"
            by_state.setdefault(state, []).append({"policy": item["policy"], "label": result["first_label"],
                                                   "class": status, "delta": d})
        independent[method] = by_state
    return {"single_step": per_method, "suffix_by_scope": independent, "twin": twin_evidence(targets["00100555/D0002"])}

def run(repo):
    with step.offline() as guard:
        targets = load_targets(repo)
        slots = single_steps(targets)
        require(len(slots) == 24, "SINGLE_STEP_DENOMINATOR_CHANGED")
        suffix = suffix_runs(targets, slots)
        summary = summarize(targets, slots, suffix)
        frozen = {name: target["hashes"] | {"gate": target["gate"]} for name, target in targets.items()}
    require(dict(guard) == {"credential_reads": 0, "network_attempts": 0}, "OFFLINE_GUARD_FAILED")
    return {
        "source_base": "d17c9a2de", "api_calls": 0, "extra_input_tokens": 0, "offline_guard": dict(guard),
        "isolation": {"pool1_manifest_reads": 0, "pool1_order_reads": 0, "pool1_candidate_enumerations": 0,
                      "pool1_replays": 0, "bedbpp_decoded_components": sorted(pool.TARGETS)},
        "frozen": frozen, "archive_slots": slots, "suffix": suffix, **summary,
    }


def recommendation(metrics):
    eligible = []
    for method in SCOPES:
        development = metrics["suffix_by_scope"][method]["00100555/D0002"]
        all_positive = {row["policy"] for row in development} == set(POLICIES) and all(
            row["class"] == "POSITIVE" for row in development
        )
        one_step = metrics["single_step"][method]
        if (all_positive and one_step["control_changes"] == 0
                and one_step["focus_floor_to_upper"] == 0 and one_step["v2_stable_rate"] == 1):
            eligible.append(method)
    if eligible:
        return (
            f"池 2：建议仅申请 00100555 的定点后缀配对，优先验证 {', '.join(eligible)}。"
            "该建议依据开发状态两种续策均增装、该范围在对照中透传且单步 v2 全稳定。"
            "00100090 的结果随续策和首步变化，暂不扩大覆盖。实跑须另行授权。"
        )
    return (
        "池 2：暂缓付费后缀实跑。当前没有范围同时满足开发状态在两种续策均有收益、"
        "对照零改选及单步全稳定。保留 M0，"
        "以本地续策和逐轨迹结果进一步检查首步纠偏能否转化为整单收益。"
    )


def render(metrics):
    lines = [
        "# E3l · 公开后验投影与整单后缀", "",
        "0 API 调用、0 凭证读取、0 网络请求、0 额外输入 token。池 1 清单与订单零读取、零枚举、零回放。",
        "M0 请求和候选顺序保持原样。仅在 M0 返回概率后进行一次投影，独立 v2 在动作选定后运行。"
        "若监测失败，公共订单执行按原规则停单。",
        "", "## 单步反事实", "",
        "24 个归档 M0 槽，E3b/E3f/E3i 各状态三次，加上 E3k 两状态各三次。"
        "同批未采集的 M3-v2 标为缺测；每个实际或反事实动作均在冻结状态上独立复验 v2。",
        "",
        "| M4 变体 | 改选 / 全部 | 目标状态地板→上层 | 目标严格 / 广义几何改善 | 三对照改选 | 选后 STABLE |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    for method, row in metrics["single_step"].items():
        n = row["slots"]
        lines.append(f"| {method} | {row['changed_slots']}/{n} | "
                     f"{row['focus_floor_to_upper']}/{row['focus_slots']} | "
                     f"{row['focus_strict_gains']} / {row['focus_broad_gains']} | "
                     f"{row['control_changes']}/{row['control_slots']} | "
                     f"{row['v2_counts'].get('STABLE', 0)}/{n} |")
    twin = metrics["twin"]
    lines += [
        "", "NaiveMask 只屏蔽被支配地板候选，仍允许上层。StratumProj 仅在双门命中且 M0 选择被支配"
        "地板位时启动，保留地板层，再按原概率、几何分、墙距与标签序择优。空集合透传原动作。"
        "any_floor 可以换箱，same_physical_spec 可以换同规格箱，same_object_id 固定原箱。",
        "几何改善按可见地板 fit 集合严格扩大，分别使用同朝向及允许 0°/90° 旋转的同箱口径。"
        "这些是确定性动作审计，未借用 E3k 的概率边际规则改判历史实跑。",
        "",
        f"00100555 中 B004/B005 公开规格均为 {'×'.join(map(str, twin['size_lwh_mm']))} mm、"
        f"{twin['mass_kg']} kg、顶载 {twin['top_load_kg']} kg。C15/C45 均为 "
        f"x={twin['same_pose']['x_mm']:g}、y={twin['same_pose']['y_mm']:g}、"
        f"z={twin['same_pose']['z_base_mm']:g} mm、yaw={twin['same_pose']['yaw_deg']}°，fit 均为 2。"
        f"两者 fit ID 集合{'相同' if twin['same_fit_ids'] else '不同'}。"
        "同规格补充几何解释，个体 ID 和到货顺位仍不同，E3k 原预注册结论保持 NO-GO。",
        "",
        "## 整单后缀预检", "",
        "每个策略以同一冻结前缀和 M0 首步作为对照，分支首步之后固定 local_geometry 或 "
        "local_first_test_double。重复选中同一动作的分支复用同一确定性轨迹，完整关联保留在指标。"
        "00100090 与 00100555 用 E3k 同批首步；baseline_4 只有 E3b 的 M0 和 M3-v1，"
        "M3-v2 的三重复均缺测，单列 M3-v1 为历史对照。",
        "",
        "| 状态 | 续策 | 首步 | 装入/计划 | 垛高 mm | 包络利用率 | 终止 | v2 计数 |",
        "|---|---|---|---:|---:|---:|---|---|",
    ]
    suffix = metrics["suffix"]
    for key, result in suffix["unique_trajectories"].items():
        name = key.split("|")[0]
        util = result["envelope_utilization"]
        util_text = f"{util:.4f}" if util is not None else "—"
        statuses = ", ".join(f"{state} {n}" for state, n in sorted(result["v2"].items()))
        lines.append(f"| {name} | {result['policy']} | {result['first_label']} | "
                     f"{result['placed_items']}/{result['planned_items']} | {result['max_height_mm']:g} | "
                     f"{util_text} | {result['termination_reason']} | {statuses} |")
    lines += ["", "| 投影范围 | baseline_4 正/中/负 | 00100090 正/中/负 | 00100555 正/中/负 |",
              "|---|---:|---:|---:|"]
    for method, states in metrics["suffix_by_scope"].items():
        counts = []
        for name in SUFFIX_STATES:
            c = Counter(row["class"] for row in states[name])
            counts.append(f"{c['POSITIVE']}/{c['NEUTRAL']}/{c['NEGATIVE'] + c['MIXED']}")
        lines.append(f"| {method} | {' | '.join(counts)} |")
    lines += [
        "", "收益优先看装入件数。装入量持平时，垛高及包络利用率均不变差且至少一项改善才算正例。"
        "负例保留装入下降、同量下任一紧凑指标变差、或相较 M0 新增的 v2/技术终止。",
        "", recommendation(metrics),
        "池 1 Tier-P 继续永久冻结。本轮包含已暴露训练对照与 BED-BPP 组件级开发样本，"
        "属于离线局部干预与固定续策诊断。承载使用历史合成冻结参数，整单可行性及基础模型曝光未知。",
        "", "逐重复首步、投影理由、配对差值与每一步 v2 记录见 [metrics.json](metrics.json)。",
    ]
    return "\n".join(lines) + "\n"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-root", type=Path, default=Path.cwd())
    parser.add_argument("--output", type=Path, default=OUTPUT)
    args = parser.parse_args(argv)
    repo = args.repo_root.resolve()
    output = (repo / args.output).resolve()
    if output.exists():
        parser.error("Output must be a new directory.")
    metrics = run(repo)
    output.mkdir(parents=True)
    probe._atomic_write_json(output / "metrics.json", metrics)
    probe._atomic_write_text(output / "diagnosis.md", render(metrics))
    print({"api_calls": 0, "offline_guard": metrics["offline_guard"], "archive_slots": len(metrics["archive_slots"]),
           "unique_suffixes": len(metrics["suffix"]["unique_trajectories"])})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

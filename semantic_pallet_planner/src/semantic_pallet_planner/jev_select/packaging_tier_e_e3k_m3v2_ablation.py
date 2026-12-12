"""E3k three-arm, same-batch, single-step ablation on two frozen starts."""
from __future__ import annotations

import argparse
from collections import Counter
from decimal import Decimal
from pathlib import Path
import subprocess

from . import dataset_packaging
from . import packaging_tier_e_e3_episode as e3
from . import packaging_tier_e_e3f_cross_source_diag as diag
from . import packaging_tier_e_e3f_step as step
from . import packaging_tier_e_e3i_pool2_step as pool
from . import packaging_tier_e_e3j_m3v2_alignment_design as design
from . import packaging_tier_e_memory as memory
from . import packaging_tier_e_probe as probe
from .contracts import DecisionContext, canonical, digest

BASE = "5bfca2f05a5645c8230631ef41535a13be48b063"
LIVE = diag.OUTPUTS / "EXP_TIER_E_20261211_E3K_M3V2_ABLATION_LIVE"
M0, V1, V2 = ARMS = ("M0_F0_N", "M3_v1", "M3_v2")
DEV, EXPOSED = "00100555", "00100090"
STARTS = {DEV: ("00100555/D0002", "C26"), EXPOSED: ("00100090/D0003", "C18")}
MAX_SENDS, REPEATS = 18, 3
holdout = pool.holdout
read, require = diag.read_json, probe._require

CRITERIA = (
    "主指标为同批 M0→M3-v2 的同箱同朝向严格 F-S 翻盘。次指标允许同箱 0°/90° 旋转。"
    "两指标均要求可见地板 fit 集合真包含、两臂首选各领先次席 >0.01，且双臂选后 v2 STABLE。\n\n"
    "每重复以同批 M0 为基线，在全池最高 fit 标签中取最大正 Δp / 正 Δp 总和。"
    "同一状态只有三对集中度均可计算且 V2 三对均值严格高于 V1，才判为集中度改善。"
    "空正增量记不可计算。历史 19%–29% 只作描述性参照。\n\n"
    "GO：至少一个状态明确严格或广义翻盘 ≥2/3，且该状态集中度改善。"
    "NO-GO：完整批次中两状态的明确严格和明确广义翻盘均为 0/3，停止提示词微调。"
    "其余完整结果为未达 GO；批次不完整则保留分母并判证据不足。"
)


def authorize_development(cid, formal, development, history):
    require(cid == DEV and cid in development, "UNAUTHORIZED_E3K_DEVELOPMENT_SOURCE")
    require(cid not in set(formal) | set(history), "E3K_FORMAL_OR_HISTORICAL_OVERLAP")
    holdout.assert_isolation(formal, development, history)


def development_prefix(repo):
    components, formal, development, history = pool.split_metadata(repo)
    authorize_development(DEV, formal, development, history)
    require(holdout.file_sha(repo / pool.POOL2) == pool.SEALED_INPUTS[pool.POOL2], "FROZEN_POOL2_CHANGED")
    manifest = read(repo / pool.POOL2)
    require(manifest["pool"] == holdout.DEVELOPMENT and
            [row["component_id"] for row in manifest["orders"]] == development and
            set(manifest["recorded_exposure_and_test_component_ids"]) == history, "E3H_DEVELOPMENT_POOL_CHANGED")
    entry = next(row for row in manifest["orders"] if row["component_id"] == DEV)
    order = pool.load_target_order(repo / holdout.RAW, entry)
    config = read(repo / "semantic_pallet_dataset_v1/configs/mvd_v0.1.json")
    weights = read(repo / "semantic_pallet_dataset_v1/statistics/dataset_summary.json")["weight_class_thresholds_kg"]
    task = holdout.development_task(entry, order, dataset_packaging.packaging_spec(), config, weights,
                                    holdout.load_normalizer(repo))
    previous = read(repo / pool.LIVE / "config.json")["plan"]["starts"][task["task_id"]]
    require(previous["decision_id"] == "E3H_DEV_00100555_D0002", "E3I_START_CHANGED")
    aliases = set(components[DEV].identities)
    tags = aliases | {DEV, f"BEDBPP_COMPONENT_{DEV}"} | {f"SG_{alias}" for alias in aliases}
    return pool.replay_prefix(task, digest(manifest), 2), previous, tags, digest(manifest)


def exposed_prefix(repo, config):
    task_id = design.STATES[STARTS[EXPOSED][0]][2]
    data = e3.load_e3_dataset_bundle(repo, config | {"task_ids": [task_id]})
    meta = data["task_metadata"][task_id]
    require(data["data_identity"] == step.DATA_IDENTITY and meta["source_order_key"] == EXPOSED,
            "E3F_SOURCE_CHANGED")
    event = step.replay_prefix(data["selected_tasks"][0], data["data_identity"])
    return event, step.STARTS[task_id], set(meta["source_tags"]), data["data_identity"]


def slots():
    rows = []
    for rep in range(1, REPEATS + 1):
        for offset, cid in enumerate(STARTS):
            pivot = (rep - 1 + offset) % len(ARMS)
            for arm in ARMS[pivot:] + ARMS[:pivot]:
                rows.append({"slot_id": f"E3K_{cid}__R{rep:02d}__{arm}",
                             "task_id": cid, "repeat": rep, "arm": arm})
    require(len({row["slot_id"] for row in rows}) == MAX_SENDS, "E3K_MATRIX_CHANGED")
    return rows


def freeze_target(repo, cid, prefix, config, library, gate, aligned_gate, e3j):
    event, receipt, tags, identity = prefix
    state_name, focus = STARTS[cid]
    context = DecisionContext.from_dict(event["context"])
    ctx, state = context.data, event["before"]
    mapping = ctx["display_mapping"]
    hashes = {"state_digest": digest(state), "pool_digest": event["bundle"]["selectable_digest"],
              "display_mapping_digest": digest(mapping)}
    require(all(receipt[key] == sha for key, sha in hashes.items()), "FROZEN_PREFIX_POOL_OR_DISPLAY_CHANGED", cid)
    expected_card = receipt["expected_card"]
    old_packs, enriched = pool.requests_for(ctx, config, gate, library, tags, expected_card)
    m0, v1 = (old_packs[arm] for arm in step.ARMS)
    v2_body, v2_audit = memory.build_aligned_fs_request(
        m0["request_body"], library, aligned_gate, excluded_sources=tags,
        max_request_bytes=config["max_request_bytes"],
    )
    v2 = v1 | {"request_body": v2_body, "leakage_audit": v2_audit["leakage"],
               "retrieval_audit": v2_audit["retrieval"]}
    require(v1["retrieval_audit"] == v2["retrieval_audit"] | {
        key: v1["retrieval_audit"][key] for key in ("injected_utf8_bytes", "injected_chars")
    }, "ABLATION_RETRIEVAL_CHANGED", cid)
    historical, _, stem, _ = design.STATES[state_name]
    for old_arm, pack in zip(step.ARMS, (m0, v1)):
        slot = design.raw_slot(historical, stem, 1, old_arm)
        old = read(repo / historical / "raw" / f"{slot}.request.json")
        require(digest(old["request_body"]) == old["request_body_sha256"] == digest(pack["request_body"]),
                "HISTORICAL_REQUEST_BODY_CHANGED", cid)
    labels = list(ctx["criteria"])
    require(all(canonical(list(design.question_criteria(pack["request_body"]))) == canonical(labels)
                and pack["leakage_audit"]["passed"] for pack in (m0, v1, v2)), "ARM_ORDER_OR_LEAKAGE", cid)
    expected = e3j["dry_run"][state_name]
    require(digest(v2_body) == expected["request_digest"] and 0 < v2["retrieval_audit"]["injected_utf8_bytes"] <= 1600,
            "E3J_ALIGNED_REQUEST_CHANGED", cid)
    fit = {row["candidate_id"]: set(row["fit_ids"])
           for row in diag.floor_geometry(ctx["model_state"], ctx["criteria"])["actions"] if row["status"] == "VALUE"}
    strict, broad = design.comparisons(ctx["criteria"], fit)
    require(any(low == focus for low, _ in strict), "FOCUS_NO_LONGER_STRICTLY_DOMINATED", cid)
    by_id = {row["candidate_id"]: row for row in event["bundle"]["selectable_candidates"]}
    candidates = {label: by_id[row["candidate_id"]] for label, row in mapping.items()}
    require(all(digest(candidates[label]) == row["candidate_digest"] for label, row in mapping.items()),
            "CANDIDATE_BINDING_CHANGED", cid)
    requests = dict(zip(ARMS, (m0, v1, v2)))
    freeze = {"state": state_name, "decision_id": event["decision_id"], "input_identity": identity, **hashes,
              "display_order": labels, "display_mapping": mapping, "candidate_count": len(candidates),
              "focus": focus, "expected_card": expected_card, "fixture": receipt.get("strict_pair_fixture",
                                                                                     receipt.get("fixture_labels")),
              "arm_audits": {arm: pack["leakage_audit"] for arm, pack in requests.items()},
              "arm_memories": {arm: pack["request_body"]["state"]["memories"] for arm, pack in requests.items()},
              "arm_retrieval": {arm: pack["retrieval_audit"] for arm, pack in requests.items()}}
    return {"context": context, "state": state, "fit": fit, "strict": strict, "broad": broad,
            "enriched": enriched, "candidates": candidates, "requests": requests}, freeze


def dry_run(repo):
    with step.offline() as guard:
        config = e3.make_e3_config(
            dry_run=False, allow_network=True, max_sends=MAX_SENDS, max_retries=0, task_ids=list(STARTS),
            methods=step.ARMS, repeats=REPEATS, library_scope="fs_only", exclude_same_source=True,
            retrieval_preset="G2_gated_compact_full_cross_source", hard_budget_ceiling=MAX_SENDS,
            experiment_kind="three_arm_single_step_same_batch_ablation", stop_condition="Stop on technical failure.",
        )
        library = memory.build_default_tier_e_library(repo)
        e3j = read(repo / design.OUTPUT / "metrics.json")
        gate = diag.retrieval_config(.86) | {"max_upper_geometry_advantage": 0.0}
        aligned_gate = gate | {"injection_template": memory.ALIGNED_TEMPLATE}
        require(library["library_digest"] == e3j["library_digest"] == step.LIBRARY_DIGEST
                and aligned_gate == e3j["m3_v2_config"], "TRAINED_LIBRARY_OR_GATE_CHANGED")
        targets, starts, checks = {}, {}, {}
        prefixes = {DEV: development_prefix(repo), EXPOSED: exposed_prefix(repo, config)}
        for cid, prefix in prefixes.items():
            target, start = freeze_target(repo, cid, prefix, config, library, gate, aligned_gate, e3j)
            targets[cid], starts[cid] = target, start
            checks[cid] = {label: step.stable_record(target["state"], target["candidates"][label])
                           for label in start["fixture"]}
            require(all(row["status"] == "STABLE" for row in checks[cid].values()),
                    "PREFLIGHT_FIXTURE_NOT_STABLE", cid)
        frozen = {"experiment": config, "arms": list(ARMS), "base_git_commit": BASE,
                  "runner_sha256": digest(Path(__file__).read_text()), "slots": slots(), "starts": starts,
                  "gate_v1": gate, "gate_v2": aligned_gate, "library_digest": library["library_digest"],
                  "isolation": {"decoded_bedbpp_orders": [DEV], "formal_manifest_reads": 0,
                                "formal_order_reads": 0, "formal_candidate_enumerations": 0, "formal_replays": 0},
                  "decision_rule": CRITERIA,
                  "api_docs": {"reference": step.REFERENCE_DOC, "model": step.MODEL_DOC, "accessed": "2026-12-11"}}
        plan = {"config": config, "library": library, "retrieval": gate, "targets": targets, "frozen": frozen}
        proof = {"plan_digest": digest(frozen), "api_calls": 0, "checked_slots": MAX_SENDS,
                 "fixture_checks": checks, "offline_guard": dict(guard)}
    return plan, proof

def compare(base, variant, target, focus):
    pair = step.pair_result(base, variant, target["strict"])
    if pair["classification"] == "INCOMPLETE":
        return pair
    old, new = base["choice"], variant["choice"]
    before, after = ({key: Decimal(str(val)) for key, val in row["probabilities"].items()}
                     for row in (base, variant))
    best_fit = max(map(len, target["fit"].values()))
    best_labels = sorted(label for label, fit in target["fit"].items() if len(fit) == best_fit)
    broad_gain = (old, new) in target["broad"]
    distinct_yaw = target["enriched"][old]["pose"]["yaw_deg"] != target["enriched"][new]["pose"]["yaw_deg"]
    return pair | {
        "focus_probability_drop": float(before[focus] - after[focus]),
        "max_fit_concentration": design.probability_shifts(before, after, best_labels),
        "broad_geometric_gain": broad_gain,
        "cross_yaw_geometric_gain": broad_gain and distinct_yaw,
        "clear_stable_broad_flip": broad_gain and pair["both_v2_stable"]
                                  and pair["classification"] != "ROUNDING_SENSITIVE",
    }


def decision(by_state, complete):
    if not complete:
        return "INCOMPLETE_EVIDENCE"
    if any(max(row["clear_strict_v2"], row["clear_broad_v2"]) >= 2 and row["concentration_improved"]
           for row in by_state.values()):
        return "GO"
    if all(row["clear_strict_v2"] == row["clear_broad_v2"] == 0 for row in by_state.values()):
        return "NO_GO_STOP_PROMPT_TUNING"
    return "INCONCLUSIVE_NO_ADVANCE"


def summarize(plan, rows):
    indexed = {(row["task_id"], row["repeat"], row["arm"]): row for row in rows}
    by_state = {}
    for cid, target in plan["targets"].items():
        focus = STARTS[cid][1]
        repeats = []
        for rep in range(1, REPEATS + 1):
            baseline = indexed[cid, rep, M0]
            repeats.append({"repeat": rep, **{
                arm: compare(baseline, indexed[cid, rep, arm], target, focus) for arm in (V1, V2)
            }})
        completed = {arm: [row[arm] for row in repeats if row[arm]["classification"] != "INCOMPLETE"]
                     for arm in (V1, V2)}
        shares = {arm: [row["max_fit_concentration"]["largest_gain_share"] for row in paired]
                  for arm, paired in completed.items()}
        mean_shares = {arm: sum(values) / REPEATS if len(values) == REPEATS and None not in values else None
                       for arm, values in shares.items()}
        improved = None not in mean_shares.values() and mean_shares[V2] > mean_shares[V1]
        by_state[cid] = {
            "focus_label": focus, "repeats": repeats, "concentration_means": mean_shares,
            "concentration_improved": improved,
            "clear_strict_v1": sum(row["clear_stable_strict_flip"] for row in completed[V1]),
            "clear_broad_v1": sum(row["clear_stable_broad_flip"] for row in completed[V1]),
            "clear_strict_v2": sum(row["clear_stable_strict_flip"] for row in completed[V2]),
            "clear_broad_v2": sum(row["clear_stable_broad_flip"] for row in completed[V2]),
            "completed_pairs_by_arm": {arm: len(paired) for arm, paired in completed.items()},
        }
    selected = [row for row in rows if row["status"] == "selected"]
    stability = Counter(row["v2"]["status"] for row in selected)
    complete = len(selected) == MAX_SENDS and not (stability["ERROR"] or stability["PHYSICAL_REJECTED"])
    consumption = {}
    for arm in ARMS:
        arm_rows = [row for row in selected if row["arm"] == arm]
        consumption[arm] = {
            key: sum((row.get("usage") or {}).get(key, 0) for row in arm_rows)
            for key in ("input_tokens", "output_tokens")
        } | {"latency_s": round(sum(row["latency_s"] or 0 for row in arm_rows), 6)}
    return {
        "planned_slots": MAX_SENDS, "reserved_slots": sum(row["status"] != "NOT_RUN" for row in rows),
        "actual_network_attempts_flagged": sum(row.get("network_attempted") is True for row in rows),
        "unknown_network_outcomes": sum(row["status"] != "NOT_RUN" and row.get("network_attempted") is None
                                        for row in rows),
        "max_retries": 0, "statuses": dict(Counter(row["status"] for row in rows)),
        "v2_statuses": dict(stability), "consumption_by_arm": consumption, "by_state": by_state,
        "isolation": plan["frozen"]["isolation"], "decision": decision(by_state, complete),
    }


def render_card():
    return (
        "# E3k 三臂同批单步消融\n\n"
        "两状态 00100555/D0002（池 2 开发组件）和 00100090/D0003（已暴露对照），"
        "各三重复。M0、M3-v1、M3-v2 使用相同状态、物理候选池与展示顺序，轮换发送顺序。"
        "两经验臂只用历史冻结训练卡，fs_only、严格跨源、Gate-1 0.00、Gate-2 0.86。"
        "M3-v2 联合加入公开关系特征和对齐模板，整单收益及两项改动各自贡献待另测。\n\n"
        "jev-1.14.0，18 槽，18 次发送硬上限，重试 0，技术故障即停。"
        "只做选后 v2 监测，禁止回流或改选。池 1 永久冻结。\n\n"
        + CRITERIA + "\n"
    )


def render_summary(plan, rows, metrics):
    def display(value, fmt):
        return format(value, fmt) if value is not None else "—"

    def arm_choice(row):
        if row["status"] != "selected":
            return row["status"]
        return f"{row['choice']} / {row['top_margin']:.2f} / {row['v2']['status']}"

    lines = [
        "# E3k · M3-v2 三臂同批单步消融", "",
        f"结论 **{metrics['decision']}**。计划 18 槽，已保留 {metrics['reserved_slots']} 槽，"
        f"网络尝试 {metrics['actual_network_attempts_flagged']}，结果不明 {metrics['unknown_network_outcomes']}，"
        f"重试 0。选后 v2 {metrics['v2_statuses']}。池 1 清单和订单零读取、零枚举、零回放。",
        "", CRITERIA, "",
        "| 状态 | V1 明确严格 / 广义 | V2 明确严格 / 广义 | 最高 fit 集中度均值 V1→V2 |",
        "|---|---:|---:|---|",
    ]
    for cid, data in metrics["by_state"].items():
        v1, v2 = (data["completed_pairs_by_arm"][arm] for arm in (V1, V2))
        pre, post = (display(data["concentration_means"][arm], ".1%") for arm in (V1, V2))
        lines.append(f"| {STARTS[cid][0]} | {data['clear_strict_v1']}/{v1} · {data['clear_broad_v1']}/{v1} | "
                     f"{data['clear_strict_v2']}/{v2} · {data['clear_broad_v2']}/{v2} | {pre}→{post} |")
    lines += ["", "每臂记录首选、领先次席边际、v2。劣位压降为同批 M0 概率减该臂概率，正值表示压低。",
              "", "| 组件 / 重复 | M0 | M3-v1 | M3-v2 | 劣位压降 V1→V2 | 最高 fit 集中度 V1→V2 |",
              "|---|---|---|---|---|---|"]
    index = {(row["task_id"], row["repeat"], row["arm"]): row for row in rows}
    for cid, state in metrics["by_state"].items():
        for triplet in state["repeats"]:
            rep = triplet["repeat"]
            actions = " | ".join(arm_choice(index[cid, rep, arm]) for arm in ARMS)
            drops = "→".join(display(triplet[arm].get("focus_probability_drop"), "+.2f") for arm in (V1, V2))
            gains = "→".join(display(triplet[arm].get("max_fit_concentration", {}).get("largest_gain_share"), ".1%")
                             for arm in (V1, V2))
            lines.append(f"| {cid} / {rep} | {actions} | {drops} | {gains} |")
    lines += ["", "| 臂 | 输入 token | 输出 token | 响应耗时合计 s |", "|---|---:|---:|---:|"]
    for arm, totals in metrics["consumption_by_arm"].items():
        lines.append(f"| {arm} | {totals['input_tokens']} | {totals['output_tokens']} | {totals['latency_s']:.3f} |")
    followup = {
        "GO": "满足预注册推进门槛。若通过状态属于池 2，可另行申请该状态的后缀配对；"
              "若仅已暴露对照通过，先在开发池验证。",
        "NO_GO_STOP_PROMPT_TUNING": "按预注册规则，单步文本与特征对齐在本批触及覆写先验的操作性上限。"
                                   "停止微调提示词。止损选项为保留 M0 或离线研究非提示词的候选决策方案。",
        "INCONCLUSIVE_NO_ADVANCE": "观察到部分信号，但完整批次未达 GO。暂缓后缀与正式留出评估。",
        "INCOMPLETE_EVIDENCE": "批次证据不完整，保留所有未完成分母。未授权重跑。",
    }[metrics["decision"]]
    lines += ["", followup,
              "池 2 为 BED-BPP 内开发样本，00100090 是已暴露对照。两状态证据限本批单步。"
              "承载为合成冻结参数，基础模型曝光与整单可行性未知。池 1 继续冻结。",
              "", "逐标签概率与动作见 [results.json](results.json)，判据统计见 [metrics.json](metrics.json)。",
              "", f"[TypeSafe System One]({step.REFERENCE_DOC}) · [模型版本]({step.MODEL_DOC})"]
    return "\n".join(lines) + "\n"


def read_preflight(repo, output):
    plan, proof = dry_run(repo)
    require(read(output / "config.json") == {"plan": plan["frozen"], "preflight": proof}
            and (output / "exp_card.md").read_text() == render_card(), "PREFLIGHT_BINDING_CHANGED")
    require(proof["offline_guard"] == {"credential_reads": 0, "network_attempts": 0}, "PREFLIGHT_NOT_OFFLINE")
    return plan, proof


def write_preflight(output, plan, proof):
    output.mkdir(parents=True)
    probe._atomic_write_json(output / "config.json", {"plan": plan["frozen"], "preflight": proof})
    probe._atomic_write_text(output / "exp_card.md", render_card())


def select(slot, plan, target, raw, budget, transport):
    # The shared transport validates the underlying method; persist the explicit
    # ablation arm IDs in the slot receipts for independent three-arm binding.
    selector = pool.FrozenSelector(
        target["requests"][slot["arm"]], job_id=slot["slot_id"], task_meta={"task_id": slot["task_id"]},
        method_id=M0 if slot["arm"] == M0 else e3.GATED_F1_METHOD, config=plan["config"],
        library=plan["library"], retrieval_cfg=plan["retrieval"], raw_dir=raw, budget=budget, transport=transport,
    )
    selector.method_id = slot["arm"]
    selector.select(target["context"], decision_id=slot["slot_id"])


def execute(output, plan, proof, transport_factory):
    write_preflight(output, plan, proof)
    raw = output / "raw"
    raw.mkdir()
    transport = transport_factory()
    budget = e3._SharedBudgetState(max_sends=MAX_SENDS, existing_slot_ids=set())
    rows = []
    for slot in plan["frozen"]["slots"]:
        if budget.batch_stopped_early:
            rows.append(slot | {"status": "NOT_RUN"})
            continue
        target = plan["targets"][slot["task_id"]]
        select(slot, plan, target, raw, budget, transport)
        with step.offline():
            row = pool.inspect_slot(slot, plan, raw)
        rows.append(row)
        if row["status"] != "selected" or row["v2"]["status"] in {"ERROR", "PHYSICAL_REJECTED"}:
            budget.batch_stopped_early = True
    with step.offline():
        metrics = summarize(plan, rows)
        probe._atomic_write_json(output / "results.json", {"slots": rows})
        probe._atomic_write_json(output / "metrics.json", metrics)
        probe._atomic_write_text(output / "summary.md", render_summary(plan, rows, metrics))
    return metrics


def analyze(repo, output):
    with step.offline() as guard:
        plan, _ = read_preflight(repo, output)
        rows = pool.collect_slots(output, plan)
        selected = [row for row in rows if row["status"] == "selected"]
        require(all(row["served_model"] == probe.DEFAULT_MODEL and row["http_status"] == 200 for row in selected),
                "RESPONSE_MODEL_OR_STATUS_CHANGED")
        metrics = summarize(plan, rows)
        require(read(output / "results.json") == {"slots": rows} and read(output / "metrics.json") == metrics
                and (output / "summary.md").read_text() == render_summary(plan, rows, metrics),
                "ARCHIVE_RECOMPUTE_MISMATCH")
    return {"metrics": metrics, "checked_slots": len(rows), "api_calls": 0, "offline_guard": dict(guard),
            "byte_identical_inputs_checked": True}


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
        plan, proof = dry_run(repo)
        write_preflight(output, plan, proof)
        print(canonical(proof))
    elif args.mode == "live":
        if args.authorize_live_sends != MAX_SENDS or not args.preflight or output != repo / LIVE or output.exists():
            parser.error("Live requires explicit authorization for 18 sends, verified preflight and a new registered output.")
        require(subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip() == BASE,
                "LIVE_BASE_CHANGED")
        plan, proof = read_preflight(repo, (repo / args.preflight).resolve())
        require((repo / "typesafe_api_key.md").is_file(), "MISSING_CREDENTIAL_FILE")
        metrics = execute(output, plan, proof, lambda: e3.build_live_e3_transport(
            plan["config"], api_key_file=repo / "typesafe_api_key.md",
        ))
        print(canonical({key: metrics[key] for key in ("decision", "reserved_slots", "statuses", "v2_statuses")}))
        return 0 if (metrics["decision"] != "INCOMPLETE_EVIDENCE"
                     and metrics["actual_network_attempts_flagged"] == MAX_SENDS) else 1
    else:
        result = analyze(repo, output)
        print(canonical({key: value for key, value in result.items() if key != "metrics"}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

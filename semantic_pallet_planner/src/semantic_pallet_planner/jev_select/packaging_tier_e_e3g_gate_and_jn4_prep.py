"""E3g read-only E3f attribution, candidate-only gate replay, and JN4 source inventory."""
from __future__ import annotations

import argparse
from collections import Counter
from decimal import Decimal
import hashlib
from pathlib import Path

from . import packaging_tier_e_e3_episode as e3
from . import packaging_tier_e_e3f_cross_source_diag as diag
from . import packaging_tier_e_e3f_step as step
from . import packaging_tier_e_memory as memory
from . import packaging_tier_e_probe as probe

OUTPUT = diag.OUTPUTS / "EXP_TIER_E_20261210_E3G_GATE_AND_JN4_PREP"
C1_ARCHIVE = diag.OUTPUTS / "JEV_JM1_B2_FREEZE_CLOSURE_20261112_01/materials/future_runs"
JN4_COVERAGE = diag.OUTPUTS / "JEV_JN5_ANALYSIS_20261107_03/memory_coverage.json"
BASE = "e99c8295bbbb340de31314cb4564a286f28a8b5f"
THRESHOLDS = (0.0, 0.01, 0.02, 0.03, 0.04, 0.05)
RECOMMENDED_LIMIT = 0.0
C1_POSITIVES = ("baseline_4/D0002", "baseline_3/D0005")
FLOOR_CASE, UPPER_CASE = step.STARTS
read = diag.read_json


def difference(new, old):
    return float(Decimal(str(new)) - Decimal(str(old)))


def candidate_facts(row):
    return {
        "box": row["pick_object"], "pose": row["pose"], "dimensions_mm": row["oriented_size_mm"],
        "features": row["features"], "load_changes": row["load_changes"],
    }


def ranking(probabilities):
    return sorted(probabilities, key=lambda label: (-probabilities[label], label))


def analyze_e3f(repo):
    """Revalidate historical raw and tabulate observed differences without triggering a model."""
    root = repo / step.LIVE
    replay = step.analyze(repo, root)
    rows = read(root / "results.json")["slots"]
    plan = read(root / "config.json")["plan"]
    result = {"archived_slots": len(rows), "source_archive": step.LIVE.as_posix(), "by_task": {}}
    for task_id in step.STARTS:
        named = ("C18", "C07", "C22", "C08") if task_id == FLOOR_CASE else ("C16", "C07")
        scoped = {(row["repeat"], row["arm"]): row for row in rows if row["task_id"] == task_id}
        by_repeat = []
        for repeat in range(1, step.REPEATS + 1):
            left, right = (scoped[repeat, arm] for arm in step.ARMS)
            a, b = left["probabilities"], right["probabilities"]
            item = {
                "repeat": repeat, "m0_choice": left["choice"], "m3_choice": right["choice"],
                "m3_margin_to_runner_up": right["top_margin"],
                "m3_margins_to_named": {label: difference(b[right["choice"]], b[label]) for label in named},
                "top_five": {arm: [[label, probs[label]] for label in ranking(probs)[:5]]
                             for arm, probs in zip(step.ARMS, (a, b))},
                "candidate_probabilities": {label: {"m0": a[label], "m3": b[label], "delta": difference(b[label], a[label])}
                                            for label in named},
            }
            by_repeat.append(item)
        raw = root / "raw" / f"{scoped[1, step.ARMS[1]]['slot_id']}.request.json"
        body = read(raw)["request_body"]
        criteria = body["questions"]["next_action"]["criteria"]
        state = body["state"]
        geom = diag.floor_geometry(state | {"memories": []}, criteria)
        fit = {row["candidate_id"]: row["fit_ids"] for row in geom["actions"]}
        facts = {label: candidate_facts(criteria[label]) | {"exact_fit_ids": fit[label]} for label in named}
        result["by_task"][task_id] = {
            "source": plan["starts"][task_id]["source"], "geometry": memory.floor_geometry_competitiveness(criteria),
            "candidates": facts, "available_box_facts": {box["object_id"]: box for box in state["available_objects"]
                                                        if box["object_id"] in {row["box"] for row in facts.values()}},
            "repeats": by_repeat, "archived_outcome": {
                key: replay["metrics"]["by_task"][task_id][key]
                for key in ("m0_categories", "label_flips", "rounding_sensitive_flips", "clear_stable_strict_flips")
            },
        }
    return result


def c1_cases(repo):
    saved = memory._load_c1_saved_corpus(repo)
    contexts = {}
    for index in range(1, 7):
        episode = read(repo / C1_ARCHIVE / f"baseline_{index}" / "episode.json")
        contexts.update((event["decision_id"], event["context"]["criteria"]) for event in episode["events"]
                        if event.get("context") and event.get("decision_id"))
    return [{"id": row["record_id"], "corpus": "C1", "query": row["query"],
             "criteria": contexts[row["decision_id"]], "tags": row["source_tags"],
             # This established positive is the deliberately same-source E2b control.
             "exclude_same_source": row["record_id"] != "baseline_3/D0005"}
            for row in saved]


def jn4_cases(repo):
    rows = []
    for job in read(repo / JN4_COVERAGE):
        if job["method_id"] not in ("jev_with_trajectory", "jev_with_contrast_experience"):
            continue
        root = memory.resolve_repo_path(repo, job["run"])
        cp = read(root / "jobs" / job["job_id"] / "checkpoint.json")
        events = [*cp["events"], cp.get("pending_event")]
        for evt in events:
            if not evt or evt["event"] in ("WAIT_RECEIVE", "EOS"):
                continue
            ctx = evt["context"]
            public_state = ctx["model_state"] | {"memories": []}
            criteria = ctx["criteria"]
            query = memory.query_from_online_public(public_state, criteria, route=evt["route"])
            rows.append({"id": f"{job['job_id']}:{evt['decision_id']}", "corpus": "JN4",
                         "query": query, "criteria": criteria, "tags": [job["task_id"]],
                         "exclude_same_source": True})
    return rows


def gate_cases(repo):
    plan = step.build_plan(repo)
    rows = c1_cases(repo) + jn4_cases(repo)
    for task_id, target in plan["targets"].items():
        ctx = target["context"].data
        query = memory.query_from_online_public(ctx["model_state"], ctx["criteria"], route=ctx["route"])
        rows.append({"id": task_id, "corpus": "E3f", "query": query, "criteria": ctx["criteria"],
                     "tags": target["meta"]["source_tags"], "exclude_same_source": True})
    expected = {"C1": 44, "JN4": 216, "E3f": 2}
    if Counter(row["corpus"] for row in rows) != expected:
        raise ValueError("Unexpected gate replay corpus denominator")
    return rows, plan["library"]


def audit_gate(row, library, limit, *, strict_sources=False):
    config = diag.retrieval_config(0.86) | {
        "exclude_same_source": strict_sources or row["exclude_same_source"],
        "max_upper_geometry_advantage": limit,
    }
    query = row["query"]
    _, receipt = memory.retrieve_experience(query, library, config, excluded_sources=row["tags"],
                                            public_criteria=row["criteria"])
    selected = [card for card in receipt["candidates"] if card["card_id"] in receipt["selected_card_ids"]]
    return {
        "hit": receipt["injection_nonempty"], "reason": receipt["gate_outcome"],
        "cards": receipt["selected_card_ids"], "candidates": receipt["candidates"],
        "false_no_tradeoff": any(not card["tradeoff_ok"] for card in selected)
                            or (bool(selected) and query["structural_indicators"]["fs_strict_pair_count"] == 0),
        "false_stage": any(not card["stage_ok"] for card in selected),
        "false_same_source": config["exclude_same_source"] and any(card["source_excluded"] for card in selected),
    }


def evaluate_gate(rows, library):
    controls = (*C1_POSITIVES, FLOOR_CASE, UPPER_CASE)
    by_id = {row["id"]: row for row in rows}
    geometries = {row["id"]: memory.floor_geometry_competitiveness(row["criteria"]) for row in rows}
    baseline = {row["id"]: audit_gate(row, library, None) for row in rows}
    sweeps = []
    for limit in (None, *THRESHOLDS):
        audits = baseline if limit is None else {row["id"]: audit_gate(row, library, limit) for row in rows}
        groups = {}
        for corpus in ("JN4", "C1", "E3f"):
            scope = [row for row in rows if row["corpus"] == corpus]
            negative = [row for row in scope if row["query"]["structural_indicators"]["fs_strict_pair_count"] == 0]
            groups[corpus] = {
                "steps": len(scope), "no_fs_tradeoff_steps": len(negative),
                "hits": sum(audits[row["id"]]["hit"] for row in scope),
                "no_fs_tradeoff_hits": sum(audits[row["id"]]["false_no_tradeoff"] for row in scope),
                "cross_stage_hits": sum(audits[row["id"]]["false_stage"] for row in scope),
                "same_source_errors": sum(audits[row["id"]]["false_same_source"] for row in scope),
                "removed_baseline_hits": [row["id"] for row in scope
                                          if baseline[row["id"]]["hit"] and not audits[row["id"]]["hit"]],
                "new_hits": [row["id"] for row in scope if audits[row["id"]]["hit"] and not baseline[row["id"]]["hit"]],
            }
        sweeps.append({"limit": limit, "groups": groups, "controls": {name: audits[name] for name in controls}})
    return {
        "rule": "upper_max - floor_max <= max_upper_geometry_advantage; floor-only passes; no floor fails",
        "recommended_offline_limit": RECOMMENDED_LIMIT, "default": None,
        "controls": {
            name: {"geometry": geometries[name], "exclude_same_source": by_id[name]["exclude_same_source"],
                   "strict_cross_source_baseline": audit_gate(by_id[name], library, None, strict_sources=True),
                   "strict_cross_source_with_gate": audit_gate(by_id[name], library, RECOMMENDED_LIMIT, strict_sources=True)}
            for name in controls
        },
        "sweeps": sweeps,
        "case_geometry": [{"id": row["id"], "corpus": row["corpus"], "geometry": geometries[row["id"]]}
                          for row in rows],
    }


def file_sha(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def source_inventory(repo):
    outputs = repo / diag.OUTPUTS
    historical = []
    keys = ("audited_raw_orders", "audited_components", "exposure_counts", "verified_unseen_sources",
            "verified_real_sources", "new_admitted_component_count", "source_handoff_status", "JN4_B_admitted")
    for index in range(1, 5):
        receipt = outputs / f"JEV_JN4_20261105_{index:02d}" / "evaluation_plan_receipt.json"
        doc = read(receipt)
        historical.append({"path": receipt.relative_to(repo).as_posix(), **{key: doc[key] for key in keys if key in doc}})
    doc_dirs = ("docs/02_阶段实施方案/Jev", "docs/03_阶段产出分析/Jev")
    reports = [path for directory in doc_dirs for path in sorted((repo / directory).glob("*JN4-A*.md"))]
    raw_root = repo / "raw"
    bed = raw_root / "bed_bpp/bed-bpp_v1.json"
    raw_files = [path.relative_to(repo).as_posix() for path in sorted(raw_root.rglob("*")) if path.is_file()]
    old_review = read(outputs / "JEV_JN4_20261105_04/candidate_source_review.json")
    prior_hash = next(row["sha256"] for row in old_review["candidates"] if row["path"] == bed.relative_to(repo).as_posix())
    data_packages = {}
    for pkg in sorted(outputs.glob("DATA_JEV*")):
        manifests = [pkg / name for name in ("source_manifest.json", "existing_source_manifest.json")
                     if (pkg / name).is_file()]
        data_packages[pkg.name] = []
        for path in manifests:
            manifest = read(path)
            data_packages[pkg.name].append({
                "independent_new_sources": manifest["independent_new_sources"],
                "exposed_training_only": manifest["exposed_training_only"],
                "source_keys": [row["source_key"] for row in manifest["sources"]],
            })
    frozen_rel = "DATA_JEV_PACKAGING_LOAD_20261102_FREEZE_01/freeze_receipt.json"
    frozen = read(outputs / frozen_rel)
    synth = read(outputs / "JEV_JN4_SYNTH_20261105_01/preparation_receipt.json")
    gp5_rel = "GEOM_CANDIDATES_GP5_FORMAL_ORDER_PREP_20261120_01/data_and_matrix_summary.json"
    gp5 = read(outputs / gp5_rel)
    bed_hash = file_sha(bed)
    admitted = max(row.get(key, 0) for row in historical
                   for key in ("verified_unseen_sources", "verified_real_sources", "new_admitted_component_count"))
    unexpected = sorted(set(raw_files) - {bed.relative_to(repo).as_posix()})
    requires_review = bool(unexpected or bed_hash != prior_hash or admitted or
                           any(entry["independent_new_sources"] for entries in data_packages.values() for entry in entries))
    return {
        "current_status": "INVENTORY_REVIEW_REQUIRED" if requires_review else "SOURCE_HANDOFF_INCOMPLETE",
        "verified_unseen_original_sources_found": None if requires_review else admitted,
        "bed_bpp_sha256": bed_hash, "historic_bed_bpp_sha256": prior_hash,
        "raw_files": raw_files, "additional_raw_files_requiring_review": unexpected,
        "legacy_dataset_raw_files": [path.relative_to(repo).as_posix()
                                     for path in sorted((repo / "semantic_pallet_dataset_v1/raw").glob("*")) if path.is_file()],
        "dataset_packages": data_packages, "packaging_config_freeze": {
            "path": frozen_rel, "stage": frozen["stage"], "config_sha256": frozen["config_sha256"],
        },
        "gp5_order_benchmark": {"path": gp5_rel, "data_identity": gp5["data_identity"],
                                "exposed_training_only": gp5["exposed_training_only"],
                                "independent_new_sources": gp5["independent_new_sources"]},
        "jn4_output_packages": sorted(path.name for path in outputs.glob("JEV_JN4*") if path.is_dir()),
        "historical_receipts": historical,
        "historical_reports": {path.relative_to(repo).as_posix(): file_sha(path) for path in reports},
        "synthetic_historical_control": {"task_count": synth["task_count"], "scope": synth["scope"],
                                         "JN4_B_admitted": synth["JN4_B_admitted"]},
        "formal_test_status": "NOT_READY",
    }


def fmt(value):
    return "无" if value is None else f"{value:.6f}"


def render_diagnosis(report):
    attribution = report["e3f_attribution"]["by_task"]
    floor, upper = (attribution[key] for key in (FLOOR_CASE, UPPER_CASE))
    lines = [
        "# E3g 归因与 Gate-1 地板竞争力",
        "",
        f"基线 `{report['base_git_commit'][:9]}`，归因覆盖 E3f 已保存的 12 槽。"
        "已暴露样本用于诊断，旧 JN4 合成轨迹用于回放控制。",
        "",
        "## E3f 现象复算",
        "",
        f"**00100090。** `C18` 是 B004 内部地板位，墙距 "
        f"{floor['candidates']['C18']['features']['min_wall_clearance_mm']:g} mm，"
        f"可放数 {floor['candidates']['C18']['features']['visible_buffer_floor_fit_count']}。"
        "`C07` 是同箱贴墙位，`C22/C08` 是另一箱贴墙位。三者在本池所剩的另外两个可见箱均可放，"
        "比较跨箱动作时剩余箱的身份不同。M3 三次均压低 C18，C07/C08 三次上升，C22 两次上升一次持平，"
        "概率增益在多个标签上出现。最近的改选机会见下表；C18 三次仍排第一。",
        "",
        "| 重复 | ΔP(C18) | ΔP(C07) | ΔP(C22) | ΔP(C08) | M3 C18 领先全池次席 | M3 C18 领先 C07 |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for row in floor["repeats"]:
        delta = row["candidate_probabilities"]
        lines.append(f"| {row['repeat']} | " + " | ".join(f"{delta[label]['delta']:+.02f}" for label in ("C18", "C07", "C22", "C08"))
                     + f" | {row['m3_margin_to_runner_up']:.02f} | {row['m3_margins_to_named']['C07']:.02f} |")
    lines += [
        "",
        f"**00100150。** 上层最高分 {upper['geometry']['upper_max']:.6f}，地板最高分 "
        f"{upper['geometry']['floor_max']:.6f}，上层领先 {upper['geometry']['upper_advantage']:.6f}。"
        "C16（B006）与 C07（B004）均在 z=115 mm、朝向 90°、支撑箱 B002，均无地板 fit 值。"
        "C16 得分 0.728244、支撑比 0.978974、结果垛高 370 mm；"
        "C07 得分 0.721379、支撑比 1、结果垛高 330 mm。两箱的尺寸、质量、顶载权限、"
        "精确候选位姿与负载变化见 [metrics.json](metrics.json)。",
        "",
        "| 重复 | C16 M0→M3 | C07 M0→M3 | M3 首选领先次席 |",
        "|---|---|---|---:|",
    ]
    for row in upper["repeats"]:
        a, b = (row["candidate_probabilities"][label] for label in ("C16", "C07"))
        lines.append(f"| {row['repeat']} | {a['m0']:.02f}→{a['m3']:.02f} | {b['m0']:.02f}→{b['m3']:.02f} | "
                     f"{row['m3_margin_to_runner_up']:.02f} |")
    lines.extend([
        "",
        "C07 自身概率三次均下降，C16 降得更大才改变排名。该偏移超出两位小数平手范围。"
        "概率变化与多候选分摊、上层状态对地板干预不匹配的解释相容。M3 同时改变公开特征与经验文本，"
        "这批对照无法单独识别两者的因果贡献，也无法证明跨箱改选会降低闭环收益。",
        "",
        "## Gate-1 候选几何回放",
        "",
        "候选池只读公开的 `z_base_mm` 和 `geometry_score`。F-S 在原阶段/取舍条件之后，"
        "仅当上层最高分减地板最高分不超过参数时继续进入相似度门控。无地板拒识，仅有地板则通过。"
        "参数默认关闭。本次建议保守评估值 `0.00`，上线仍需冻结。默认权重及 Gate-2 0.86 均保持。"
        "扫描中 0.00–0.03 均拦住 00100150，0.04 起重新注入。",
        "",
        "| 对照 | 最高地板分 | 最高上层分 | 上层优势 | 原注入 → 0.00 |",
        "|---|---:|---:|---:|---|",
    ])
    gate = report["gate"]
    baseline = gate["sweeps"][0]
    proposed = next(row for row in gate["sweeps"] if row["limit"] == RECOMMENDED_LIMIT)
    for name, row in gate["controls"].items():
        geom = row["geometry"]
        suffix = "（历史同源设置）" if not row["exclude_same_source"] else ""
        before, after = (row["controls"][name] for row in (baseline, proposed))
        lines.append(f"| `{name}`{suffix} | {fmt(geom['floor_max'])} | {fmt(geom['upper_max'])} | "
                     f"{fmt(geom['upper_advantage'])} | {'命中' if before['hit'] else '空'}→{'命中' if after['hit'] else '空'} |")
    lines.extend([
        "",
        "`baseline_3/D0005` 沿用 E2b 同源正例设置核对几何保留，严格排同源时其既有卡仍不注入。"
        "这是几何门槛保留对照，不改变历史 v2 不可评价记录。`00100090` 是保留命中对照，"
        "已归档的单步实跑仍为 0/3 严格翻盘。",
        "",
        "| 语料 | 总步数 | 无 F-S 取舍步 | 原注入数 → 0.00 注入数 | 0.00 无取舍 / 跨阶段 / 同源误注入 |",
        "|---|---:|---:|---:|---|",
    ])
    for name in ("JN4", "C1"):
        group = proposed["groups"][name]
        lines.append(f"| {name} | {group['steps']} | {group['no_fs_tradeoff_steps']} | "
                     f"{baseline['groups'][name]['hits']}→{group['hits']} | "
                     f"{group['no_fs_tradeoff_hits']} / {group['cross_stage_hits']} / {group['same_source_errors']} |")
    lines += [
        "",
        "无取舍与跨阶段按各自原规则判定。回放还记录了被新门槛移除的原有合法命中，"
        "因此控制集零误注入不等于原召回全保留。门槛实例和扫描属已暴露开发诊断，"
        "无真实改选或紧凑度收益验证。逐状态记录及 0.00–0.05 敏感性见 [metrics.json](metrics.json)。",
    ]
    return "\n".join(lines) + "\n"


def render_readiness(inv):
    historical = inv["historical_receipts"][0]
    counts = historical["exposure_counts"]
    if inv["verified_unseen_original_sources_found"] == 0:
        headline = "**当前仓库核实可准入的独立未见原始订单来源为 0。**"
    else:
        headline = "**当前工作树出现额外或已变更的来源材料，须做准入复核后才能给出当前分母。**"
    lines = [
        "# JN4 独立未见来源准备与拍板方案",
        "",
        headline + " 结论范围为本仓库的 raw、数据输出、历史 JN4 交付和实施/验收文档。",
        "",
        "| 本地材料 | 可核实结论 |",
        "|---|---|",
        f"| BED-BPP v1 | 历史机械审计 {historical['audited_raw_orders']:,} 条订单，"
        f"{historical['audited_components']:,} 个组件。训练/开发等已有暴露 {counts['TRAIN_DEV_OR_REAL_RUN']}，"
        f"历史测试 {counts['HISTORICAL_TEST']}，履历未知 {counts['UNKNOWN_EXPOSURE']:,}。"
        f"当前原始文件与旧收据 SHA-256 {'一致' if inv['bed_bpp_sha256'] == inv['historic_bed_bpp_sha256'] else '不一致'}。 |",
        "| 包装数据及早期数据版本 | J4 v2 与 PACKAGING_LOAD 两版来源清单均重复四个已暴露原单 "
        "`00100027/00100090/00100150/00100153`；GP5 正式整单仍绑同一包装数据身份及 00100027 暴露源。"
        "冻结目录是配置，dataset_v1 的 raw 说明指向仓库根 raw。 |",
        f"| JN4 历史合成组合 | 已知 {inv['synthetic_historical_control']['task_count']} 个合成任务已有本项目使用记录，"
        "可作负对照与工程回归。MixedPalletBoxes 历史材料是随机箱体资料，缺实际质量、完整订单边界和到货顺序。 |",
        "| JN4-A 四份历史收据 | 机械查重、受信签名结构与六方法 Fake 工程、真实履历补证、路线 B 交接缺口均有证据。"
        "原始新批次及可信履历仍缺，正式真实数据未物化、正式矩阵未冻结。 |",
        "",
        "## Owner 二选一",
        "",
        "**1. 引进独立的公开真实订单基准（首选，条件是有完整到货与真实质量）。** "
        "Owner 指定可核验的基准版本或允许查找并下载符合条件的公开批次，确认研究使用与可再发布边界，"
        "指定独立数据保管者。交接需含原件和版本、许可、稳定订单与 SKU 键、逐箱尺寸/实际质量、完整到货顺序、"
        "单位精度、获取日期和六域本项目使用覆盖记录。基准公开性只支持核验分发，基础模型预训练曝光记为未知。"
        "若缺逐箱真实质量、订单分组或顺序，不能补造后用于这条真实订单路线。",
        "",
        "**2. 预注册独立合成分布（可控制进度，论文限定为合成分布外验证）。** "
        "Owner 明确接受合成证据边界，批准独立生成的分布族、取值范围、箱间相关性、订单过程和保留长度档，"
        "指定保管者在查看方法结果前封存生成器版本、参数和分区 seed。train/dev/test 按分布族/原型族及来源组件分组，"
        "新 test 禁止取既有 BED-BPP 行、已见原型、旧 SYN_COMBO、扰动副本或残片拼接。"
        "按已暴露开发集确定生成规则，保留难例，记录尺寸、质量和承载为合成属性。"
        "完成原型/组件去重后冻结，仅支持预注册合成分布下的外推结论。",
        "",
        "## 两条路径共用的 0 调用准入与 Tier-P 最短路线",
        "",
        "1. **封存四类材料。** 原始语料与逐订单摘要、分组/顺序和字段字典、获取/使用日志与保管者验证材料、"
        "旧 train/dev/test、历次模型请求与 T/E 库的来源索引。未知履历先隔离。采用 JN4-A G01–G05 的受信人、"
        "覆盖、组件审核和签发核验。保证项目级未见，明确区分基础模型级曝光未知。",
        "2. **联合去重再划组。** 跨语料统一毫米/千克，保留原始精度与哈希，按订单及 SKU 命名空间、"
        "别名/版本/分叉、旋转归一尺寸多重集和既有 90% 近重复规则做传递组件。碰到旧暴露组件整体排除，"
        "同 SKU 只作关联线索，不单凭相同 SKU 判同源。封存原始分母、排除理由及组件成员。",
        "3. **先划入正式池，再执行预注册离线筛选。** 决定抽取规则后由保管者用同一公开候选器 "
        "`top_k=16`、固定到货和展示种子，沿固定本地参考策略查各步。只用当前已放箱和缓冲候选，"
        "检测同箱同朝向的地板 fit 身份严格包含、地板最高分至少与上层持平。"
        "实际轨迹动作按标准流程选后 v2 核验，候选对的辅助 v2 复核独立记录于离线审计。"
        "按 F-S 机会有/无分层报告，保留每个已抽订单和负例。用于首步探针的触发点按固定首个合格状态规则冻结。"
        "禁看模型概率、后续成绩、试多 seed、挑易单或回填缺档。",
        "4. **冻结 Tier-P。** 继承三个完整订单长度档 14–20 / 21–30 / 31–40 各两个独立组件，"
        "按冻结种子 20261105 哈希排序；达不到就记录缺档并停在 NOT_READY。"
        "独立核对来源、冻结任务与完整分母、模型与提示、T/E 库及无关 E、检索阈值和两阶段门控、"
        "同池公平、候选/监测协议与代码标识。原六方法矩阵 36 槽（24 远程），未来保守发送上限为 "
        "`4 × 六单实际箱数之和`。先做零网络加载、计划、恢复和回归，自测及独立复核就绪后另行申请整批授权。"
        "首来源六方法作为技术闸门，失败按约定停批并保留分母。现阶段正式槽位、正式发送均为 0。",
        "",
        "历史实施与四份 JN4-A 核验材料",
        "",
    ]
    lines.extend(f"- [{Path(path).stem}](../../../{path})" for path in inv["historical_reports"])
    return "\n".join(lines) + "\n"


def run(repo):
    with step.offline() as counters:
        rows, library = gate_cases(repo)
        gate = evaluate_gate(rows, library)
        return {
            "base_git_commit": BASE, "gate": gate, "e3f_attribution": analyze_e3f(repo),
            "source_inventory": source_inventory(repo), "api_calls": 0, "offline_guard": dict(counters),
        }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-root", type=Path, default=Path.cwd())
    parser.add_argument("--output", type=Path, default=OUTPUT)
    args = parser.parse_args(argv)
    repo = args.repo_root.resolve()
    output = (repo / args.output).resolve()
    if output.exists():
        parser.error("Output must be a new directory.")
    report = run(repo)
    output.mkdir(parents=True)
    probe._atomic_write_json(output / "metrics.json", report)
    probe._atomic_write_text(output / "diagnosis.md", render_diagnosis(report))
    probe._atomic_write_text(output / "jn4_readiness_plan.md", render_readiness(report["source_inventory"]))
    print(report["offline_guard"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

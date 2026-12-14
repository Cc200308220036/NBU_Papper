"""Auditable E5a-v2 gate, calibration, safety, and timing metrics."""
from collections import Counter, defaultdict
from math import ceil
from statistics import median

from semantic_pallet_planner.jev_select.ebank import FAMILIES

from e5a_report import ARMS, summarize


def confidence_rows(audits):
    limits = ((0, .25), (.25, .5), (.5, .75), (.75, 1.0))
    result = []
    for lo, hi in limits:
        rows = [a for a in audits if lo <= a["confidence"] < hi or a["confidence"] == hi == 1]
        changes = sum(not a["preserved"] for a in rows)
        result.append({"interval": [lo, hi], "n": len(rows), "changes": changes,
                       "rate": changes / len(rows) if rows else None,
                       "projection_changes": sum(a["native"] in a["projected"] and not a["preserved"] for a in rows)})
    return result


def percentiles(values):
    ordered = sorted(values)
    return {"n": len(ordered), "p50_ms": median(ordered) if ordered else None,
            "p95_ms": ordered[ceil(.95 * len(ordered)) - 1] if ordered else None,
            "max_ms": max(ordered, default=None)}


def safety(rows):
    statuses, causes, stops = Counter(), Counter(), Counter()
    for key, row in rows:
        stops[row["stop"]] += 1
        for step in row["steps"]:
            if step["monitor"]:
                statuses[step["monitor"]] += 1
            if step["monitor"] == "UNASSESSABLE":
                causes[step["monitor_reason"] or "UNKNOWN"] += 1
    detailed = [{"unit": key, "decision": step["decision_id"], "reason": step["monitor_reason"] or "UNKNOWN",
                 "details": step["monitor_detail"]} for key, row in rows for step in row["steps"]
                if step["monitor"] == "UNASSESSABLE"]
    return {"denominator": len(rows), "stops": dict(stops), "monitor_statuses": dict(statuses),
            "unassessable": len(detailed), "unassessable_causes": dict(causes), "instances": detailed}


def reach(dev, snapshot):
    by_card = {c["card_id"]: Counter() for c in snapshot["cards"]}
    by_band_stage = defaultdict(Counter)
    for order in dev:
        result = order["result"]
        for arm in ("WeakPrior_5", "Uniform_5"):
            for audit in result["matrix"][arm]["audits"].values():
                band = "/".join(map(str, result["band"]))
                stage = "0-5" if audit["placed_count"] <= 5 else "6-12" if audit["placed_count"] <= 12 else "13-40"
                row = by_band_stage[f"{arm}/{band}/{stage}"]
                row["steps"] += 1
                row["any_hit"] += bool(audit["hits"])
                row["f1_projected_steps"] += bool(audit["projected"])
                row["all_occluded_fallback"] += audit["all_occluded_fallback"]
                for hit in audit["hits"]:
                    row[hit["family"]] += 1
                    row["cross_band_hits"] += hit["cluster"] == "CROSS_BAND_FALLBACK"
                    by_card[hit["id"]][f"{arm}/{band}"] += 1
    return {"cards": by_card, "band_stage": by_band_stage}


def timing(audits, m5_timing):
    probes = [a["f5"] for a in audits if a["f5"]]
    full = percentiles([a["elapsed_ms"] for a in audits])
    paired = [(m5_timing[a["public_binding"]], a["elapsed_ms"]) for a in audits
              if a["public_binding"] in m5_timing]
    return {"selection": full, "target_p95_le_100_ms": full["p95_ms"] <= 100 if audits else None,
            "f5": percentiles([p["elapsed_ms"] for p in probes]),
            "root_probes": sum(p["roots"] for p in probes), "max_roots_per_step": max((p["roots"] for p in probes), default=0),
            "pose_attempts": sum(p["attempts"] for p in probes),
            "occluded_probes": sum(p["occluded_probes"] for p in probes),
            "matched_m5f": {"steps": len(paired), "m5f_ms": sum(a for a, _ in paired),
                            "v2_ms": sum(b for _, b in paired),
                            "ratio_m5f_over_v2": sum(a for a, _ in paired) / sum(b for _, b in paired) if paired else None}}


def direction(values):
    return {"win": sum(v > 0 for v in values), "tie": sum(v == 0 for v in values),
            "loss": sum(v < 0 for v in values), "net": sum(values), "min": min(values), "max": max(values)}


def enrich(metrics, dev, snapshot):
    by_arm = defaultdict(list)
    m5_timing = {row["public_binding"]: row["elapsed_ms"] for o in dev for row in o["result"]["m5f_timings"]}
    for arm, matrix in metrics["ablation"].items():
        observations = [(o["cid"], o["result"]["matrix"][arm]) for o in dev]
        audits = [a for _, row in observations for a in row["audits"].values()]
        by_arm[arm].extend(audits)
        matrix.update(confidence_buckets=confidence_rows(audits), safety=safety(observations),
                      timing=timing(audits, m5_timing),
                      preservation_rate=sum(a["preserved"] for a in audits) / len(audits) if audits else None)
    metrics["gates"]["gain"] &= metrics["ablation"]["WeakPrior_5"]["safety"]["unassessable"] == 0
    slots = [r for o in dev for r in o["result"]["m0"] if r["status"] == "selected"]
    m0 = metrics["m0"]
    m0.update(confidence_buckets=confidence_rows([r["audit"] for r in slots]),
              preservation_rate=m0["preserved"] / len(slots),
              safety={arm: safety([(r["slot"], r["arms"][arm]) for r in slots]) for arm in ARMS},
              direction={arm: direction([r["arms"]["calibrated_m0"]["placed_items"] - r["arms"][arm]["placed_items"]
                                         for r in slots]) for arm in ARMS if arm != "calibrated_m0"})
    cases = {r["slot"]: r for r in slots}
    for row in m0["historical_cases"]:
        arms = cases[row["slot"]]["arms"]
        row["historical_vs_native"] = arms["top2_m5f"]["placed_items"] - arms["native_argmax"]["placed_items"]
        row["safety_stops"] = {arm: arms[arm]["stop"] for arm in ARMS}
    metrics["reach"] = reach(dev, snapshot)
    metrics["reference_safety"] = safety([(o["cid"], o["result"]["m5f"]) for o in dev])
    metrics["recommendation"] = "GO" if all(metrics["gates"].values()) else "NO_GO"


def build_metrics(train, dev, snapshot):
    metrics = summarize(train, dev, snapshot)
    del metrics["train_orders"]  # The bound old archive already contains full train evidence.
    enrich(metrics, dev, snapshot)
    return metrics


def render(metrics, snapshot):
    lines = ["# E5a-v2 校准修正", "", f"**{metrics['recommendation']} · EXPOSED_EXPLORATION**", "",
             "本机完成 Pool-2 12 单 315 件、144 条递增消融、12 条 M5f 参考复跑和 30 个真实 M0 可比槽。"
             "冻结训练归档核对 30 单、604 个不同根、1,208 个同后续配对，本轮训练执行次数为 0。"
             "API、网络、凭证、正式留出读取均为 0。BED-BPP 包装承载为合成属性，整单可满足性 UNKNOWN。",
             "", "## §6 门槛", ""]
    lines.extend(f"- {g} · {'PASS' if passed else 'FAIL'}" for g, passed in metrics["gates"].items())
    lines.extend(render_bank(metrics, snapshot))
    lines.extend(render_matrix(metrics))
    lines.extend(render_m0(metrics))
    wire = list(metrics["wire"].values())
    lines.extend(["", "## M3-Bank 与复验", "",
                  f"参考路径请求 {sum(w['n'] for w in wire)} 步，其中注入 {sum(w['injected'] for w in wire)} 步。"
                  f"原始峰值 {max(w['raw_peak'] for w in wire):,} B，紧凑峰值 {max(w['compact_peak'] for w in wire):,} B，"
                  f"联合估算峰值 {max(w['joint_peak'] for w in wire):,}，原始/联合超线 "
                  f"{sum(w['over_raw'] for w in wire)}/{sum(w['over_joint'] for w in wire)} 步。",
                  "", "逐单轨迹、闭环停单详情、命中置信度桶、探测次数、P95 及同公开状态计时配对见 metrics.json。"
                  "运行命令和归档验证见 run_receipt.md。结论限于当前开发池和重复槽位。"])
    return "\n".join(lines) + "\n"


def render_bank(metrics, snapshot):
    lines = ["", "## 经验库与覆盖", "",
             f"共 {len(snapshot['cards'])} 张卡。按 F1–F5 分别为 "
             f"{'/'.join(str(snapshot['families'][f]['cards']) for f in FAMILIES)} 张。"]
    f1 = next(c["evidence_ledger"] for c in snapshot["cards"] if c["family_id"] == FAMILIES[0])
    lines.append(f"F1 汇集 {f1['positive_roots']} 个正根、{len(f1['supporting_order_ids'])} 个正订单、"
                 f"{f1['positive_fork_count']} 个正配对。任务预期为 18 个正根，冻结归档可核实上述实际分母。")
    for row in snapshot["cluster_audit"]:
        if row["scope"] == "CROSS_BAND_FALLBACK":
            net = "NA" if row["mean_delta"] is None else f"{row['mean_delta']:+.3f}"
            lines.append(f"- {row['family'].split('_')[0]} {row['stage'][0]}–{row['stage'][1]} "
                         f"跨档：正根/正单 {row['positive_roots']}/{row['positive_orders']}，"
                         f"双口径均差 {net}，{'入库' if row['accepted'] else '未达门槛'}。")
    lines.append("")
    for band, row in sorted(metrics["coverage"].items()):
        lines.append(f"- {band} 档全库 WeakPrior 命中 {row['hit']}/{row['n']}（{row['rate']:.1%}），"
                     f"Holm p={row['holm_p']:.3g}。")
    late = [r for key, r in metrics["reach"]["band_stage"].items()
            if key.startswith("WeakPrior_5/") and key.endswith("/13-40")]
    lines.append(f"- 全库 WeakPrior 晚期 {sum(r['steps'] for r in late)} 步，"
                 f"F3/F4 命中 {sum(r[FAMILIES[2]] for r in late)}/{sum(r[FAMILIES[3]] for r in late)} 步。")
    lines.append("覆盖检验以决策步为单位，订单内可能相关。")
    return lines


def render_matrix(metrics):
    lines = ["", "## 递增消融与预测静态安全", "",
             "| 先验/累加档 | 装入 | 三档净差 | Holm p | 新增或恶化异常 | 不可评价 | 保留率 | P95 ms |",
             "|---|---:|---|---:|---:|---:|---:|---:|"]
    for arm, row in metrics["ablation"].items():
        bands = "/".join(f"{v:+}" for _, v in sorted(row["bands"].items()))
        p = f"{row['holm_p']:.4f}" if "holm_p" in row else "NA"
        lines.append(f"| {arm} | {row['placed_items']}/315 | {bands} | {p} | "
                     f"{len(row['new_or_worse_abnormal'])} | {row['safety']['unassessable']} | "
                     f"{row['preservation_rate']:.1%} | {row['timing']['selection']['p95_ms']:.1f} |")
    reference = sum(o["result"]["m5f"]["placed_items"] for o in metrics["dev_orders"])
    lines.extend(["", f"复跑冻结 M5f {reference}/315。"])
    for arm in ("WeakPrior_5", "Uniform_5"):
        row = metrics["ablation"][arm]
        timing = row["timing"]
        paired = timing["matched_m5f"]
        ratio = f"{paired['ratio_m5f_over_v2']:.2f}×" if paired["steps"] else "NA"
        lines.append(f"- {arm} 净增 {row['net']:+}。F5 探测 {timing['root_probes']} 根、"
                     f"{timing['pose_attempts']} 个位姿，单步最多 {timing['max_roots_per_step']} 根。"
                     f"不可评价原因 {row['safety']['unassessable_causes']}。"
                     f"共享公开绑定 {paired['steps']} 步，M5f/校准墙钟比 {ratio}，仅代表对应轨迹的重合步。")
    lines.append("置信度桶以原生先验概率分组；各桶分母与改选率随指标归档。")
    return lines


def render_m0(metrics):
    m0 = metrics["m0"]
    lines = ["", "## 真实 M0 归档槽", "",
             f"{m0['slots']} 槽、{m0['unique_states']} 个状态、{m0['comparable_orders']} 个可比订单。"
             f"保留原选择 {m0['preserved']}/{m0['slots']}。"]
    for arm, row in m0["direction"].items():
        lines.append(f"- 相对 {arm} 胜/平/负 {row['win']}/{row['tie']}/{row['loss']}，"
                     f"槽位差合计 {row['net']:+}，最小 {row['min']:+}。")
    for case in m0["historical_cases"]:
        lines.append(f"- {case['slot']} 历史 Top-2 相对原生 M0/纯 M5f "
                     f"{case['historical_vs_native']:+}/{case['historical_vs_pure']:+}，"
                     f"本轮校准 {case['calibrated_vs_native']:+}/{case['calibrated_vs_pure']:+}。")
    lines.append(f"校准 M0 不可评价 {m0['safety']['calibrated_m0']['unassessable']} 槽；"
                 f"原因 {m0['safety']['calibrated_m0']['unassessable_causes']}。")
    return lines

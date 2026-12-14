"""E5a-v3 gate accounting and deterministic rendering."""
from collections import Counter
from math import isclose

from semantic_pallet_planner.jev_select.ebank.mining import NATURAL
from semantic_pallet_planner.jev_select.ebank.pool_train import require

from e5a_report import ARMS, summarize
from e5a_v2_metrics import direction, percentiles, reach, safety, timing


def confidence(audits):
    buckets = []
    for lo, hi in ((0, .25), (.25, .35), (.35, .5), (.5, .75), (.75, 1)):
        rows = [a for a in audits if lo <= a["confidence"] < hi or a["confidence"] == hi == 1]
        buckets.append({"interval": [lo, hi], "n": len(rows), "changes": sum(not a["preserved"] for a in rows),
                        "projection_changes": sum(a["native"] in a["projected"] for a in rows)})
    high = [a for a in audits if a["confidence"] >= .35]
    return {"buckets": buckets, "high": {"n": len(high), "preserved": sum(a["preserved"] for a in high),
                                         "projected_native": sum(a["native"] in a["projected"] for a in high)}}


def verify_audit(audit, gamma):
    scores, raw, correction = (audit[k] for k in ("scores", "raw_experience", "correction"))
    probs = audit["posterior"]
    require(scores.keys() == raw.keys() == correction.keys() == audit["scaled_logprior"].keys()
            and isclose(sum(probs.values()), 1) and not any(probs[label] for label in audit["projected"])
            and set(scores).isdisjoint(audit["projected"])
            and (not audit["hits"] or scores[audit["selected"]] == max(scores.values()))
            and all(correction[label] == max(-2.5, min(2.5, gamma * value))
                    and scores[label] == audit["scaled_logprior"][label] + correction[label]
                    for label, value in raw.items()), "Invalid v3 score or projection audit")
    f5 = audit["f5"]
    if f5:
        require(f5["roots"] == len(f5["probes"]) <= 6 and max(f5["strata"].values()) <= 2
                and set(f5["probes"]).isdisjoint(audit["projected"]), "Invalid F5 probe limit or projection")


def metrics_for(train, dev, snapshot, scale):
    metrics = summarize(train, dev, snapshot)
    del metrics["train_orders"]
    require(len(dev) == 12 and sum(len(o["result"]["matrix"]) for o in dev) == 144, "Incomplete matrix")
    require(sum(o["result"]["m5f"]["placed_items"] for o in dev) == 192, "M5f baseline total changed")
    m5_timing = {r["public_binding"]: r["elapsed_ms"] for o in dev for r in o["result"]["m5f_timings"]}
    gamma = scale["parameters"]["gamma"]
    for arm, matrix in metrics["ablation"].items():
        observations = [(o["cid"], o["result"]["matrix"][arm]) for o in dev]
        audits = [a for _, row in observations for a in row["audits"].values()]
        for audit in audits:
            verify_audit(audit, gamma)
        clocks = timing(audits, m5_timing)
        clocks["matched_m5f"]["v3_ms"] = clocks["matched_m5f"].pop("v2_ms")
        clocks["matched_m5f"]["ratio_m5f_over_v3"] = clocks["matched_m5f"].pop("ratio_m5f_over_v2")
        matrix.update(confidence=confidence(audits), safety=safety(observations), timing=clocks,
                      preservation_rate=sum(a["preserved"] for a in audits) / len(audits))
    metrics["gates"]["gain"] &= metrics["ablation"]["WeakPrior_5"]["safety"]["unassessable"] == 0
    metrics["m0"].update(m0_details(dev, gamma))
    metrics["reach"] = reach(dev, snapshot)
    metrics["reference_safety"] = safety([(o["cid"], o["result"]["m5f"]) for o in dev])
    metrics["scale"] = {k: v for k, v in scale.items() if k != "rows"}
    metrics["recommendation"] = "GO" if all(metrics["gates"].values()) else "NO_GO"
    return metrics


def m0_details(dev, gamma):
    slots = [r for o in dev for r in o["result"]["m0"] if r["status"] == "selected"]
    for row in slots:
        for audit in (row["audit"], row["uniform_audit"]):
            verify_audit(audit, gamma)
        require(row["probabilities"][row["audit"]["native"]] == row["audit"]["confidence"],
                "Archived Jev confidence changed")
    comparisons = {arm: direction([r["arms"]["calibrated_m0"]["placed_items"] - r["arms"][arm]["placed_items"]
                                   for r in slots]) for arm in ARMS if arm != "calibrated_m0"}
    key_counts = Counter((r["cid"], r["ordinal"]) for r in slots)
    targets = {("00100555", 2): 9, ("00100555", 3): 3, ("00102102", 3): 3}
    require(all(key_counts[k] == n for k, n in targets.items()), f"Archived focus slot counts differ: {key_counts}")
    native, uniform = (comparisons[arm]["net"] for arm in ("native_argmax", "calibrated_uniform"))
    return {"confidence": confidence([r["audit"] for r in slots]),
            "uniform_confidence": confidence([r["uniform_audit"] for r in slots]),
            "direction": comparisons, "focus_slots": [r["slot"] for r in slots if (r["cid"], r["ordinal"]) in targets],
            "safety": {arm: safety([(r["slot"], r["arms"][arm]) for r in slots]) for arm in ARMS},
            "p95": {key: percentiles([r[key]["elapsed_ms"] for r in slots]) for key in ("audit", "uniform_audit")},
            "synergy": {"vs_native_net": native, "vs_calibrated_uniform_net": uniform,
                        "observed": native > 0 and uniform >= 0}}


def render_scale(scale):
    p, pop, recipe = (scale[key] for key in ("parameters", "population", "recipe"))
    high = scale["high_preservation"]
    lines = ["## 冻结训练尺度", "",
             f"30 单，{pop['complete_roots']} 个完整绑定的多候选根，来自 {pop['root_appearances']} 次出现。"
             f"原基线共 {pop['archived_baseline_choice_appearances']} 次多候选，其中 "
             f"{pop['baseline_choice_appearances_without_full_root_receipt']} 次缺少完整根收据。"
             "本轮重建、挖掘、重聚类及训练原始数据解码均为 0。",
             f"WeakPrior 代理温度 {p['weak_temperature']}，0 个对齐训练模型概率。"
             f" BETA={p['beta']}，SMOOTHING={p['smoothing']}，GAMMA={p['gamma']:.12g}，"
             f"经验项上限 ±{p['experience_cap']}。分子 {recipe['target_median_scaled_logprior_span']:.6f}，"
             f"分母 {recipe['denominator']:.6f}（{recipe['denominator_population']}）。", "",
             "| 总体 | 根 | 命中 | 合法单候选 | v2 log 先验 | .15 平滑 log 先验 | v3 缩放先验 | 原始经验 | v2 截断经验 | v3 缩放后截断经验 |",
             "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|"]
    spans = ("v2_logprior_span", "smoothed_logprior_span", "scaled_logprior_span",
             "raw_experience_span", "v2_experience_span", "scaled_clipped_experience_span")
    for key, row in [(k, scale[k]) for k in ("overall", "low", "high")] + list(sorted(scale["by_band"].items())):
        values = " | ".join(f"{row[s]['median']:.5f} ({row[s]['zero']})" if row[s]["median"] is not None else
                            f"NA ({row[s]['zero']})" for s in spans)
        lines.append(f"| {key} | {row['n']} | {row['hits']} | {row['legal_singletons']} | {values} |")
    lines.extend(["", "跨度列为中位数（零跨度个数）。合法单候选、未命中及零值计入相应总体。",
                  f"训练 p≥.35 原动作保留 {high['preserved']}/{high['n']}（分母为 0 时 NA），"
                  f"其中原动作被 F1 投影 {high['native_projected']} 步。冻结后才开跑开发评分。", ""])
    return lines


def abnormal(safety_metrics):
    bad = {k: v for k, v in safety_metrics["stops"].items() if k not in NATURAL}
    unstable = bad.pop("PREDICTED_STATIC_INSTABILITY", 0)
    unassessable = sum(v for k, v in bad.items() if "UNASSESSABLE" in k)
    return f"{unstable}/{unassessable}/{sum(bad.values()) - unassessable}"


def bucket_text(report):
    return " · ".join(f"{b['changes']}/{b['n']}" for b in report["buckets"])


def render_matrix(metrics):
    lines = ["## Pool-2 全矩阵与预测静态监测", "",
             "| 先验/累加档 | 装入 | 净差 | 三档净差 | Holm p | 新增/恶化异常 | 失稳/不可评价/技术 | 保留率 | 桶内改选/分母 | p≥.35 保留 | P95 ms |",
             "|---|---:|---:|---|---:|---:|---|---:|---|---:|---:|"]
    for arm, row in sorted(metrics["ablation"].items(), key=lambda x: (x[0].startswith("Uniform"), x[0])):
        bands = "/".join(f"{v:+}" for _, v in sorted(row["bands"].items()))
        p = f"{row['holm_p']:.4f}" if "holm_p" in row else "NA"
        c = row["confidence"]
        high = c["high"]
        lines.append(f"| {arm} | {row['placed_items']}/315 | {row['net']:+} | {bands} | {p} | "
                     f"{len(row['new_or_worse_abnormal'])} | {abnormal(row['safety'])} | {row['preservation_rate']:.1%} | "
                     f"{bucket_text(c)} | {high['preserved']}/{high['n']} | {row['timing']['selection']['p95_ms']:.1f} |")
    lines.extend(["", "置信度桶为 [0,.25)、[.25,.35)、[.35,.50)、[.50,.75)、[.75,1]，按原生概率。"
                  "装入比较以订单配对、单侧精确符号翻转，每种先验对五个非空层做 Holm。"
                  "P95 为选择内部墙钟，包含检索与校准，排除候选生成、先验构造和监测，受并发影响。", ""])
    for o in metrics["dev_orders"]:
        for arm, r in sorted(o["result"]["matrix"].items()):
            if r["stop"] not in NATURAL:
                step = r["steps"][-1]
                lines.append(f"- {o['cid']} {arm} {step['decision_id']} · {r['stop']} · "
                             f"{step['monitor_reason'] or step['error']}")
    lines.extend(["", "### 检索覆盖", ""])
    for band, row in sorted(metrics["coverage"].items()):
        lines.append(f"- {band} 全库 WeakPrior {row['hit']}/{row['n']}（{row['rate']:.1%}），"
                     f"旧参考 {row['old_reference']:.1%}，Holm p={row['holm_p']:.4g}。")
    for arm in ("WeakPrior_5", "Uniform_5"):
        row = metrics["ablation"][arm]["timing"]
        lines.append(f"- {arm} F5 探测 {row['root_probes']} 根、{row['pose_attempts']} 个位姿，"
                     f"单步最多 {row['max_roots_per_step']} 根。")
    lines.extend(["", "覆盖检验按决策步计算，订单内可能相关。", ""])
    return lines


def render_m0(metrics):
    m = metrics["m0"]
    lines = ["## 真实 Jev M0 归档槽", "",
             f"34 原始槽中 30 个匹配，涉及 {m['unique_states']} 个公开根、{m['comparable_orders']} 单。"
             f"原生动作保留 {m['preserved']}/30。00100555 的归档 D0000/D0001 绑定实际决策 D0002/D0003。", "",
             "| 归档订单 / 步 | 精确归档槽 | 原生 p | 原生 | Top-2 | 纯 M5f | v3 | 同状态 Uniform v3 |",
             "|---|---|---:|---:|---:|---:|---:|---:|"]
    for row in (r for o in metrics["dev_orders"] for r in o["result"]["m0"] if r["status"] == "selected"):
        parts = " | ".join(f"{row['arms'][arm]['placed_items']} ({row['arms'][arm]['label']})" for arm in ARMS)
        marker = " **重点**" if row["slot"] in m["focus_slots"] else ""
        lines.append(f"| {row['cid']} D{row['ordinal']:04d}{marker} | {row['slot']} | "
                     f"{row['audit']['confidence']:.3g} | {parts} |")
    lines.append("")
    for arm, r in sorted(m["direction"].items()):
        lines.append(f"- 相对 {arm} 胜/平/负 {r['win']}/{r['tie']}/{r['loss']}，净差 {r['net']:+}，最小 {r['min']:+}。")
    for arm, row in sorted(m["safety"].items()):
        lines.append(f"- {arm} 失稳/不可评价/技术 {abnormal(row)}。")
    for key, report in (("M0", m["confidence"]), ("Uniform", m["uniform_confidence"])):
        high = report["high"]
        latency = m["p95"]["audit" if key == "M0" else "uniform_audit"]["p95_ms"]
        lines.append(f"- {key} 桶内改选/分母 {bucket_text(report)}，p≥.35 保留 "
                     f"{high['preserved']}/{high['n']}，原生投影 {high['projected_native']}，P95 {latency:.1f} ms。")
    for r in m["historical_cases"]:
        lines.append(f"- {r['slot']} 历史 Top-2 对纯 M5f {r['historical_vs_pure']:+}，"
                     f"v3 对纯 M5f {r['calibrated_vs_pure']:+}、对原生 {r['calibrated_vs_native']:+}。")
    syn = m["synergy"]
    lines.extend(["", f"协同观察 · {'满足' if syn['observed'] else '未满足'}。"
                  f"相对原生需 >0，实测 {syn['vs_native_net']:+}。"
                  f"相对校准 Uniform 需 ≥0，实测 {syn['vs_calibrated_uniform_net']:+}。"
                  "重复槽位共享部分公开状态，只作开发证据。", ""])
    return lines


def render(metrics):
    wire = list(metrics["wire"].values())
    lines = ["# E5a-v3 尺度匹配离线审计", "", f"**{metrics['recommendation']} · EXPOSED_EXPLORATION**", "",
             "本机完成 12 单 315 件、144 条闭环轨迹、12 条 M5f 参考和 30 个匹配 M0 槽。"
             "API、网络、凭证及正式留出读取均为 0。包装承载为合成属性，整单可满足性 UNKNOWN。", "",
             "## §6 五项门槛", ""]
    lines.extend(f"- {key} · {'PASS' if value else 'FAIL'}" for key, value in sorted(metrics["gates"].items()))
    lines.extend(["", f"四池隔离已复核，19 卡，F1–F5 卡数 "
                  f"{'/'.join(str(v['cards']) for _, v in sorted(metrics['families'].items()))}。", ""])
    lines.extend(render_scale(metrics["scale"]) + render_matrix(metrics) + render_m0(metrics))
    lines.extend(["## 冻结参考与紧凑载荷", "",
                  f"M5f 192/315，正文 {sum(w['n'] for w in wire)} 步，注入 {sum(w['injected'] for w in wire)} 步。"
                  f"原始峰值 {max(w['raw_peak'] for w in wire):,} B，"
                  f"紧凑峰值 {max(w['compact_peak'] for w in wire):,} B，"
                  f"联合估算峰值 {max(w['joint_peak'] for w in wire):,}/32,000，"
                  f"原始/联合超线 {sum(w['over_raw'] for w in wire)}/{sum(w['over_joint'] for w in wire)} 步。", "",
                  f"主进程内部计时 {metrics['wall_seconds']:.2f} 秒。"
                  "实际命令、退出与外部计时见 run_receipt.md。逐单轨迹、停单详情、分桶与逐状态分数见 metrics.json。"])
    return "\n".join(lines) + "\n"

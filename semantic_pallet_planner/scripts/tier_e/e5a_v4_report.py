"""Aggregate the preregistered gates and render the final development report."""
from collections import Counter
from math import exp, isclose, log

from semantic_pallet_planner.jev_select.ebank.calibration_v4 import VERSION
from semantic_pallet_planner.jev_select.ebank.mining import NATURAL
from semantic_pallet_planner.jev_select.ebank.pool_train import require

from e5a_report import ARMS, summarize
from e5a_v2_metrics import direction, percentiles, reach, safety, timing
from e5a_v3_report import confidence, render_matrix


def verify_audit(audit, probabilities, tau):
    scores, raw = (audit[k] for k in ("scores", "raw_experience"))
    log_exp, log_prior = (audit[k] for k in ("log_p_exp", "log_p_smooth"))
    posterior = audit["posterior"]
    projected = audit["projected"]
    chosen, native = audit["selected"], audit["native"]
    require(audit["version"] == VERSION and probabilities[native] == audit["confidence"]
            and audit["preserved"] == (chosen == native)
            and scores.keys() == raw.keys() == log_exp.keys() == log_prior.keys() == audit["logprior_v2"].keys()
            and set(scores) == set(probabilities) - set(projected)
            and posterior.keys() == probabilities.keys() and isclose(sum(posterior.values()), 1)
            and not any(posterior[label] for label in projected)
            and (scores[chosen] == max(scores.values()) if audit["hits"] else chosen == native and not projected),
            "Invalid v4 scoring or projection audit")
    weight = min(.65, max(.15, max(probabilities.values())))
    mass = sum(probabilities[label] for label in raw)
    peak = max(raw.values())
    evidence_z = log(sum(exp((value - peak) / tau) for value in raw.values()))
    require(weight == audit["w_prior"] and all(
        isclose(log_prior[label], log(.9 * (probabilities[label] / mass if mass else 1 / len(raw)) + .1 / len(raw)),
                abs_tol=1e-12)
        and isclose(log_exp[label], (raw[label] - peak) / tau - evidence_z, abs_tol=1e-12)
        and isclose(scores[label], weight * log_prior[label] + (1 - weight) * log_exp[label], abs_tol=1e-12)
        for label in scores), "v4 audit does not match frozen product of experts")
    f5 = audit["f5"]
    if f5:
        require(f5["roots"] == len(f5["probes"]) == sum(f5["strata"].values()) <= 6
                and max(f5["strata"].values(), default=0) <= 2
                and set(f5["probes"]) <= scores.keys(), "Invalid F5 probe limit or projection")


def preservation(audits):
    n = len(audits)
    preserved = sum(a["preserved"] for a in audits)
    return confidence(audits) | {"overall": {"n": n, "preserved": preserved,
                                            "changes": n - preserved, "rate": preserved / n if n else None}}


def m0_details(dev, tau):
    slots = [row for o in dev for row in o["result"]["m0"] if row["status"] == "selected"]
    for row in slots:
        verify_audit(row["audit"], row["probabilities"], tau)
        verify_audit(row["uniform_audit"], dict.fromkeys(row["probabilities"], 1 / len(row["probabilities"])), tau)
    comparisons = {arm: direction([r["arms"]["calibrated_m0"]["placed_items"] - r["arms"][arm]["placed_items"]
                                   for r in slots]) for arm in ARMS if arm != "calibrated_m0"}
    key_counts = Counter((r["cid"], r["ordinal"]) for r in slots)
    targets = {("00100555", 2): 9, ("00100555", 3): 3, ("00102102", 3): 3}
    require(all(key_counts[k] == n for k, n in targets.items()), "Archived focus slot counts differ")
    prior = preservation([r["audit"] for r in slots])
    changed = prior["overall"]["changes"]
    native_net = comparisons["native_argmax"]["net"]
    return {"confidence": prior, "uniform_confidence": preservation([r["uniform_audit"] for r in slots]),
            "direction": comparisons, "focus_slots": [r["slot"] for r in slots if (r["cid"], r["ordinal"]) in targets],
            "safety": {arm: safety([(r["slot"], r["arms"][arm]) for r in slots]) for arm in ARMS},
            "p95": {key: percentiles([r[key]["elapsed_ms"] for r in slots]) for key in ("audit", "uniform_audit")},
            "synergy": {"vs_native_net": native_net, "change_count": changed,
                        "vs_calibrated_uniform_net": comparisons["calibrated_uniform"]["net"],
                        "observed": native_net > 0 and changed > 0}}


def abnormal_stops(dev):
    for order in dev:
        result = order["result"]
        cohorts = [(order["cid"], arm, row) for arm, row in (result["matrix"] | {"M5f": result["m5f"]}).items()]
        cohorts.extend((slot["slot"], arm, row) for slot in result["m0"] if slot["status"] == "selected"
                       for arm, row in slot["arms"].items())
        for unit, arm, row in cohorts:
            if row["stop"] not in NATURAL:
                step = row["steps"][-1] if row["steps"] else {}
                yield {"unit": unit, "arm": arm, "stop": row["stop"], "placed_items": row["placed_items"],
                       "decision_id": step.get("decision_id"), "reason": step.get("monitor_reason"),
                       "error": step.get("error"), "monitor_detail": step.get("monitor_detail")}


def metrics_for(train, dev, snapshot, freeze):
    metrics = summarize(train, dev, snapshot)
    del metrics["train_orders"]
    require(len(dev) == 12 and all(set(o["result"]["matrix"]) == set(metrics["ablation"]) for o in dev),
            "Incomplete 144-trajectory matrix")
    require(sum(o["result"]["m5f"]["placed_items"] for o in dev) == 192, "M5f baseline total changed")
    m5_timing = {r["public_binding"]: r["elapsed_ms"] for o in dev for r in o["result"]["m5f_timings"]}
    tau = freeze["parameters"]["tau"]
    for arm, matrix in metrics["ablation"].items():
        observations = [(o["cid"], o["result"]["matrix"][arm]) for o in dev]
        audits = [a for _, row in observations for a in row["audits"].values()]
        for audit in audits:
            verify_audit(audit, audit["probabilities"], tau)
        clocks = timing(audits, m5_timing)
        matched = clocks["matched_m5f"]
        matched["v4_ms"] = matched.pop("v2_ms")
        matched["ratio_m5f_over_v4"] = matched.pop("ratio_m5f_over_v2")
        report = preservation(audits)
        matrix.update(confidence=report, safety=safety(observations), timing=clocks,
                      preservation_rate=report["overall"]["rate"])
    full = metrics["ablation"]["WeakPrior_5"]["safety"]
    metrics["gates"]["gain"] &= full["unassessable"] == 0 and all(
        stop in NATURAL or stop == "PREDICTED_STATIC_INSTABILITY" for stop in full["stops"])
    metrics["m0"].update(m0_details(dev, tau))
    metrics["reach"] = reach(dev, snapshot)
    metrics["reference_safety"] = safety([(o["cid"], o["result"]["m5f"]) for o in dev])
    metrics["reference_p95"] = percentiles([r["elapsed_ms"] for o in dev for r in o["result"]["m5f_timings"]])
    metrics["freeze"] = freeze
    metrics["abnormal_stops"] = list(abnormal_stops(dev))
    metrics["cards"] = {c["card_id"]: {"family": c["family_id"], "ledger": c["evidence_ledger"],
                                       "counterexamples": len(c["counterexamples"]),
                                       "limits": c["semantic_layer"]["counterexamples_and_limits"]}
                        for c in snapshot["cards"]}
    metrics["recommendation"] = "GO" if all(metrics["gates"].values()) else "NO_GO"
    return metrics


def render_m0(metrics):
    m = metrics["m0"]
    lines = ["## 真实 M0 槽位", "",
             f"{m['archived_rows']} 个归档槽中 {m['slots']} 个匹配，涉及 {m['unique_states']} 个公开根、"
             f"{m['comparable_orders']} 单。归档状态分布 {m['status_denominator']}。"
             "00100555 归档 D0000/D0001 对应实际决策 D0002/D0003。", "",
             "| 槽位 | 原生 p | 原生 | 历史 Top-2 | M5f | M0 v4 | Uniform v4 |",
             "|---|---:|---:|---:|---:|---:|---:|"]
    for row in (r for o in metrics["dev_orders"] for r in o["result"]["m0"] if r["status"] == "selected"):
        parts = " | ".join(f"{row['arms'][arm]['placed_items']} ({row['arms'][arm]['label']})" for arm in ARMS)
        lines.append(f"| {row['slot']} | {row['audit']['confidence']:.3g} | {parts} |")
    lines.append("")
    for arm, row in sorted(m["direction"].items()):
        lines.append(f"- v4 相对 {arm} 胜/平/负 {row['win']}/{row['tie']}/{row['loss']}，"
                     f"净差 {row['net']:+}，最小 {row['min']:+}。")
    for key, report in (("M0", m["confidence"]), ("Uniform", m["uniform_confidence"])):
        bins = " · ".join(f"{b['changes']}/{b['n']}" for b in report["buckets"])
        high, overall = report["high"], report["overall"]
        p95 = m["p95"]["audit" if key == "M0" else "uniform_audit"]["p95_ms"]
        lines.append(f"- {key} 桶内改选/分母 {bins}，p≥.35 保留 {high['preserved']}/{high['n']}，"
                     f"总体保留 {overall['preserved']}/{overall['n']}，P95 {p95:.1f} ms。")
    for row in m["historical_cases"]:
        lines.append(f"- {row['slot']} 历史 Top-2 相对 M5f {row['historical_vs_pure']:+}，"
                     f"v4 相对原生 {row['calibrated_vs_native']:+}、相对 M5f {row['calibrated_vs_pure']:+}。")
    syn = m["synergy"]
    lines.extend(["", f"协同观察 **{'满足' if syn['observed'] else '未满足'}**。"
                  f"M0 相对原生净差 {syn['vs_native_net']:+}，改选 {syn['change_count']}/{m['slots']}。"
                  f"相对同状态校准 Uniform 净差 {syn['vs_calibrated_uniform_net']:+}。"
                  "协同单列，五门判定独立。重复槽位共享状态，结论限于开发证据。", ""])
    return lines


def render_stop(metrics):
    if metrics["recommendation"] == "GO":
        return ["通过五门。E5c 的范围和预算列于业主审批单，当前授权发送量为 0。", "本轮硬停止。"]
    weak, uniform = (metrics["ablation"][f"{kind}_5"] for kind in ("WeakPrior", "Uniform"))
    m0 = metrics["m0"]["synergy"]
    return [
        f"全库 WeakPrior 净差 {weak['net']:+}（Holm p={weak['holm_p']:.4g}），"
        f"全库 Uniform 净差 {uniform['net']:+}（Holm p={uniform['holm_p']:.4g}）。"
        f"真实 M0 槽位净差 {m0['vs_native_net']:+}，相对同状态 Uniform {m0['vs_calibrated_uniform_net']:+}。"
        "上述消融和槽位结果分别反映闭环策略和同状态干预，不能归为同一个先验效应。",
        "论文证据保留冻结 M5f 参照、逐家族消融和具体失败案例。"
        "经验触发覆盖、闭环增益、模型先验贡献分别报告，并保留工程停单对完整分母的影响。",
        "本轮硬停止。E5c、正式留出和后续校准迭代均停止。",
    ]


def render(metrics):
    freeze = metrics["freeze"]
    pop, p = freeze["population"], freeze["parameters"]
    wire = list(metrics["wire"].values())
    lines = ["# E5a-v4 PoE 离线验收", "", f"**{metrics['recommendation']} · EXPOSED_EXPLORATION**", "",
             "本机复跑 Pool-2 全 12 单 315 件、144 条闭环轨迹和 12 条 M5f 参考，"
             "并核对 30 个真实 M0 归档槽。API、网络、凭证及正式留出访问均为 0。"
             "包装承载为合成属性，整单可满足性 UNKNOWN。", "",
             "## 冻结训练温度与 §6 五门", "",
             f"归档 {pop['orders']} 单，{pop['roots']} 个唯一根。正跨度 {pop['positive']}/{pop['roots']}，"
             f"零跨度 {pop['zero']}/{pop['roots']}。正值中位数 M_train={p['m_train']:.12g}，"
             f"τ=M_train/4={p['tau']:.12g}。同字节快照含 19 张卡，"
             f"F1–F5 卡数 {'/'.join(str(v['cards']) for _, v in sorted(metrics['families'].items()))}。"
             "冻结发生于任何新开发评分前。拟合只读取已归档原始经验跨度，训练重放、挖掘及重聚类为 0。", ""]
    lines.extend(f"- {gate} · {'PASS' if value else 'FAIL'}" for gate, value in sorted(metrics["gates"].items()))
    lines.extend(["", "增益要求至少两档净增、总净增 ≥20、Holm p≤.05，且通过预测静态监测及技术止损。", ""])
    lines.extend(render_matrix(metrics))
    lines.extend(["各臂总体保留分别为 " + "、".join(
        f"{arm} {r['preserved']}/{r['choice_audits']}" for arm, r in sorted(metrics["ablation"].items())) + "。", ""])
    lines.extend(render_m0(metrics))
    lines.extend(["## 异常停单清单", ""])
    lines.extend(f"- {r['unit']} {r['arm']} {r['decision_id']} · {r['stop']} · "
                 f"{r['reason'] or r['error']} · 已装 {r['placed_items']}" for r in metrics["abnormal_stops"])
    if not metrics["abnormal_stops"]:
        lines.append("全部臂异常停单 0。")
    lines.extend(["", "## 冻结参考与紧凑载荷", "",
                  f"M5f 192/315，P95 {metrics['reference_p95']['p95_ms']:.1f} ms。"
                  f"M3-Bank 正文 {sum(w['n'] for w in wire)} 步，注入 {sum(w['injected'] for w in wire)} 步。"
                  f"原始峰值 {max(w['raw_peak'] or 0 for w in wire):,} B，"
                  f"紧凑峰值 {max(w['compact_peak'] or 0 for w in wire):,} B，"
                  f"联合估算峰值 {max(w['joint_peak'] or 0 for w in wire):,}/32,000，"
                  f"原始/联合超线 {sum(w['over_raw'] for w in wire)}/{sum(w['over_joint'] for w in wire)} 步。", "",
                  f"主进程内部墙钟 {metrics['wall_seconds']:.2f} 秒。"
                  "执行回执记录实际命令、退出和外部计时。metrics.json 收录证据、卡片台账、分桶和逐步观测。", "",
                  "## 决策与硬停止", "", *render_stop(metrics)])
    return "\n".join(lines) + "\n"

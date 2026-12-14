"""Paired order-level estimates and the frozen E4b decision rule."""
from collections import Counter
from itertools import product
from math import ceil
from statistics import mean

from e4b_policy import ARMS, BASE, LOOK, SPACE

P95_LIMIT_MS = 1000.0
SPACE_TARGET_MS = 20.0
ALPHA = 0.05
REFUSALS = ("UNSTABLE", "UNASSESSABLE", "ERROR")
NATURAL_STOPS = {"ALL_ITEMS_PLACED", "STOP_NO_PHYSICAL_CANDIDATE",
                 "PREDICTED_STATIC_INSTABILITY", "STABILITY_UNASSESSABLE"}


def timing(samples):
    ordered = sorted(samples)
    return {"n": len(ordered), "mean_ms": mean(ordered) if ordered else None,
            "p95_ms": ordered[ceil(0.95 * len(ordered)) - 1] if ordered else None,
            "max_ms": ordered[-1] if ordered else None}


def paired_p(deltas):
    """Exact one-sided sign-flip p-value on the signed total order delta."""
    magnitudes = [abs(n) for n in deltas if n]
    observed = sum(deltas)
    at_least = sum(sum(sign * value for sign, value in zip(signs, magnitudes)) >= observed
                   for signs in product((-1, 1), repeat=len(magnitudes)))
    return at_least / (2 ** len(magnitudes))


def arm_stats(rows):
    monitors = Counter()
    for row in rows:
        monitors.update(row["monitor"])
    numeric = ("placed_volume_ratio", "placed_mass_ratio", "fixed_container_utilization",
               "envelope_utilization", "height_mm")
    stats = {}
    for key in numeric:
        values = [r[key] for r in rows if r.get(key) is not None]
        stats[key] = mean(values) if values else None
    stats.update({
        "orders": len(rows), "placed_items": sum(r["placed_items"] for r in rows),
        "planned_items": sum(r["planned_items"] for r in rows),
        "net": sum(r["net"] for r in rows), "outcomes": dict(Counter(r["outcome"] for r in rows)),
        "monitor": dict(monitors), "stops": dict(Counter(r["stop"] for r in rows)),
        "timing": timing([s for r in rows for s in r["choice_cpu_ms"]]),
    })
    return stats


def arm_gate(arm, metrics, groups, baseline):
    rows = [r for r in metrics["rows"] if r["arm"] == arm]
    overall = groups["全部"][arm]
    p95 = overall["timing"]["p95_ms"]
    return {
        "positive_bands": [band for band in groups if band != "全部" and groups[band][arm]["net"] > 0],
        "net": overall["net"], "paired_p": paired_p([r["net"] for r in rows]),
        "new_refusal_orders": [
            r["cid"] for r in rows if any(r["monitor"].get(code, 0) > baseline[r["cid"]]["monitor"].get(code, 0)
                                         for code in REFUSALS)
        ],
        "technical_failure_orders": [r["cid"] for r in rows if r["stop"] not in NATURAL_STOPS],
        "choice_cpu_p95_ms": p95,
        "latency_pass": p95 is not None and p95 <= P95_LIMIT_MS,
        "under_20ms_target": p95 is not None and p95 < SPACE_TARGET_MS if arm == SPACE else None,
    }


def aggregate(metrics):
    rows = metrics["rows"]
    baseline = {r["cid"]: r for r in rows if r["arm"] == BASE}
    for row in rows:
        delta = row["placed_items"] - baseline[row["cid"]]["placed_items"]
        row.update(net=delta, outcome="胜" if delta > 0 else "负" if delta < 0 else "平",
                   timing=timing(row["choice_cpu_ms"]))
    subsets = {"全部": rows}
    subsets.update({band: [r for r in rows if r["band"] == band] for band in sorted({r["band"] for r in rows})})
    groups = {band: {arm: arm_stats([r for r in subset if r["arm"] == arm]) for arm in ARMS}
              for band, subset in subsets.items()}
    gates = {arm: arm_gate(arm, metrics, groups, baseline) for arm in (SPACE, LOOK)}
    adjusted = 0.0
    for i, gate in enumerate(sorted(gates.values(), key=lambda g: g["paired_p"])):
        adjusted = max(adjusted, min(1.0, (len(gates) - i) * gate["paired_p"]))
        gate["holm_p"] = adjusted
        gate["go"] = (len(gate["positive_bands"]) >= 2 and gate["net"] > 0 and adjusted <= ALPHA
                      and not gate["new_refusal_orders"] and not gate["technical_failure_orders"]
                      and gate["latency_pass"])
    if any(g["go"] for g in gates.values()):
        decision = "GO"
    elif all(len(g["positive_bands"]) < 2 for g in gates.values()):
        decision = "NO_GO_STOP_ROUTE2_OFFLINE"
    else:
        decision = "NO_GO_GATE_NOT_MET"
    return groups, {"decision": decision, "arms": gates}


def fmt(value, spec):
    return format(value, spec) if value is not None else "NA"


def cells(row):
    monitor = row["monitor"]
    t = row["timing"]
    return " | ".join((
        f"{row['placed_items']}/{row['planned_items']}", fmt(row["placed_volume_ratio"], ".2%"),
        fmt(row.get("placed_mass_ratio"), ".2%"), fmt(row["fixed_container_utilization"], ".2%"),
        fmt(row["envelope_utilization"], ".2%"), fmt(row["height_mm"], ".0f"),
        "/".join(str(monitor.get(k, 0)) for k in REFUSALS),
        f"{fmt(t['mean_ms'], '.2f')}/{fmt(t['p95_ms'], '.2f')}",
    ))


def table_header(prefix, stop):
    columns = (*prefix, "装入", "体积比例", "质量比例", "固定容器", "包络利用率", "高度 mm",
               "失稳/不可评价/错误", "CPU 均值/P95 ms", "胜/平/负", "净增", stop)
    yield "| " + " | ".join(columns) + " |"
    yield "|" + "|".join(["---"] * len(columns)) + "|"


def table_rows(metrics):
    yield from table_header(("档", "臂"), "停单原因计数")
    for band, group in metrics["aggregates"].items():
        for arm, r in group.items():
            wtl = "/".join(str(r["outcomes"].get(k, 0)) for k in ("胜", "平", "负"))
            stops = ", ".join(f"{reason} ×{count}" for reason, count in r["stops"].items())
            yield f"| {band} | {arm} | {cells(r)} | {wtl} | {r['net']:+d} | {stops} |"
    yield ""
    yield "## 逐单结果"
    yield ""
    yield from table_header(("档", "订单", "臂"), "停单原因")
    for r in sorted(metrics["rows"], key=lambda row: (row["band"], row["cid"], ARMS.index(row["arm"]))):
        yield f"| {r['band']} | {r['cid']} | {r['arm']} | {cells(r)} | {r['outcome']} | {r['net']:+d} | {r['stop']} |"


def decision_text(go):
    yield f"**R2-1 {go['decision']}**"
    yield ""
    for arm, gate in go["arms"].items():
        bands = "、".join(gate["positive_bands"]) or "无"
        yield (f"- `{arm}` 净增 {gate['net']:+d} 件，净增档 {bands}，"
               f"单侧配对 p={gate['paired_p']:.4f}，Holm 校正 p={gate['holm_p']:.4f}，"
               f"新增监测拒单 {len(gate['new_refusal_orders'])}，技术失败 {len(gate['technical_failure_orders'])}，"
               f"多候选 CPU P95 {fmt(gate['choice_cpu_p95_ms'], '.2f')} ms。")
    yield ""
    if go["decision"] == "GO":
        yield ("R2-2 建议先在 Pool-2 归档同状态上配对验证 M0 原生动作、M0 跨箱 Top-2 先验加冻结评分、"
               "M5 原生分层加相同评分。冻结候选映射与先验缺失处理。另设经验开关消融，并用同前缀、同续策的"
               "正负例编译对比经验。整单远程对照另行申请授权。")
    elif go["decision"] == "NO_GO_STOP_ROUTE2_OFFLINE":
        yield "建议停止路线 2 离线搜索。下一决策可转回另行授权的 Step P2 正式 12 单评估。"
    else:
        yield "当前证据未达到预设准入条件，保留已观察到的分段收益，维持 R2-2 暂缓。"


def render(metrics):
    rows = metrics["rows"]
    audits = [s["selection_audit"] for row in rows if row["arm"] == LOOK
              for s in row["steps"] if s.get("selection_audit")]
    three = sum(len(a["strata"]) == 3 for a in audits)
    attempts = max((r["attempts"] for a in audits for r in a["probes"].values()), default=0)
    target = "达到" if metrics["go"]["arms"][SPACE]["under_20ms_target"] else "超出"
    lines = [
        "# E4b · 独立空间与承载评分", "",
        "**EXPOSED_EXPLORATION**。Pool-2 12 单、4 臂。主基线复用 E4a 同机冻结回放并逐单核对输入摘要，"
        "E4b 重放三个 M5 臂。各臂的最终选择经共享独立 `pct_contact_network_v2` 监测。", "",
        *decision_text(metrics["go"]), "",
        "## 机制与运行口径", "",
        "M5d 显式惩罚地面及低层弱承载，通过率充足的强承载堆叠没有遮挡代价。"
        "其几何分只用于承载同分时裁决。M5e 按最大空矩形、边接触、共面平层、包络、高度增量与强重底座联合评分，"
        "所有公开候选均参与评分。地面及候选当前层最大空矩形是切片可用空间代理。"
        f"M5e {target} 20 ms 多候选 P95 工程目标。", "",
        f"M5f 有 {len(audits)} 个多候选决策，其中 {three} 个决策三箱均有可选根并进入比较。"
        f"每箱保留最多 2 个根，实测每根最多尝试 {attempts} 个后继位姿。"
        "后继仅在现有可见缓冲内，用共享物理判断检查抽样位姿。"
        "深度计入根及一个后继，未命中只表示这批抽样未找到后继。", "",
        "统计单位为订单。总装入显著提升定义为总配对差为正且两臂单侧精确符号翻转检验经 Holm 校正后 p≤0.05。"
        "三段净增分别用各段装入件数差之和判断。推断仅用于暴露开发集探索。", "",
        "## 分段与总计", "",
        "比例与垛高按订单取均值，基线质量比例为 NA（E4a 归档缺该项）。"
        "体积比例分母为订单体积，固定容器以固定容积为分母，包络以本次实际外包体积为分母。"
        "CPU 是多候选选择的进程时间，分段合并样本，P95 按最近秩。"
        "E4b 同一订单在臂间共享公共生成器缓存，该公共阶段在选择 CPU 计时之外。", "",
        *table_rows(metrics), "",
        "## 命令与复现", "",
        "激活 NBU 后于仓库根目录执行。", "",
        "```sh",
        'e4b_python="$(command -v python)"',
        'env -i PATH=/usr/bin:/bin PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=semantic_pallet_planner/src "$e4b_python" semantic_pallet_planner/scripts/tier_e/e4b_run.py',
        'env -i PATH=/usr/bin:/bin PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=semantic_pallet_planner/src "$e4b_python" -m unittest semantic_pallet_planner/tests/unit/test_e4b_decoupled_critic.py -v',
        "```", "",
        f"基线 Git `{metrics['base_git_head']}`。Pool-2 授权读取 {metrics['isolation']['pool2_raw_opens']} 次。"
        "模型调用、网络访问、凭证读取、正式留出接触均为 0。R2-2 和 Step P2 为 `NOT_RUN`。", "",
    ]
    return "\n".join(lines)

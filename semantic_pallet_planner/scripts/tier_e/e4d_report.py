"""E4d pairing, decision gate and full-denominator report."""
from e4b_policy import BASE
from e4b_report import ALPHA, arm_gate, arm_stats, cells, fmt, table_header, timing

from e4d_policy import ONE, TWO

ARMS = (BASE, ONE, TWO)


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
    gates = {arm: arm_gate(arm, metrics, groups, baseline) for arm in (ONE, TWO)}
    adjusted = 0.0
    for i, gate in enumerate(sorted(gates.values(), key=lambda g: g["paired_p"])):
        adjusted = max(adjusted, min(1.0, (len(gates) - i) * gate["paired_p"]))
        gate["holm_p"] = adjusted
        gate["go"] = (len(gate["positive_bands"]) >= 2 and gate["net"] > 0 and adjusted <= ALPHA
                      and not gate["new_refusal_orders"] and not gate["technical_failure_orders"]
                      and gate["latency_pass"])
    for arm, gate in gates.items():
        del gate["under_20ms_target"]
        p95 = gate["choice_cpu_p95_ms"]
        gate["engineering_target_met"] = p95 is not None and (p95 < 20 if arm == ONE else p95 <= 100)
    return groups, {"decision": "GO" if any(g["go"] for g in gates.values()) else "NO_GO", "arms": gates}


def audits(rows):
    yield "## E4c 停点复现"
    yield ""
    yield (f"原动作、候选池摘要及选后状态逐步核对。8 个停点中，"
           f"{sum(r['occluded'] for r in rows)} 个超过净空容差，"
           f"{sum(r['has_positive_overlap'] for r in rows)} 个存在正面积重叠且箱顶高于落位基底。"
           "每个遮挡物的公开包围盒、交叠面积及高度差保存在 metrics.json。")
    yield ""
    yield "| 订单 | E4c 臂 | 步（从 1 起） | 动作 | 目标基底 mm | 最高阻挡箱顶 mm | 监测高度差 mm | 净空遮挡 | 选后原因 |"
    yield "|---|---|---|---|---|---|---|---|---|"
    for r in rows:
        yield (f"| {r['cid']} | {r['arm']} | {r['step']} | {r['label']} | {r['candidate_bounds_mm'][4]:g} | "
               f"{fmt(r['highest_blocker_top_mm'], 'g')} | {fmt(r['monitor_height_delta_mm'], 'g')} | "
               f"{'有' if r['occluded'] else '无'} | {r['monitor_reason']} |")


def tables(metrics):
    yield "## 分档及总体"
    yield ""
    yield ("比例和垛高按订单平均。基线质量比例为 NA（冻结归档未提供）。体积比例分母为订单体积，"
           "固定容器比例分母为固定容积，包络比例分母为实装外包体积。CPU 计多候选选择进程时间，P95 按最近秩。")
    yield ""
    yield from table_header(("档", "臂"), "停单原因计数")
    for band, group in metrics["aggregates"].items():
        for arm in ARMS:
            row = group[arm]
            outcomes = "/".join(str(row["outcomes"].get(k, 0)) for k in ("胜", "平", "负"))
            stops = ", ".join(f"{reason} ×{n}" for reason, n in row["stops"].items())
            yield f"| {band} | {arm} | {cells(row)} | {outcomes} | {row['net']:+d} | {stops} |"
    yield ""
    yield "## 逐单结果"
    yield ""
    yield from table_header(("档", "订单", "臂"), "停单原因")
    for row in sorted(metrics["rows"], key=lambda r: (r["band"], r["cid"], ARMS.index(r["arm"]))):
        yield (f"| {row['band']} | {row['cid']} | {row['arm']} | {cells(row)} | "
               f"{row['outcome']} | {row['net']:+d} | {row['stop']} |")


def decision_lines(metrics):
    go = metrics["go"]
    yield f"**R2-1 {go['decision']}**"
    yield ""
    for arm, gate in go["arms"].items():
        positive = "、".join(gate["positive_bands"]) or "无"
        yield (f"- {arm} 全池 {gate['net']:+d} 件，净增档 {positive}，单侧 p={gate['paired_p']:.8f}，"
               f"Holm p={gate['holm_p']:.8f}，新增监测拒单 {len(gate['new_refusal_orders'])}，"
               f"技术停单 {len(gate['technical_failure_orders'])}，CPU P95 {fmt(gate['choice_cpu_p95_ms'], '.2f')} ms。")
    yield ""
    if go["decision"] == "GO":
        yield ("R2-2 提案。冻结 E4d 通过门槛的臂、公开特征与配对评估。先在已归档同状态比较 M0 原生选择、"
               "E4d 冻结策略与 jev-1.14.0 M0 每箱 Top-2 先验加同一 E4d 打分，"
               "对概率缺失的箱预先固定回退规则。经验编译单设干预开关，记录同前缀与同续策的正负例。"
               "经 Owner 授权后再执行远程、提交或推送。")
    else:
        yield "维持 R2-2 暂缓。完整分母、时延和停单证据交 Owner 裁决。"


def render(metrics):
    return "\n".join([
        "# E4d · 顶向下公开几何可达性补全", "",
        "**EXPOSED_EXPLORATION**。Pool-2 12 单，E4a 同机冻结基线与 E4d 两新臂。"
        "共享候选生成及独立选后 pct_contact_network_v2 均遵循原配置。", "",
        *decision_lines(metrics), "", *audits(metrics["e4c_replays"]), "", *tables(metrics), "",
        "## 执行口径", "",
        "公共根池完整保留，遮挡为排序的第一惩罚键。全遮挡时延用 E4c 加权得分决定。"
        "后继沿用原位姿提议顺序和探测上限，仅以通过公开净空和共享物理校验的后继提供序列收益。"
        "其他数值权重沿用 E4c。统计单位为订单，使用单侧精确符号翻转和双臂 Holm 校正。"
        "API、网络、凭证与 Tier-P 正式留出接触为 0。", "",
        "从仓库根目录执行，先激活 NBU。", "",
        "```sh",
        'e4d_python="$(command -v python)"',
        'env -i PATH=/usr/bin:/bin PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=semantic_pallet_planner/src "$e4d_python" semantic_pallet_planner/scripts/tier_e/e4d_run.py',
        'env -i PATH=/usr/bin:/bin PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=semantic_pallet_planner/src "$e4d_python" -m unittest semantic_pallet_planner/tests/unit/test_e4d_topdown_clearance.py -v',
        "```", "",
    ])

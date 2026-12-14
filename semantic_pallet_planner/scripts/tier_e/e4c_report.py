"""Matched order-level analysis and E4c evidence report."""
from e4b_policy import BASE
from e4b_report import ALPHA, arm_gate, arm_stats, cells, fmt, table_header, timing

from e4c_policy import ONE, TWO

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


def audit_section(metrics):
    reports = metrics["e4b_replays"]["support"]
    payload = metrics["e4b_replays"]["bytes"]
    yield "## E4b 五个不可评价停点"
    yield ""
    yield (f"支撑面积比低于 0.90 有 {sum(r['low_support'] for r in reports)}/5，"
           f"归一化质心余量低于 0.20 有 {sum(r['low_margin'] for r in reports)}/5，"
           f"两者同时低有 {sum(r['low_support'] and r['low_margin'] for r in reports)}/5。"
           "归一化余量为 2 × 公开毫米余量 / 候选短边。"
           "同池未选动作未接受监测，公开特征差异只用于核对擦边假设。")
    yield ""
    yield "| 订单 | E4b 臂 | 步（从 1 起） | 已选 | 支撑比 | 余量 mm | 归一化余量 | 支撑箱 | 基底 z mm | 同池动作 | 选后原因码 |"
    yield "|---|---|---|---|---|---|---|---|---|---|---|"
    for report in reports:
        row = report["candidates"][report["selected"]]
        yield (f"| {report['cid']} | {report['arm']} | {report['step']} | {report['selected']} | "
               f"{row['support_ratio']:.5f} | {row['com_margin_mm']:.3f} | {row['margin_fraction']:.3f} | "
               f"{row['support_box_count']} | {row['z_base_mm']} | {len(report['candidates'])} | "
               f"{report['monitor_reason']} |")
    yield ""
    yield "每一候选的四项公开特征与选中标签均导出至 metrics.json，按订单、臂及决策标识定位。"
    yield ""
    yield "## E4b 字节停点"
    yield ""
    yield (f"{payload['cid']} 第 {payload['step']} 步（{payload['decision_id']}），"
           f"{payload['candidates']} 个可选动作。Canonical UTF-8 原始正文 **{payload['raw_bytes']:,} B**，"
           f"其中 load_changes（含字段名和分隔符）**{payload['load_changes_bytes']:,} B"
           f" / {payload['load_changes_fraction']:.2%}**。"
           f"compact_ancestors_v1 本地线格式正文 **{payload['compact_bytes']:,} B**。"
           f"相对冻结 {payload['limit_bytes']:,} B，原始余量 {payload['raw_headroom_bytes']:+,} B，"
           f"紧凑余量 {payload['compact_headroom_bytes']:+,} B。")
    yield ""
    yield ("该单显示较低垛高也可能产生很大的祖先载荷字段。紧凑结果是本地线格式测量。"
           "E4c 各臂仍走冻结的前置原始大小校验。较长订单存在触发该门槛的工程风险，"
           "正式留出上的发生率未知。紧凑字节数也不等于远程 token 计量。")


def result_tables(metrics):
    yield "## 分档及总体"
    yield ""
    yield ("比例与垛高按订单平均，基线质量比例为 NA（冻结归档未含该值）。"
           "体积比例以订单体积为分母，固定容器以固定容积为分母，包络以实装外包体积为分母。"
           "CPU 计多候选选择进程时间，P95 用最近秩。")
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


def render(metrics):
    go = metrics["go"]
    lines = [
        "# E4c · 公开支撑稳健补全与载荷字节审计", "",
        "**EXPOSED_EXPLORATION**。Pool-2 12 单，E4a 同机冻结主基线加两个 E4c 臂。"
        "E4b 六个停点使用原动作与原冻结配置复现，独立选后监测协议一致。", "",
        f"**R2-1 {go['decision']}**", "",
    ]
    for arm, gate in go["arms"].items():
        bins = "、".join(gate["positive_bands"]) or "无"
        status = "达到" if gate["engineering_target_met"] else "超出"
        lines.append(
            f"- {arm} 全池 {gate['net']:+d} 件，净增档 {bins}，单侧 p={gate['paired_p']:.5f}，"
            f"Holm p={gate['holm_p']:.5f}。新增监测拒单 {len(gate['new_refusal_orders'])}，"
            f"技术停单 {len(gate['technical_failure_orders'])}，多候选 CPU P95 {fmt(gate['choice_cpu_p95_ms'], '.2f')} ms，"
            f"{status}臂内时延目标。"
        )
    lines.extend(["",
        ("R2-2 建议冻结现有公共候选与支撑项。先在已归档同状态比较 M0 原生选择、"
         "M0 每箱 Top-2 加冻结评分、现有公共评分。经验编译单设开关，配对同前缀及续策。另行授权后才实跑远程。"
         if go["decision"] == "GO" else "维持 R2-2 暂缓。上述完整分母证据交 Owner 裁决是否转回 Step P2。"),
        "", *audit_section(metrics), "", *result_tables(metrics), "",
        "## 执行与口径", "",
        "单侧精确符号翻转对整单配对件数差计数，两臂 Holm 校正。"
        "M5f 采用每箱 Top-2、固定探测预算和有界后继修正，实际落位始终来自共享根候选。"
        "API、网络、凭证和 Tier-P 正式留出接触为 0。", "",
        "从仓库根目录执行，先激活 NBU。", "",
        "```sh",
        'e4c_python="$(command -v python)"',
        'env -i PATH=/usr/bin:/bin PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=semantic_pallet_planner/src "$e4c_python" semantic_pallet_planner/scripts/tier_e/e4c_run.py',
        'env -i PATH=/usr/bin:/bin PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=semantic_pallet_planner/src "$e4c_python" -m unittest semantic_pallet_planner/tests/unit/test_e4c_support_robust.py -v',
        "```", "",
    ])
    return "\n".join(lines)

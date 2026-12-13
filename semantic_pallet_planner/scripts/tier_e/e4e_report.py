"""Render the owner decision and its quantitative evidence."""
from collections import Counter


def tally(row):
    return f"{row['wins']}/{row['ties']}/{row['losses']}"


def prior_table(metrics):
    prior = metrics["prior"]
    slots = metrics["m0_slots"]
    status = Counter(row["status"] for row in slots)
    lines = [
        "## A · R2-2 神经先验", "",
        f"判定 **{prior['recommendation']}**。来源为 E3i、E3k、E3m、E3o 的真实 jev-1.14.0 M0。"
        f"{len(slots)} 条归档记录中，{status['selected']} 条具有已验证概率，"
        f"{status['STOP_NO_PHYSICAL_CANDIDATE']} 条为无候选终止，{status['NOT_RUN']} 条未运行。"
        "每条分叉在原公共状态、完整候选池及映射上比较，首步后统一采用纯 M5f。", "",
        "| 对照（前者相对后者） | 归档响应胜/平/负 | 唯一状态胜/平/负 | 订单胜/平/负 | 订单均值之和（件） | 新增或恶化的异常停单 |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    names = {"native_argmax": "M0", "pure_m5f": "纯 M5f", "top2_m5f": "Top-2 + M5f"}
    for name, row in prior["contrasts"].items():
        a, b = (names[arm] for arm in name.split("_vs_"))
        order = row["orders"]
        harms = len(row["new_or_worse_abnormal_stop_slots"])
        lines.append(f"| {a} / {b} | {tally(row['response_slots'])} | {tally(row['unique_states'])} | "
                     f"{tally(order)}（{order['comparable']}/{order['planned']} 单有对照） | "
                     f"{order['sum_of_order_means']:+.2f} | {harms} |")
    primary = prior["contrasts"]["top2_m5f_vs_pure_m5f"]
    lines.extend(["", "先对同状态的归档响应等权平均，再对同订单的状态等权平均。"
                  "九个无可比概率归档订单保留在 12 单分母，差值为 NA。"
                  "模型返回的有效并列 argmax 保持原标签，Top-2 先验仅改变进入 M5f 前瞻的根候选。", ""])
    examples = primary["nonzero_examples"]
    for sign, title in ((1, "最大改善"), (-1, "最大退化")):
        eligible = [row for row in examples if sign * row["delta"] > 0]
        if eligible:
            row = max(eligible, key=lambda item: sign * item["delta"])
            lines.append(f"- {title}为 {row['slot']}，相对纯 M5f {row['delta']:+d} 件，"
                         f"终止 {row['treatment_stop']} / {row['control_stop']}。")
        else:
            lines.append(f"- 归档响应没有相对纯 M5f 的{title[-2:]}例。")
    return lines


def wire_table(metrics):
    rows = metrics["wire_by_order"]
    limits = metrics["wire_limits"]
    n = sum(r["choice_requests"] for r in rows.values())
    decisions = sum(len(r["steps"]) for r in rows.values())
    raw = max((r["peak_raw"] for r in rows.values()), key=lambda x: x["raw_bytes"])
    joint = max((r["peak_joint"] for r in rows.values()), key=lambda x: x["joint_estimate"])
    raw_over = sum(r["raw_over"] for r in rows.values())
    joint_over = sum(r["joint_over"] for r in rows.values())
    lines = [
        "## B · 12 单长轨迹载荷", "",
        f"全部 {decisions} 个决策中，{n} 步生成正文，其余为单候选或无候选。"
        f"原生峰值 **{raw['raw_bytes']:,} B**（{raw['decision_id']}，"
        f"余量 {limits['raw_bytes'] - raw['raw_bytes']:+,} B，超线 {raw_over}/{n}）。"
        f"紧凑联合峰值 **{joint['joint_estimate']:,}**（{joint['decision_id']}，"
        f"余量 {limits['joint_tokens'] - joint['joint_estimate']:+,}，超线 {joint_over}/{n}）。", "",
        "| Pool-2 订单 | 正文步数 | 原生字节峰值 | 紧凑字节峰值 | 联合 Token 峰值 |",
        "|---|---:|---:|---:|---:|",
    ]
    for cid, row in rows.items():
        lines.append(f"| {cid} | {row['choice_requests']} | {row['peak_raw']['raw_bytes']:,} | "
                     f"{row['peak_joint']['compact_bytes']:,} | {row['peak_joint']['joint_estimate']:,} |")
    lines.extend(["", "计算按 Tier-P wire 常量，联合估算含 4,096 输出预留。"
                  "本表为无记忆原始正文和压缩格式估算，带记忆的远程臂与未见订单须另做技术验证。"])
    return lines


def render(metrics):
    rows = metrics["equivalence"]
    counts = Counter()
    for row in rows:
        counts[row["arm"]] += row["placed_items"]
    totals = "，".join(f"{arm} {placed} 件" for arm, placed in counts.items())
    decision = metrics["prior"]["recommendation"]
    recommendation = (
        "建议由 Owner 先批准小批远程 R2-2 验证，并保留纯 M5f 对照。"
        if decision == "GO" else
        "建议暂缓 R2-2 付费小批，在 Owner 单独批准并冻结八臂矩阵后，将两条 0-API M5 策略纳入 Step P2。"
    )
    lines = [
        "# E4e · M5 生产抽离与离线审计", "",
        "**EXPOSED_EXPLORATION**。Pool-2 12 单。API、Socket、凭证与 Tier-P 留出访问均为 0。"
        "公共候选器与独立选后监测沿用原合同。", "",
        f"双臂 **{len(rows)}/24** 条轨迹与 E4d 归档一致（{totals}）。"
        f"逐步核对 {sum(len(row['steps']) for row in rows)} 次路由、候选池摘要、所选标签、落地、监测与错误，"
        "并比较归档保留的策略探测日志和订单终止原因。CPU 时间及归档未保存的完整动作体不参与逐字节比较。", "",
        *prior_table(metrics), "", *wire_table(metrics), "",
        "## 决策建议", "", recommendation,
        "M5e 应保留 E4d 的 00100659 监测求解错误，M5f 为主要确定性候选。"
        "实验使用暴露开发订单，合成承载与可满足性 UNKNOWN 的边界沿用 E4d。"
        "本轮到离线审计和集中 QA 为止。", "",
        "## 本地复现", "", "激活 NBU 环境后，从仓库根目录执行。", "",
        "```sh",
        'nbu_python="$(command -v python)"',
        'env -i PATH=/usr/bin:/bin PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=semantic_pallet_planner/src '
        '"$nbu_python" semantic_pallet_planner/scripts/tier_e/e4e_run.py',
        'env -i PATH=/usr/bin:/bin PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=semantic_pallet_planner/src '
        '"$nbu_python" -m unittest semantic_pallet_planner/tests/unit/test_e4e_m5_production.py -v',
        "```", "",
    ]
    return "\n".join(lines)

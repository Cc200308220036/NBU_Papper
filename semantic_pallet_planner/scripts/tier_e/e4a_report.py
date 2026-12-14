"""Aggregate the completed E4a matrix and render the experiment summary."""
from __future__ import annotations

from collections import Counter
import math
from statistics import mean


def timing(samples):
    ordered = sorted(samples)
    return {
        "n": len(ordered),
        "mean_ms": mean(ordered) if ordered else None,
        "p95_ms": ordered[math.ceil(0.95 * len(ordered)) - 1] if ordered else None,
        "max_ms": ordered[-1] if ordered else None,
        "total_cpu_s": sum(ordered) / 1000,
    }


NATURAL_STOPS = {"ALL_ITEMS_PLACED", "STOP_NO_PHYSICAL_CANDIDATE",
                 "PREDICTED_STATIC_INSTABILITY", "STABILITY_UNASSESSABLE"}


def counts(rows, field):
    total = Counter()
    for row in rows:
        total.update(row[field])
    return dict(total)


def aggregate(metrics):
    rows = metrics["rows"]
    baseline, _, *variants = metrics["primary_arms"]
    bases = {r["cid"]: r for r in rows if r["arm"] == baseline}
    arms = list(dict.fromkeys(r["arm"] for r in rows))
    groups = {"全部": rows}
    groups.update({band: [r for r in rows if r["band"] == band] for band in sorted({r["band"] for r in rows})})
    for row in rows:
        delta = row["placed_items"] - bases[row["cid"]]["placed_items"]
        row.update(delta_boxes=delta, result="胜" if delta > 0 else "负" if delta < 0 else "平")
    results = {
        band: {arm: aggregate_arm([r for r in group if r["arm"] == arm]) for arm in arms}
        for band, group in groups.items()
    }
    gates = {}
    thresholds = metrics["thresholds"]
    for arm in variants:
        paired = [r for r in rows if r["arm"] == arm]
        overall = results["全部"][arm]
        wins = [b for b in groups if b != "全部" and results[b][arm]["delta_boxes"] > 0]
        refusals = [
            r["cid"] for r in paired
            if any(r["monitor"].get(key, 0) > bases[r["cid"]]["monitor"].get(key, 0)
                   for key in ("UNSTABLE", "UNASSESSABLE", "ERROR"))
        ]
        technical = [r["cid"] for r in paired if r["stop"] not in NATURAL_STOPS]
        p95 = overall["choice_timing"]["p95_ms"]
        worst = max(r["timing"]["total_cpu_s"] for r in paired)
        gates[arm] = {
            "positive_bands": wins, "delta_boxes": overall["delta_boxes"],
            "new_refusal_orders": refusals, "technical_failure_orders": technical,
            "choice_cpu_p95_ms": p95, "worst_order_selection_cpu_s": worst,
            "go": len(wins) >= thresholds["positive_bands"] and overall["delta_boxes"] > 0
            and len(refusals) <= thresholds["new_monitor_refusal_orders"] and not technical
            and p95 is not None and p95 <= thresholds["p95_ms"] and worst <= thresholds["order_selection_cpu_s"],
        }
    return results, {"decision": "GO" if any(row["go"] for row in gates.values()) else "NO_GO", "arms": gates}


def aggregate_arm(rows):
    envelopes = [r["envelope_utilization"] for r in rows if r["envelope_utilization"] is not None]
    return {
        "orders": len(rows), "planned_items": sum(r["planned_items"] for r in rows),
        "placed_items": sum(r["placed_items"] for r in rows),
        "delta_boxes": sum(r["delta_boxes"] for r in rows),
        "w_t_l": {name: sum(r["result"] == name for r in rows) for name in ("胜", "平", "负")},
        "placed_volume_ratio": mean(r["placed_volume_ratio"] for r in rows),
        "fixed_container_utilization": mean(r["fixed_container_utilization"] for r in rows),
        "height_mm": mean(r["height_mm"] for r in rows),
        "envelope_utilization": mean(envelopes) if envelopes else None,
        "monitor": counts(rows, "monitor"),
        "stops": dict(Counter(r["stop"] for r in rows)),
        "timing": timing([sample for r in rows for sample in r["cpu_samples_ms"]]),
        "choice_timing": timing([sample for r in rows for sample in r["choice_cpu_ms"]]),
    }


def number(value):
    return f"{value:.2f}" if value is not None else "NA"


def outcome_cells(row):
    monitor = row["monitor"]
    t = row["timing"]
    envelope = row["envelope_utilization"]
    envelope_text = f"{envelope:.2%}" if envelope is not None else "NA"
    return (
        f"{row['placed_items']}/{row['planned_items']} | {row['placed_volume_ratio']:.2%} | "
        f"{row['fixed_container_utilization']:.2%} | {envelope_text} | {row['height_mm']:.0f} | "
        f"{monitor.get('UNSTABLE', 0)}/{monitor.get('UNASSESSABLE', 0)} | "
        f"{number(t['mean_ms'])}/{number(t['p95_ms'])}"
    )


def diagnostic_table(metrics):
    yield "| 订单 | 提前停缺件 | 地面不可叠/弱承载摆放 | 末步失载面积 m² 不可叠/弱 | 失去下一步资格 步/箱 | 反事实可恢复 步/箱 | 多高度露顶/可减少 步 | 同高度分片/可减少 步 | 停单候选拒绝前三项 |"
    yield "|---|---:|---:|---:|---:|---:|---:|---:|---|"
    base = {r["cid"]: r for r in metrics["rows"] if r["arm"] == metrics["primary_arms"][0]}
    for cid, d in metrics["diagnostics"].items():
        surf = d["terminal_surface"]
        area = (
            f"{surf['floor_nonstackable_top_mm2'] / 1e6:.3f}/{surf['floor_weak_top_mm2'] / 1e6:.3f}"
            if surf else "NA"
        )
        rejected = ", ".join(f"{key} {n}" for key, n in Counter(d["terminal_generator_rejections"]).most_common(3))
        yield (
            f"| {cid} | {base[cid]['planned_items'] - base[cid]['placed_items']} | "
            f"{d['floor_nonstackable_placements']}/{d['floor_weak_placements']} | {area} | "
            f"{d['visible_box_block_steps']}/{d['visible_box_block_events']} | "
            f"{d['top6_recoverable_steps']}/{d['top6_recoverable_events']} | "
            f"{d['multi_top_level_steps']}/{d['avoidable_fragmentation_steps']} | "
            f"{d['coplanar_fragmented_steps']}/{d['avoidable_coplanar_fragmentation_steps']} | {rejected or 'NA'} |"
        )


def decision_section(metrics):
    gates = metrics["go"]["arms"]
    yield f"**R2-1 {metrics['go']['decision']}**。以每臂配对净增、监测拒绝和选择 CPU 判定。"
    yield ""
    for arm, gate in gates.items():
        bands = "、".join(gate["positive_bands"]) or "无"
        yield (
            f"- `{arm}` 净增 {gate['delta_boxes']:+d} 件，净增档位 {bands}，"
            f"新增预测失稳、不可评价或监测错误订单 {len(gate['new_refusal_orders'])}，"
            f"技术失败 {len(gate['technical_failure_orders'])}，"
            f"多候选 CPU P95 {number(gate['choice_cpu_p95_ms'])} ms，"
            f"单单选择 CPU 最大 {gate['worst_order_selection_cpu_s']:.2f} s。"
        )
    yield ""
    yield (
        "R2-2 设计建议。先冻结 M0 原生动作、M0 概率排序候选的 Top-K+同一后继评分、几何 Top-K+同一后继评分三臂。"
        "匹配公开状态、候选与展示映射，并登记原生候选覆盖、概率缺失、改选及单步 CPU。"
        "先用 Pool-2 已归档同状态概率做离线重排与覆盖审计，报告真实归档只覆盖的状态。"
        "再在单列、书面授权的 Pool-2 配对整单试验中评估轨迹分化与监测停单。"
        "对比经验单独设消融，记录共同前缀、相同后续策略、负例与来源，形成冻结规则后才考虑 Tier-P。"
        "当前试验与 M0 的完整配对、经验注入和正式留出测试均为 `NOT_RUN`。"
    )
    if metrics["go"]["decision"] == "NO_GO":
        yield ""
        yield "当前结果支持继续诊断失利与代价，R2-2 设计留作后续决策备选。"


def diagnostic_overview(metrics):
    ds = list(metrics["diagnostics"].values())
    totals = Counter()
    for d in ds:
        totals.update({key: value for key, value in d.items() if type(value) is int})
    terminals = [d["terminal_surface"] for d in ds if d["terminal_surface"] is not None]
    nonstack_area = sum(t["floor_nonstackable_top_mm2"] for t in terminals) / 1e6
    weak_area = sum(t["floor_weak_top_mm2"] for t in terminals) / 1e6
    depths = [r for d in ds for r in d["steps"]]
    avoidable = sum(r["same_box_fragmentation_excess_mm2"] for r in depths) / 1e6
    coplanar = sum(r["same_box_coplanar_excess_mm2"] for r in depths) / 1e6
    return (
        f"基线 {totals['committed_step_count']} 个实际提交步。地面不可叠箱 {totals['floor_nonstackable_placements']} 次，"
        f"地面弱承载箱 {totals['floor_weak_placements']} 次。在 {len(terminals)} 个可测空候选终点，"
        f"对应地面露顶面积合计 {nonstack_area:.3f}/{weak_area:.3f} m²。"
        f"装入基线动作后，{totals['visible_box_block_steps']} 步共 {totals['visible_box_block_events']} 箱次失去下一步候选，"
        f"其中 {totals['top6_recoverable_events']} 箱次有 Top-6 同状态替代证据。"
        f"{totals['multi_top_level_steps']} 步露顶跨多个高度，"
        f"{totals['avoidable_fragmentation_steps']} 步有同箱替代可减少这类分散，总差 {avoidable:.3f} m²。"
        f"{totals['coplanar_fragmented_steps']} 步出现同高度分片，"
        f"{totals['avoidable_coplanar_fragmentation_steps']} 步有同箱替代可减少分片，差 {coplanar:.3f} m²。面积按状态累加。"
    )


def summary(metrics):
    primary = set(metrics["primary_arms"])
    p = metrics["profile"]
    lines = [
        "# E4a · Pool-2 可见缓冲前瞻", "",
        "**EXPOSED_EXPLORATION** · 12 单 × 5 个主臂。共享 E2 候选生成与逐动作独立 v2 监测。", "",
        *decision_section(metrics), "", "## 基线诊断", "", diagnostic_overview(metrics), "",
        "露顶面积按竖直无遮挡投影计算，并要求公开最矮箱的净空。弱承载以当前公开质量中位数判定，"
        "跨高度分散以主高度之外的面积度量。同高度分片以露顶几何边连通定义，每层最大连通片之外的面积为碎片。"
        "这些面积包含形状与可用性近似，实际可放性以共享候选器为准。"
        "跨状态频次和面积描述机会损失。替代动作恢复候选只证明同状态、当前候选器下的短程反事实，"
        "无法核算整单早停中各因素独立造成的缺件数。拒绝计数来自生成器尝试，重复采样可能多次计数。",
        "", *diagnostic_table(metrics), "", "## K 剖析", "",
        "| K | 样本 | 平均 CPU ms | P95 CPU ms | 最大 CPU ms |",
        "|---:|---:|---:|---:|---:|",
    ]
    for k, stats in p["by_k"].items():
        lines.append(f"| {k} | {stats['n']} | {number(stats['mean_ms'])} | {number(stats['p95_ms'])} | {number(stats['max_ms'])} |")
    pairs = {}
    for sample in p["samples"]:
        key = sample["cid"], sample["choice_index"]
        pairs.setdefault(key, set()).add(sample["label"])
    agree = sum(len(labels) == 1 for labels in pairs.values())
    scope = "已跑双前瞻臂完整 12 单" if p["sensitivity_k"] is not None else "样本保守预算越界，完整宽度敏感性为 NOT_RUN"
    lines.extend([
        "", f"主矩阵使用 K={p['primary_k']}。{scope}。",
        f"两个宽度在 {agree}/{len(pairs)} 个配对状态上选择相同。"
        "剖析只计策略计算的进程 CPU，每单取首、中、末三个多候选状态，每组测量先清空 E2 缓存。"
        "每臂整单以空缓存启动，单内沿用共享缓存。"
        "矩阵选择 CPU 含本地结果封装，单候选选择记结构性 0，空池无选择样本。"
        "CPU P95 使用最近秩。逐单 episode CPU 另存于 metrics.json，包含公共生成、监测和提交。",
        "", "## 分段汇总", "",
        "装入体积比例为装入体积/整单计划体积。固定容器利用率以容器最大允许体积为分母。"
        "包络利用率以装载物的水平外包矩形面积乘垛高为分母。分段体积比例与垛高按订单取均值，空装的包络利用率为 NA。CPU 汇总合并段内选择样本。静拒列为预测静态失稳/不可评价计数。",
        "", "| 段 | 臂 | 装入 | 体积比例 | 固定容器 | 包络利用率 | 垛高 mm | 静拒 | CPU 均/P95 ms | 胜/平/负 | 净增 | 停单原因计数 |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|",
    ])
    for band, arms in metrics["aggregates"].items():
        for arm, row in arms.items():
            wtl = "/".join(str(row["w_t_l"][name]) for name in ("胜", "平", "负"))
            stops = ", ".join(f"{stop} ×{n}" for stop, n in row["stops"].items())
            lines.append(f"| {band} | {arm} | {outcome_cells(row)} | {wtl} | {row['delta_boxes']:+d} | {stops} |")
    lines.extend([
        "", "## 逐单配对结果", "",
        "| 段 | 订单 | 臂 | 装入 | 体积比例 | 固定容器 | 包络利用率 | 垛高 mm | 静拒 | CPU 均/P95 ms | 胜平负 | 净增 | 停单原因 |",
        "|---|---|---|---:|---:|---:|---:|---:|---:|---:|---|---:|---|",
    ])
    for row in sorted(metrics["rows"], key=lambda r: (r["band"], r["cid"], r["arm"] not in primary, r["arm"])):
        lines.append(
            f"| {row['band']} | {row['cid']} | {row['arm']} | {outcome_cells(row)} | "
            f"{row['result']} | {row['delta_boxes']:+d} | {row['stop']} |"
        )
    lines.extend([
        "", "## 复现", "",
        "从仓库根目录执行。首次运行基线、K 剖析及五臂矩阵。", "",
        "```sh",
        'e4a_python="$(command -v python)"  # 先激活 NBU Conda 环境',
        'env -i PATH=/usr/bin:/bin PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=semantic_pallet_planner/src "$e4a_python" semantic_pallet_planner/scripts/tier_e/e4a_run.py',
        "```", "",
        f"Git 基线 `{metrics['base_git_head']}`。新增脚本哈希已写入 metrics.json。"
        f"实验读取 {metrics['isolation']['pool2_raw_opens']} 次授权原始记录，网络/凭证/留出审计拦截均为 0，模型调用 0。", "",
    ])
    return "\n".join(lines)

"""Render E3p's compact diagnostic from its machine-readable results."""
def monitors(counts):
    return "/".join(str(counts.get(status, 0)) for status in ("STABLE", "UNSTABLE", "UNASSESSABLE"))


def render(metrics):
    focus = metrics["bifurcation"]
    lines = [
        "# E3p · D0002 分叉与共面支撑层离线审计",
        "",
        f'**{metrics["decision"]}** · `EXPOSED_EXPLORATION` · 基线 `{metrics["base_commit"]}`。',
        "全程 0 模型 API、0 网络请求、0 凭证读取。仅按封存池 2 清单定向解码 12 单，池 1 零打开、零候选枚举、零回放。",
        "",
        "## E3o 真实分叉的逐步归因",
        "",
        "使用真实归档的实际动作重放两条 M4 轨迹。逐步匹配状态、候选池、展示映射及提交后摘要，并独立复验选后 v2。",
        "整槽定义为同一高度、可承托、有净空且完整未遮挡的箱顶矩形。支撑深度从地板箱记 1，面积分载账本使用原公共记录。",
        "",
        "| 重复 | 步 | 动作 | 候选 | z=160 完整槽，提交前→后 | 选中箱支撑深度 | 本次作用到下层的顶载增量 kg | v2 / 终止 |",
        "|---|---|---|---:|---|---:|---|---|",
    ]
    for trace in focus["recorded"]:
        for step in trace["steps"]:
            before = ", ".join(step["deck_before"].get("160.0", [])) or "—"
            after = ", ".join(step["deck_after_on_existing_levels"].get("160.0", [])) or "—"
            changes = ", ".join(
                f'{change["object_id"]} +{change["increment_top_load_kg"]:.3f}'
                for change in step["selected_top_load_changes"]
            ) or "—"
            lines.append(
                f'| R{trace["repeat"]:02d} | {step["decision"].rsplit("_", 1)[-1]} | {step["label"] or "—"} '
                f'| {step["candidate_count"]} | {before} → {after} | {step["selected_support_depth"] or "—"} '
                f'| {changes} | {step["stop"] or step["v2"] or "—"} |'
            )
    lines.extend(["", "两条轨迹的终点均为空物理候选池。下表汇总公共生成器的姿态拒绝计数。计数以枚举姿态为单位，同一位置可能重复采样。", "",
                  "| 重复 | 装入 | 终点最大支撑深度 | 各缓冲箱的生成拒绝 |",
                  "|---|---:|---:|---|"])
    for trace in focus["recorded"]:
        terminal = trace["steps"][-1]
        rejects = []
        for row in terminal["generation"]:
            details = ", ".join(f"{code} ×{count}" for code, count in sorted(row["rejections"].items()))
            rejects.append(f'{row["pick_item_id"]}: {details}（返回 {row["returned"]}）')
        lines.append(f'| R{trace["repeat"]:02d} | {terminal["placed"]}/18 | {terminal["support_depth_before"]} '
                     f'| {"<br>".join(rejects)} |')
    capacity = focus["intact_faces_after_action"]
    lines.extend(["", f'共同前缀上，C43 保留 {len(capacity["C43"])} 个整槽，C47 保留 {len(capacity["C47"])} 个。'
                  "C47 横跨 B003 与 B004，令两个完整支撑面失去整槽资格，随后两条轨迹的可选位置与缓冲演化分开。"
                  "逐箱剩余顶载、可见箱规格、各高度完整面和支持链数据见 metrics.json。整槽数是几何代理，"
                  "可行性仍取决于箱体姿态、支撑、净高及顶载。",
                  "", "### 同前缀强制分叉", "",
                  "| D0002 强制动作 | 保留 160 mm 整槽 | 固定续策 | 装入 | v2 稳定/失稳/不可评价 | 终止 |",
                  "|---|---|---|---:|---|---|"])
    for row in focus["forced_branches"]:
        label = row["first_label"]
        lines.append(f'| {label} | {", ".join(capacity[label]) or "—"} | `{row["policy"]}` '
                     f'| {row["placed_items"]}/18 | {monitors(row["v2"])} | {row["termination_reason"]} |')
    effects = {}
    for row in focus["forced_branches"]:
        effects.setdefault(row["policy"], {})[row["first_label"]] = row["placed_items"]
    comparisons = "，".join(f'`{policy}` {values["C43"] - values["C47"]:+d} 件'
                            for policy, values in effects.items())
    lines.extend(["", f"固定续策下，C43 相对 C47 为 {comparisons}。真实轨迹的 3 件差距随续策改变，"
                  "归档同时记录了首次落位、后续选择和缓冲演化的共同影响。"])
    lines.extend(["", "## M4-LayerDeck · 池 2 全 12 单", "",
                  "两种固定本地策略各做 12 组订单级配对，从空托盘起步。地板沿用同箱同向可见可放集合严格包含。"
                  "任意正高度仅比较同箱同高度的已有候选，优先保留更多完整无障碍箱顶矩形，依几何分、质心边际和支撑数处理并列。"
                  "每组包含原策略、仅地板规则和完整 LayerDeck 三臂。各臂每次只独立监测选定动作，未成功的选后监测立即停单。", "",
                  "| 固定续策 | 尺寸档 | 订单 | 胜/平/负 | 净件数 | 触发单 | 地板/上层触发 | 触发/全部决策 | 触发/多候选决策 | v2 基准→变体 | 新增监测停单 |",
                  "|---|---|---:|---|---:|---:|---|---|---|---|---:|"])
    for policy, groups in metrics["stress_summary"].items():
        for band, row in groups.items():
            triggers = row["triggers"]
            floor, elevated = triggers.get("floor", 0), triggers.get("elevated", 0)
            lines.append(
                f'| `{policy}` | {band} | {row["orders"]} | {row["win"]}/{row["tie"]}/{row["loss"]} '
                f'| {row["net_placed"]:+d} | {row["triggered_orders"]} | {floor}/{elevated} '
                f'| {floor + elevated}/{row["decision_steps"]} ({row["trigger_rate_all"]:.1%}) '
                f'| {floor + elevated}/{row["multi_candidate_steps"]} ({row["trigger_rate_multi"]:.1%}) '
                f'| {monitors(row["reference_v2"])} → {monitors(row["layer_v2"])} | {row["new_monitor_stops"]} |'
            )
    lines.extend(["", "完整 LayerDeck 相对仅地板规则的增量", "",
                  "| 固定续策 | 尺寸档 | 胜/平/负 | 净件数 | v2 仅地板→完整 | 新增监测停单 |",
                  "|---|---|---|---:|---|---:|"])
    for policy, groups in metrics["stress_vs_floor_only"].items():
        for band, row in groups.items():
            lines.append(f'| `{policy}` | {band} | {row["win"]}/{row["tie"]}/{row["loss"]} '
                         f'| {row["net_placed"]:+d} | {monitors(row["reference_v2"])} → {monitors(row["layer_v2"])} '
                         f'| {row["new_monitor_stops"]} |')
    lines.extend(["", "| 订单 | 档 | 本地策略 | 基准→仅地板→完整 / 分母 | 终止（基准→仅地板→完整） |",
                  "|---|---|---|---|---|"])
    for row in metrics["stress_orders"]:
        ref, floor, variant = row["reference"], row["floor_only"], row["layer_deck"]
        lines.append(f'| {row["component"]} | {row["band"]} | `{row["policy"]}` '
                     f'| {ref["placed_items"]}→{floor["placed_items"]}→{variant["placed_items"]} / {row["items"]} '
                     f'| {ref["termination"]} → {floor["termination"]} → {variant["termination"]} |')
    lines.extend(["", "## NearTie-Stabilizer · 真实概率回读", "",
                  "按原始数值的十进制表示比较，取距最高概率 ≤0.01 的标签。按公开 geometry_score 降序、"
                  "com_margin_mm 降序、支撑箱数升序排定，完全同分优先保留原选。"
                  "规则保留候选池和原概率，不从 PCT、后续到货或续策结果读入特征，额外请求与 token 均为 0。",
                  "",
                  "| 真实归档 | 可回读 | 近打平 | 改选 | 跨箱 | 跨高度 | 质心边际下降 |",
                  "|---|---:|---:|---:|---:|---:|---:|"])
    for tag, archive in metrics["historical_m0"].items():
        switched = [row for row in archive["rows"] if row["changed"]]
        decreases = sum(r["selected_features"]["com_margin_mm"] < r["native_features"]["com_margin_mm"]
                        for r in switched)
        lines.append(f'| {tag} | {archive["archived"]} | {archive["near_ties"]} | {archive["changed"]} '
                     f'| {sum(not r["same_object"] for r in switched)} | {sum(not r["same_stratum"] for r in switched)} '
                     f'| {decreases} |')
    lines.extend(["", "E3m 的 R02/M0 历史记为 NOT_RUN，E3b 的归档范围以已执行的 M0 步为准。"
                  "E3o 的 D0002 共前缀有两条 M4 臂的原生 Jev 概率，单列如下。",
                  "", "| E3o 归档步 | Top1−Top2 | 平手集合 | 原生→规则选中 |",
                  "|---|---:|---|---|"])
    for row in focus["native_m4_arm_near_ties"]:
        lines.append(f'| {row["decision_id"]} | {row["top_margin"]} | {", ".join(row["eligible"])} '
                     f'| {row["native"]}→{row["selected"]} |')
    lines.extend(["", "历史原生 M0 改选动作使用可绑定的池 2 前缀及两种固定续策复验。",
                  "", "| 归档 | 续策 | 原选→改选 | 装入 | v2 原选→改选 | 终止 |", "|---|---|---|---|---|---|"])
    for row in metrics["historical_changed_suffixes"]:
        base, alt = row["reference"], row["stabilizer"]
        lines.append(f'| {row["slot"]} | `{row["policy"]}` | {base["first_label"]}→{alt["first_label"]} '
                     f'| {base["placed_items"]}→{alt["placed_items"]} / {base["planned_items"]} '
                     f'| {monitors(base["v2"])} → {monitors(alt["v2"])} '
                     f'| {base["termination_reason"]} → {alt["termination_reason"]} |')
    lines.extend(["", f'历史改选未能绑定固定续策的归档数为 {len(metrics["historical_changed_slots_not_replayed"])}。'
                  "续策只回答固定本地策略的整单后果。改选后真实 Jev 的续轨仍未知。",
                  "", "## 硬止损裁决", "",
                  "将“明显多于”操作化为两种固定策略各自全池胜比负至少多 2 单，同时三档各净胜且净增件数为正，"
                  "无新增拒绝或技术停单。完整机制相对原策略和仅地板规则均须达到门槛，"
                  "可绑定历史改选还须完成续策检查且无新增监测停单。"
                  "此门槛用于探索性推进决策。包装承载是合成属性，整单可行性及基础模型暴露未知。"])
    if metrics["next_pool2_minimal_budget"] is None:
        lines.append("裁决 **PIVOT_TO_WRAP_UP**。转入 E3a–E3p 机理、适用边界及负例收束。本轮不产生池 2 追加预算建议。")
    else:
        budget = metrics["next_pool2_minimal_budget"]
        lines.append(f'预算建议最多 {budget["max_sends"]} 次发送，重试 {budget["max_retries"]} 次，需另行授权。')
    lines.extend(["", "## 复算", "",
                  "`PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=semantic_pallet_planner/src python -m "
                  "semantic_pallet_planner.jev_select.packaging_tier_e_e3p_audit`", ""])
    return "\n".join(lines)

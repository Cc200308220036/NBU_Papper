"""Zero-network development pressure test and formal P1 deliverable assembly."""
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory

from .. import episode
from ..contracts import digest
from ..ledger import read
from ..tier_e import LocalBaselineSelector, pool1_isolation_guard, write_json, write_text
from .analysis import analyze
from .batch import development_entries, materialize, matrix, run_development, source_tags
from .manifest import E3H, OUTPUT, freeze, require
from .retrieval import Gate, load_cards
from .runner import configuration
from .wire import CAP, M0, M3V1, M3V2, M4, OUTPUT_RESERVE, wire_request


def inspect_order(task, identity, entry, gate):
    requests, stops = [], Counter()
    cfg = configuration(task, identity)

    def record(phase, event):
        if phase != "decision_ready":
            return
        stops[event["route"]] += 1
        if event["route"] != "CHOICE_REQUIRED":
            return
        native = event["context"]["request_body"]
        audits = {}
        for arm in (M0, M3V1, M3V2, M4):
            _, audits[arm], _ = wire_request(native, arm, gate, source_tags(entry))
        require(audits[M0]["wire_digest"] == audits[M4]["wire_digest"], "TIER_P_M4_WIRE_NOT_NATIVE")
        require(len({audit["candidate_label_order_digest"] for audit in audits.values()}) == 1,
                "TIER_P_CROSS_ARM_LABEL_ORDER_CHANGED")
        requests.append({"decision": event["decision_id"], "placed_before": event["before"]["placed_count"],
                         "candidates": len(event["context"]["criteria"]), "arms": audits})

    run = episode.run_episode(task, LocalBaselineSelector("local_first"), cfg,
                              job_id=task["task_id"], method="jev_no_memory", hook=record)
    return {"component": entry["component_id"], "planned_items": entry["items"],
            "termination": run["checkpoint"]["reason"], "routes": dict(stops), "choice_requests": requests}


def pressure(repo, *, progress=None):
    with pool1_isolation_guard(allow_raw=True) as guards:
        manifest, entries = development_entries(repo)
        gate, identity = Gate(load_cards(repo)), digest(manifest)
        results = []
        historical = {row["component_id"]: row["steps"]
                      for row in read(repo / E3H / "metrics.json")["development_orders"]}
        for cid, entry in entries.items():
            task = materialize(repo, entry, entries, formal=False)
            row = inspect_order(task, identity, entry, gate)
            archived = {step["decision_id"]: step["gate_hit"] for step in historical[cid] if step["route"] == "CHOICE_REQUIRED"}
            found = {step["decision"]: step["arms"][M3V1]["gate_hit"] for step in row["choice_requests"]}
            row["e3h_gate_replay_match"] = found == archived
            results.append(row)
            if progress:
                progress(cid)
        steps = [step for row in results for step in row["choice_requests"]]
        peak, injected_peak = {}, {}
        for arm in (M0, M3V1, M3V2, M4):
            largest = max(steps, key=lambda step: step["arms"][arm]["bytes"])
            peak[arm] = largest["arms"][arm] | {"decision": largest["decision"], "placed_before": largest["placed_before"]}
            injected = [step for step in steps if step["arms"][arm]["extra_bytes_vs_native_compact"] > 0]
            if injected:
                maximum = max(injected, key=lambda step: step["arms"][arm]["bytes"])
                injected_peak[arm] = maximum["arms"][arm] | {"decision": maximum["decision"],
                                                             "placed_before": maximum["placed_before"]}
        return {"orders": results, "choice_steps": len(steps), "peak": peak,
                "injected_peak": injected_peak,
                "e3h_gate_order_matches": sum(row["e3h_gate_replay_match"] for row in results),
                "over_context_budget": sum(not step["arms"][arm]["eligible"] for step in steps for arm in peak),
                "isolation": dict(guards), "gate_digest": digest(gate.cards)}


def render(manifest, metrics):
    lines = ["# Tier-P P1 · 冻结与零调用预检", "",
             "本轮正式发送授权 0。Core-6 使用封存静态收据，Expansion-6 只计算必要几何与质量条件。"
             "12 单正式留出均零策略回放、零候选枚举。登记外暴露与整单可行性仍为 UNKNOWN。",
             "", "| 组件 | 队列 | 档位 | 排名 | 箱数 | 静态必要条件 |", "|---|---|---|---:|---:|---|"]
    for row in manifest["orders"]:
        low, high = row["band"]
        lines.append(f"| {row['component_id']} | {row['cohort']} | {low}–{high} | {row['rank']} | {row['items']} | "
                     f"{row['static_necessary_conditions']['static_screen_status']} |")
    lines.extend(["", "| 队列 | 箱数 | 发送硬上限 | E3o 发送率代理 | 25%–60% 情景 |",
                  "|---|---:|---:|---:|---|"])
    for cohort, row in manifest["budget"].items():
        low, high = row["sensitivity_25_60_percent"]
        lines.append(f"| {cohort} | {row['sum_order_items']} | {row['hard_cap']} | {row['proxy_sends']} | {low}–{high} |")
    p = metrics["pressure"]
    lines.extend(["", f"池 2 压测覆盖 {len(p['orders'])} 单、{p['choice_steps']} 个多候选步。"
                  f"与 E3h 历史门控逐步相符 {p['e3h_gate_order_matches']}/12 单。"
                  f"超过联合余量 {p['over_context_budget']} 个请求视图。",
                  f"联合估计使用上取整的输入代理并预留 {OUTPUT_RESERVE} 个输出 tokens，"
                  f"阈值 {CAP} tokens。该输入代理来源于 E3o 的已观察倍率，未来真实 token 由响应回执核查。", "",
                  "| 臂 | 峰值字节 | 联合估计 | 峰值步 |", "|---|---:|---:|---|"])
    for arm, peak in p["peak"].items():
        lines.append(f"| {arm} | {peak['bytes']} | {peak['joint_token_estimate']} | {peak['decision']} |")
    for arm, peak in p["injected_peak"].items():
        lines.append(f"| {arm}（注入子集峰值） | {peak['bytes']} | {peak['joint_token_estimate']} | {peak['decision']} |")
    dry = metrics["dry_run"]
    first = manifest["first_order"]
    lines.extend(["", f"六臂干跑计划 {dry['planned_slots']} 槽，记录 {sum(row['termination'] != 'NOT_RUN' for row in dry['rows'])} 槽。"
                  f"首单技术闸门 `{dry['first_order_gate_passed']}`。真实调用 0。",
                  "", "正式矩阵内本地臂各一次，远程臂各三次。顺序按组件及重复轮换。"
                  "Full-12 的 M4 对 M0 装入比例为主要比较。对每组件先求各臂三次的均值，"
                  "再计算组件配对差、双侧精确符号秩检验与组件 Bootstrap 区间。"
                  "技术停点和 NOT_RUN 保留在计划分母，完整配对推断另列缺测。",
                  "", f"P2 需提供绑定冻结清单和卡库 SHA 的书面授权记录。"
                  f"首单 {first['component']} 的 {first['slots']} 槽技术验收上限为 {first['hard_cap']} 次发送。"
                  "首单技术验收后，"
                  "需持 FULL_RELEASE 记录恢复同一账本再执行其余订单。静态必要条件失败仍占完整分母。",
                  "", "激活 NBU 后从仓库根目录执行 P1。先定位解释器，再以空环境启动。", "",
                  "```sh",
                  'p1_python="$(command -v python)"',
                  'env -i PATH=/usr/bin:/bin PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=semantic_pallet_planner/src "$p1_python" -m semantic_pallet_planner.jev_select.tier_p --preflight --gate-first-order',
                  "```", ""])
    return "\n".join(lines)


def preflight(repo: Path, *, progress=None):
    manifest = freeze(repo)
    output = repo / OUTPUT
    write_json(output / "tier_p_12_manifest.json", manifest)
    stress = pressure(repo, progress=progress)
    with TemporaryDirectory() as scratch:
        dry = run_development(repo, Path(scratch))
    formal_slots = [slot | {"termination": "NOT_RUN"} for slot in matrix(manifest["orders"])]
    readiness = ("P1_PREFLIGHT_COMPLETE" if stress["e3h_gate_order_matches"] == 12
                 and stress["over_context_budget"] == 0 and dry["first_order_gate_passed"]
                 else "P1_PREFLIGHT_BLOCKED")
    metrics = {"protocol": manifest["protocol"], "manifest_digest": digest(manifest), "p1_authorized_sends": 0,
               "pressure": stress, "dry_run": dry, "readiness": readiness,
               "formal_slots": formal_slots, "formal_zero_execution": analyze(formal_slots),
               "verification": {"fault_recovery_and_monitor_rejection": "SEE_UNITTEST",
                                "formal_token_measurements": "NOT_RUN"}}
    write_json(output / "metrics.json", metrics)
    write_text(output / "preflight_report.md", render(manifest, metrics))
    return metrics

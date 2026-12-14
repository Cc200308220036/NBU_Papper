"""Full-denominator E5c continuation receipts and paired exploratory statistics."""
from collections import Counter
from itertools import product
from math import prod

from semantic_pallet_planner.evaluation.geometry_oracle import bounds
from semantic_pallet_planner.jev_select.ledger import read, write
from semantic_pallet_planner.jev_select.transport import strict_json, validate_transport
from semantic_pallet_planner.jev_select.tier_p.runner import NATURAL
from semantic_pallet_planner.jev_select.tier_p.wire import CAP

from e5c3_config import ARMS, M0, M3, M4, REMOTE, ORDERS, THIRD, continuation, matrix, need, slot

SUMMARY_FIELDS = ("placed_items", "placed_item_ratio", "placed_volume_ratio", "placed_mass_ratio",
                  "fixed_container_utilization", "envelope_utilization", "max_height_mm", "joint_token_peak", "cost_usd")


def read_usage(row):
    saved = row["transport"]
    if not saved or saved["http_status"] is None:
        return None
    try:
        payload = strict_json(validate_transport(saved))
    except (ValueError, TypeError):
        return None
    usage = payload.get("usage") if isinstance(payload, dict) else None
    if (isinstance(usage, dict) and set(usage) == {"input_tokens", "output_tokens"}
            and all(type(value) is int and value >= 0 for value in usage.values())):
        return usage
    return None


def request_stats(rows):
    observed = [usage for r in rows if (usage := read_usage(r)) is not None]
    reservations = sum(r["send_started"] for r in rows)
    http = Counter(str(r["transport"]["http_status"]) for r in rows
                   if r["transport"] and r["transport"]["http_status"] is not None)
    calls = sum(bool(r["transport"] and r["transport"]["network_attempted"] is True) for r in rows)
    return {"reservations": reservations, "transport_attempts": calls, "http_responses": sum(http.values()),
            "http_status": dict(http), "usage_count": len(observed),
            "latency_peak_s": max((r["transport"]["latency_s"] for r in rows if r["transport"]), default=None),
            "responses_over_30s": [{"job_id": r["job_id"], "attempt_id": r["attempt_id"],
                                    "latency_s": r["transport"]["latency_s"], "http": r["transport"]["http_status"]}
                                   for r in rows if r["transport"] and r["transport"]["http_status"] is not None
                                   and r["transport"]["latency_s"] > 30],
            "http_200_over_30s": sum(bool(r["transport"] and r["transport"]["http_status"] == 200
                                         and r["transport"]["latency_s"] > 30) for r in rows),
            "joint_token_peak": max((sum(u.values()) for u in observed), default=None),
            "input_token_peak": max((u["input_tokens"] for u in observed), default=None),
            "output_token_peak": max((u["output_tokens"] for u in observed), default=None),
            "observed_input_tokens_total": sum(u["input_tokens"] for u in observed) if observed else None,
            "unknown_sends": sum(r["state"] in {"SENDING", "UNKNOWN_SEND"} for r in rows),
            "cost_usd": "UNKNOWN" if calls or any(r["state"] in {"SENDING", "UNKNOWN_SEND"} for r in rows) else 0}


def slot_row(slot, task, checkpoint, requests, root, *, interrupted=False):
    events = [e for e in checkpoint["events"] if e.get("decision_id")]
    pending = checkpoint.get("pending_event")
    if pending and pending.get("decision_id"):
        events.append(pending)
    selected = [e for e in events if (e["selection"] or {}).get("status") in {"selected", "singleton"}]
    monitors = [e["monitor"] for e in selected if e["monitor"]]
    monitor_complete = len(monitors) == len(selected) and all(
        m["status"] in {"STABLE", "UNSTABLE", "UNASSESSABLE", "ERROR"}
        and (m.get("result") or {}).get("version") == "pct_stability_result_v2" for m in monitors)
    state = checkpoint["state"]
    placed, container = state["placed_items"], state["container"]
    volume = sum(prod(box["oriented_size_mm"]) for box in placed)
    faces = [bounds(box) for box in placed]
    envelope = prod(max(b[axis + 1] for b in faces) - min(b[axis] for b in faces)
                    for axis in (0, 2, 4)) if faces else None
    stop = checkpoint.get("reason") or "INTERRUPTED"
    if not interrupted:
        need(checkpoint["phase"] == "TERMINATED", "E5C3_SLOT_NOT_TERMINATED")
    if stop in NATURAL:
        need(monitor_complete, "E5C3_MONITOR_RECORD_MISSING")
    stats = request_stats(requests)
    choices = [e for e in events if e["route"] == "CHOICE_REQUIRED"]
    files = {p.stem: read(p) for p in (root / "wire").glob("*.json")}
    audited = set(files) == {e["decision_id"] for e in choices} and all(
        f["audit"]["checks"] and f["audit"]["joint_token_estimate"] <= CAP for f in files.values())
    if slot["arm"] in REMOTE and stop in NATURAL:
        need(audited and len(choices) == stats["http_responses"] == stats["usage_count"]
             and stats["http_status"].get("200", 0) == len(choices), "E5C3_WIRE_OR_PROVIDER_RECEIPT_MISSING")
    return slot | stats | {
        "status": "PARTIAL" if interrupted or stop not in NATURAL else "TERMINATED", "termination": stop,
        "placed_items": len(placed), "placed_item_ratio": len(placed) / slot["planned_items"],
        "placed_volume_ratio": volume / sum(prod(o["dimensions_mm"].values()) for o in task["items"]),
        "placed_mass_ratio": sum(o["mass_kg"] for o in placed) / sum(o["mass_kg"] for o in task["items"]),
        "fixed_container_utilization": volume / prod(container[k] for k in ("length_mm", "width_mm", "max_height_mm")),
        "envelope_utilization": volume / envelope if envelope else None,
        "max_height_mm": max((b[5] for b in faces), default=0), "monitor_complete": monitor_complete,
        "monitor_status_counts": dict(Counter(m["status"] for m in monitors)), "wire_audited": audited if slot["arm"] in REMOTE else None,
        "injected_steps": sum(bool(f["audit"]["text_card_ids"]) for f in files.values()),
        "compact_bytes_peak": max((f["audit"]["bytes"] for f in files.values()), default=None),
        "joint_estimate_peak": max((f["audit"]["joint_token_estimate"] for f in files.values()), default=None),
        "posterior": posterior_counts(root, requests) if slot["arm"] == M4 else None,
        "decision_error": next((e["selection"]["error_code"] for e in reversed(events)
                                if e["selection"] and e["selection"].get("error_code")), None),
        "latency_s": sum(r["transport"]["latency_s"] for r in requests if r["transport"]),
    }


def posterior_counts(root, requests):
    selected_ids = {r["decision_id"] for r in requests if (r.get("selection") or {}).get("status") == "selected"}
    audits = [read(root / "posterior" / f"{did}.json") for did in sorted(selected_ids)]
    high = [audit for audit in audits if audit["confidence"] >= .35]
    return {"changed": sum(not a["preserved"] for a in audits), "choice_denominator": len(audits),
            "p35_preserved": sum(a["preserved"] for a in high), "p35_denominator": len(high),
            "retrieval_hit_steps": sum(bool(a["hits"]) for a in audits)}


def comparison(rows, other):
    index = {(r["component"], r["arm"]): r for r in rows}
    pairs = {}
    new_stops = Counter()
    for cid in ORDERS:
        a, b = index[cid, M4], index[cid, other]
        pairs[cid] = a["placed_items"] - b["placed_items"] if (
            a["status"] == b["status"] == "TERMINATED") else None
        if a["termination"] == "NOT_RUN" or b["termination"] == "NOT_RUN":
            continue
        for reason, name in (("PREDICTED_STATIC_INSTABILITY", "predicted_instability"),
                             ("STABILITY_UNASSESSABLE", "unassessable")):
            new_stops[name] += a["termination"] == reason and b["termination"] != reason
        new_stops["technical_stops"] += a["termination"] not in NATURAL and b["termination"] in NATURAL
    vals = [d for d in pairs.values() if d is not None]
    comparison_counts = {"delta_by_order": pairs, "pairs": len(vals), "new_stop_counts_on_observed_pairs": dict(new_stops)}
    if len(vals) != len(ORDERS):
        return comparison_counts | {"net": "NOT_RUN", "one_sided_exact_p": "NOT_RUN"}
    net = sum(vals)
    trials = [sum(d * s for d, s in zip(vals, signs)) for signs in product((1, -1), repeat=len(vals))]
    return comparison_counts | {"net": net, "wins": sum(d > 0 for d in vals),
                                "one_sided_exact_p": sum(t >= net for t in trials) / len(trials)}


def stop_counts(rows, arm):
    terminations = [row["termination"] for row in rows if row["arm"] == arm]
    return {"predicted_instability": terminations.count("PREDICTED_STATIC_INSTABILITY"),
            "unassessable": terminations.count("STABILITY_UNASSESSABLE"),
            "technical_stops": sum(reason not in NATURAL | {"NOT_RUN"} for reason in terminations),
            "not_run": terminations.count("NOT_RUN"), "planned_orders": len(ORDERS)}


def missing(slot, stop="NOT_RUN"):
    status = "NOT_RUN" if stop == "NOT_RUN" else "PARTIAL"
    return slot | dict.fromkeys(SUMMARY_FIELDS, status) | {"status": status, "termination": stop}


def view(rows):
    comparisons = {arm: comparison(rows, arm) for arm in ARMS if arm != M4}
    checks = {arm: evaluate_admission(comparisons[arm]) for arm in (M0, M3)}
    return {"rows": rows, "planned_slots": len(rows), "planned_items": sum(r["planned_items"] for r in rows),
            "observed_slots": sum(r["status"] != "NOT_RUN" for r in rows),
            "naturally_terminated_slots": sum(r["status"] == "TERMINATED" for r in rows),
            "stops_by_arm": {arm: stop_counts(rows, arm) for arm in ARMS}, "comparisons": comparisons,
            "admission_checks": checks, "research_admission": "NOT_ESTABLISHED"}


def evaluate_admission(pair):
    complete = pair["pairs"] == len(ORDERS)
    return {"wins_at_least_two": pair["wins"] >= 2 if complete else "NOT_RUN",
            "net_positive": pair["net"] > 0 if complete else "NOT_RUN",
            "significantly_positive": pair["net"] > 0 and pair["one_sided_exact_p"] <= .05 if complete else "NOT_RUN",
            "zero_new_stops": False if any(pair["new_stop_counts_on_observed_pairs"].values())
            else True if complete else "NOT_RUN"}


def report(archive, new_rows, requests, receipt):
    index = {r["id"]: r for r in archive["rows"] + new_rows}
    original = [index.get(s["id"], missing(s)) for s in matrix()]
    fresh = {slot(s["component"], s["arm"])["id"]: index.get(s["id"], missing(s))
             for s in continuation() if s["id"].endswith("_FRESH")}
    paired = [fresh.get(r["id"], r) for r in original]
    keys = ("changed", "choice_denominator", "p35_preserved", "p35_denominator", "retrieval_hit_steps")
    posterior = {key: sum(r["posterior"][key] for r in original if r.get("posterior")) for key in keys}
    batches = {name: request_stats(info["requests"]) for name, info in archive["archives"].items()}
    all_requests = archive["requests"] + requests
    return {"evidence": "EXPOSED_EXPLORATION", "execution": receipt,
            "batches": batches | {"E5c3": request_stats(requests)},
            "combined_requests": request_stats(all_requests),
            "long_order_all_batches": request_stats([r for r in all_requests if f"_{THIRD}__" in r["job_id"]]),
            "long_order_e5c3": request_stats([r for r in requests if f"_{THIRD}__" in r["job_id"]]),
            "conservative_original_matrix": view(original), "fresh_pairing": view(paired),
            "fresh_retests": fresh, "historical_technical_stops_retained": {key: index[key] for key in fresh},
            "new_execution_order": continuation(), "m4": posterior}


def display(value):
    return f"{value:.4f}" if isinstance(value, float) else str(value) if value is not None else "NA"


def render_view(name, result):
    lines = [f"## {name}", "", f"自然终止 {result['naturally_terminated_slots']}/{result['planned_slots']} 槽，"
             f"已运行 {result['observed_slots']}/{result['planned_slots']} 槽，计划分母 {result['planned_items']} 件。",
             "", "| 订单 | 运行槽 | 件数 | 件数比 | 体积比 | 质量比 | 固定容器利用率 | 包络利用率 | 垛高 mm | 监测计数 | 终止 |",
             "|---|---|---:|---:|---:|---:|---:|---:|---:|---|---|"]
    for row in result["rows"]:
        values = " | ".join(display(row[k]) for k in SUMMARY_FIELDS[1:7])
        monitor = row.get("monitor_status_counts")
        monitor_text = "，".join(f"{status}×{n}" for status, n in monitor.items()) if monitor else row["status"]
        stop = row.get("technical_stop") or row["termination"]
        lines.append(f"| {row['component']} | {row['id']} | {row['placed_items']}/{row['planned_items']} | "
                     f"{values} | {monitor_text} | {stop} |")
    lines.extend(["", "| M4 对照 | 完整配对 | 逐单件数差 | 净增 | 单侧精确 p |",
                  "|---|---:|---|---:|---:|"])
    for arm, c in result["comparisons"].items():
        differences = "，".join(f"{cid} {display(val) if val is not None else 'NOT_RUN'}"
                              for cid, val in c["delta_by_order"].items())
        lines.append(f"| {arm} | {c['pairs']}/3 | {differences} | {c['net']} | {c['one_sided_exact_p']} |")
    for arm, checks in result["admission_checks"].items():
        outcomes = "，".join(f"{name} {value}" for name, value in zip(
            ("至少两单胜出", "净增为正", "显著为正", "无新增停止"), checks.values(), strict=True))
        lines.append(f"- M4 对 {arm}，{outcomes}。")
    return lines + [""]


def save_report(root, metrics):
    write(root / "metrics.json", metrics)
    ex, m4 = metrics["execution"], metrics["m4"]
    started = "，".join(r["job_id"] for r in ex["slots"]) or "无"
    last = ex["slots"][-1]["job_id"] if ex["slots"] else "无"
    lines = ["# E5c-final 长单收官", "", "**EXPOSED_EXPLORATION**。三个已暴露开发订单。", "",
             f"执行状态 **{ex['stop']}**，退出 {ex['exit_code']}，用时 {ex['wall_s']:.2f} 秒。"
             f"最后启动槽 {last}。", f"实际启动顺序 {started}。", "",
             f"NBU 单测退出 {ex['unit_exit']}，命令 `{ex['unit_command']}`。",
             f"独立实资产合成干跑退出 {ex['dry_exit']}，命令 `{ex['dry_command']}`。",
             f"实跑命令 `{ex['command']}`。", "",
             "| 账本 | 预留 | 确认传输尝试 | HTTP 状态计数 | 发送不明 | 总 Token 实测峰值 | 费用 USD |",
             "|---|---:|---:|---|---:|---:|---|"]
    datasets = list(zip(("原批 E5c", "续批 E5c2", "本批 E5c3"), metrics["batches"].values()))
    datasets += [("三批合计", metrics["combined_requests"]),
                 ("33 件长单三批合计", metrics["long_order_all_batches"]),
                 ("33 件长单本批", metrics["long_order_e5c3"])]
    for name, r in datasets:
        http = "，".join(f"{code}×{count}" for code, count in sorted(r["http_status"].items())) or "无"
        lines.append(f"| {name} | {r['reservations']} | {r['transport_attempts']} | {http} | "
                     f"{r['unknown_sends']} | {display(r['joint_token_peak'])} | {r['cost_usd']} |")
    lines += resilience(ex, metrics["batches"]["E5c3"])
    lines.extend(["", f"M4 改选 {m4['changed']}/{m4['choice_denominator']}，p≥0.35 保留 "
                  f"{m4['p35_preserved']}/{m4['p35_denominator']}。分母为落盘有效后验，单候选自动执行单列。",
                  "", "历史 A000043（00102102 M3，3/24 件）及 A000020（00103924 M0，9/33 件）均为 UNKNOWN_SEND。"
                  "保守口径保留失败原槽，FRESH 口径使用第 0 步开始的独立槽结果。两条历史前缀在各自归档持续可审计。", ""])
    lines += render_view("保守原矩阵", metrics["conservative_original_matrix"])
    lines += render_view("独立 FRESH 配对口径", metrics["fresh_pairing"])
    recommendation = ("建议在 Dev-Bot 与 QA-Bot 独立复核通过后，由 Owner 决定是否启动零调用 P1.5 引擎接入。"
                      if ex["exit_code"] == 0 and ex["audit_ok"] and metrics["fresh_pairing"]["naturally_terminated_slots"] == 15
                      else "建议暂缓零调用 P1.5 引擎接入，先复核当前的批次停止或完整性问题。")
    lines += ["研究准入 **NOT_ESTABLISHED**。三配对单侧精确符号翻转最低 p=0.125，双侧最低 0.25。"
              "包装承载属性为合成参数，可满足性 UNKNOWN，监测量描述预测静态失稳。", "",
              recommendation, "", "预检与验证范围见 preflight.json，批次配置见 batch.json，"
              "脱敏响应见 requests/requests.json，逐槽选后证据见 checkpoint.json，"
              "旧目录 SHA-256、账本身份与新请求交叉检查见 ledger_check.json，"
              "故障计数见 execution.json。正式 Tier-P 12 单接触为零，P1.5 尚未启动。", ""]
    (root / "summary.md").write_text("\n".join(lines), encoding="utf-8")


def resilience(ex, stats):
    late = stats["responses_over_30s"]
    peak = display(stats["latency_peak_s"])
    evidence = ("已观察到 30 秒后收到 HTTP 回执" if late else "本批未观察到超过 30 秒仍收到 HTTP 回执")
    failures = [s for s in ex["slots"] if s.get("technical_stop")]
    continued = any(s.get("technical_stop") for s in ex["slots"][:-1])
    return ["", f"本批应用 90.0 秒 HTTP I/O 超时，最长传输用时 {peak} 秒。{evidence}，"
            f"其中 HTTP 200 共 {stats['http_200_over_30s']} 笔，超过 30 秒的全部 HTTP 回执共 {len(late)} 笔。",
            f"实跑技术停槽 {len(failures)} 个，故障后跨槽继续 {'已观察' if continued else '未观察'}。"
            "合成验证提供故障隔离、连续全局停批与禁止重发的工程证据。"]

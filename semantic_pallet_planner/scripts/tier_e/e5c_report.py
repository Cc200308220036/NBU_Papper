"""Full-denominator E5c receipts and paired exploratory statistics."""
from collections import Counter
from itertools import product
from math import prod

from semantic_pallet_planner.evaluation.geometry_oracle import bounds
from semantic_pallet_planner.jev_select.ledger import read, write
from semantic_pallet_planner.jev_select.transport import strict_json, validate_transport
from semantic_pallet_planner.jev_select.tier_p.runner import NATURAL
from semantic_pallet_planner.jev_select.tier_p.wire import CAP

from e5c_config import ARMS, FIRST, M0, M3, M4, REMOTE, ORDERS, matrix, need

SUMMARY_FIELDS = ("placed_items", "placed_item_ratio", "placed_volume_ratio", "placed_mass_ratio",
                  "fixed_container_utilization", "envelope_utilization", "max_height_mm", "joint_token_peak", "cost_usd")


def read_usage(row):
    saved = row["transport"]
    if not saved or saved["http_status"] != 200:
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
            "joint_token_peak": max((sum(u.values()) for u in observed), default=None),
            "input_token_peak": max((u["input_tokens"] for u in observed), default=None),
            "output_token_peak": max((u["output_tokens"] for u in observed), default=None),
            "observed_input_tokens_total": sum(u["input_tokens"] for u in observed) if observed else None,
            "unknown_sends": sum(r["state"] in {"SENDING", "UNKNOWN_SEND"} for r in rows),
            "cost_usd": "UNKNOWN" if reservations else 0}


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
        need(checkpoint["phase"] == "TERMINATED" and monitor_complete, "E5C_MONITOR_RECORD_MISSING")
    stats = request_stats(requests)
    choices = [e for e in events if e["route"] == "CHOICE_REQUIRED"]
    files = {p.stem: read(p) for p in (root / "wire").glob("*.json")}
    audited = set(files) == {e["decision_id"] for e in choices} and all(
        f["audit"]["checks"] and f["audit"]["joint_token_estimate"] <= CAP for f in files.values())
    if slot["arm"] in REMOTE and stop in NATURAL:
        need(audited and len(choices) == stats["http_responses"] == stats["usage_count"]
             and stats["http_status"].get("200", 0) == len(choices), "E5C_WIRE_OR_PROVIDER_RECEIPT_MISSING")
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


def first_gate(rows):
    first = {r["arm"]: r for r in rows if r["component"] == FIRST}
    return all(
        arm in first and first[arm]["termination"] in NATURAL and first[arm]["monitor_complete"]
        and first[arm]["wire_audited"] and first[arm]["unknown_sends"] == 0
        and 0 < first[arm]["http_status"].get("200", 0) == first[arm]["http_responses"]
        == first[arm]["reservations"] == first[arm]["usage_count"]
        and first[arm]["joint_token_peak"] <= CAP for arm in REMOTE
    )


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


def save_report(root, rows, requests, *, status, stop, test_exit=0, live_exit=None):
    by_id = {row["id"]: row for row in rows}
    full = [by_id.get(s["id"], s | dict.fromkeys(SUMMARY_FIELDS, "NOT_RUN")
                      | {"status": "NOT_RUN", "termination": "NOT_RUN"}) for s in matrix()]
    first_ids = {s["id"] for s in matrix() if s["component"] == FIRST}
    comparisons = {arm: comparison(full, arm) for arm in ARMS if arm != M4}
    measured = [row["posterior"] for row in full if row.get("posterior")]
    totals = {k: sum(p[k] for p in measured) for k in ("changed", "choice_denominator", "p35_preserved", "p35_denominator")}
    totals["changed_rate"] = totals["changed"] / totals["choice_denominator"] if totals["choice_denominator"] else None
    totals["p35_retention"] = totals["p35_preserved"] / totals["p35_denominator"] if totals["p35_denominator"] else None
    gate = ("PASSED_RELEASED" if (root / "first_gate.json").is_file() else
            "CHECKS_PASSED_WITHOUT_RELEASE" if first_gate(rows) else "NOT_RUN" if not rows else "NOT_RELEASED")
    admission = {a: {"two_bands_won": comparisons[a]["wins"] >= 2,
                     "statistically_positive": comparisons[a]["net"] > 0 and comparisons[a]["one_sided_exact_p"] <= .05,
                     "zero_new_stops": not any(comparisons[a]["new_stop_counts_on_observed_pairs"].values())}
                 if comparisons[a]["pairs"] == 3 else "NOT_RUN" for a in (M0, M3)}
    report = {"evidence": "EXPOSED_EXPLORATION", "status": status, "stop": stop, "preflight_exit": test_exit,
              "live_exit": live_exit, "first_gate": gate, "rows": full, "admission_checks": admission,
              "first_order_requests": request_stats([r for r in requests if r["job_id"] in first_ids]),
              "requests": request_stats(requests), "comparisons": comparisons, "m4": totals,
              "stops_by_arm": {a: stop_counts(full, a) for a in ARMS}, "planned_rows": len(full),
              "research_admission": "NOT_ESTABLISHED"}
    write(root / "metrics.json", report)
    (root / "summary.md").write_text(render(report), encoding="utf-8")


def render(report):
    lines = ["# E5c Pool-2 Fast-Fail", "", "**EXPOSED_EXPLORATION**。三份已暴露订单，各五臂各一次。",
             "", f"状态 **{report['status']}** · 停止原因 **{report['stop']}** · 首单闸门 **{report['first_gate']}**。",
             f"零调用预检退出 {report['preflight_exit']}，实跑退出 {report['live_exit']}。",
             "", "| 阶段 | 预留 | 传输尝试 | 有 HTTP 回执 | 发送不明 | 实测总 Token 峰值 | 费用 USD |",
             "|---|---:|---:|---:|---:|---:|---|"]
    for name, key in [("首单", "first_order_requests"), ("全批", "requests")]:
        r = report[key]
        lines.append(f"| {name} | {r['reservations']} | {r['transport_attempts']} | {r['http_responses']} | "
                     f"{r['unknown_sends']} | {r['joint_token_peak']} | {r['cost_usd']} |")
    lines += ["", "| 订单 | 臂 | 件数 | 件数比 | 体积比 | 质量比 | 固定容器利用率 | 包络利用率 | 垛高 mm | 终止 |",
              "|---|---|---:|---:|---:|---:|---:|---:|---:|---|"]
    for r in report["rows"]:
        vals = [r[k] for k in SUMMARY_FIELDS[1:7]]
        display = " | ".join(f"{x:.4f}" if isinstance(x, float) else str(x) for x in vals)
        lines.append(f"| {r['component']} | {r['arm']} | {r['placed_items']}/{r['planned_items']} | "
                     f"{display} | {r['termination']} |")
    m4 = report["m4"]
    lines += ["", f"M4 改选 {m4['changed']}/{m4['choice_denominator']}。p≥0.35 保留 "
              f"{m4['p35_preserved']}/{m4['p35_denominator']}。分母来自已落盘有效后验选择，单候选不计。",
              "", "| M4 对照 | 完整配对 | 逐单差 | 净增件数 | 单侧精确 p |", "|---|---:|---|---:|---:|"]
    for arm, paired in report["comparisons"].items():
        lines.append(f"| {arm} | {paired['pairs']}/3 | {list(paired['delta_by_order'].values())} | "
                     f"{paired['net']} | {paired['one_sided_exact_p']} |")
    lines += ["", "准入参考要求 M4 相对 M0 与 M3 各至少赢 2/3 档、净增显著为正，且无新增预测失稳、"
              "不可评价或技术停单。三配对单侧精确符号翻转 p 最小为 0.125，双侧最小为 0.25。"
              "本批无法在 0.05 水平建立显著增益。",
              "", "逐臂停止计数、HTTP 明细与预测/不可评价边界见 metrics.json 和各槽 checkpoint.json。"
              "请求正文及闸门检查见各槽 wire/，脱敏响应和预算预留见 requests/requests.json。",
              "", "实跑命令、零调用预检命令和授权边界见 exp_card.md，执行收据见 preflight.json 与 execution.json。"
              "本批在技术停批或矩阵自然完成后结束，后续独立 QA 由原话题安排。"]
    return "\n".join(lines) + "\n"

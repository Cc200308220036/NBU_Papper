"""Offline byte and context-budget audit of two optional public choice encodings."""
from __future__ import annotations

import argparse
from decimal import Decimal, ROUND_CEILING
from http.client import HTTPMessage
from io import BytesIO
import json
import mmap
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

from . import dataset_packaging, episode, packaging_remote
from . import packaging_tier_e_e3m_m4_closed_loop as closed
from . import packaging_tier_e_request_view as view
from . import transport
from .contracts import canonical, digest

diag, pool, holdout = closed.diag, closed.pool, closed.holdout
probe, memory, step = closed.probe, closed.memory, closed.step
require, read = closed.require, closed.read
BASE = "9e46452ed3ba12fd58dd80b618c079d2a5940ad1"
OUTPUT = diag.OUTPUTS / "EXP_TIER_E_20261211_E3N_COMPACT_REQUEST_AND_4XX_AUDIT"
DEFAULT = "native"
CONTEXT_TARGET = 24000
TOKEN_FACTOR_MARGIN = Decimal("1.10")
FAILURE = "E3M_R02__M4_StratumProj_SameObj_D0004"


def size(value):
    return len(canonical(value).encode("utf-8"))


def byte_fields(body, measure=size):
    question = body["questions"]["next_action"]
    criteria = question["criteria"]
    return {
        "request": measure(body), "criteria": measure(criteria), "state": measure(body["state"]),
        "load_changes": sum(measure(row["load_changes"]) for row in criteria.values()),
        "support_fractions": sum(measure(row["features"]["support_fractions"]) for row in criteria.values()),
        "criteria_key_and_other_overhead": measure(criteria) - sum(
            measure(row["load_changes"]) + measure(row["features"]["support_fractions"]) for row in criteria.values()
        ),
    }


def pool_order(corpus, entry, allowed):
    cid, key = entry["component_id"], entry["representative_raw_key"]
    require(cid in allowed and key == cid, "ORDER_NOT_ON_DEVELOPMENT_ALLOWLIST")
    marker = f'"{key}": {{"item_sequence":'.encode()
    with corpus.open("rb") as stream, mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ) as data:
        start = data.find(marker)
        require(start >= 0 and data.find(marker, start + len(marker)) == -1, "AMBIGUOUS_DEVELOPMENT_ORDER")
        following = pool.KEY_PREFIX.search(data, start + len(marker))
        end = following.start() if following else len(data)
        payload, _ = json.JSONDecoder().raw_decode(data[start + len(key) + 4:end].decode("utf-8"))
    require(digest(payload) == entry["representative_order_digest"], "FROZEN_DEVELOPMENT_ORDER_CHANGED")
    return payload


def source_inputs(repo):
    components, formal, development, history = pool.split_metadata(repo)
    for rel, sha in pool.SEALED_INPUTS.items():
        require(holdout.file_sha(repo / rel) == sha, "E3H_SOURCE_RECEIPT_CHANGED")
    dev = read(repo / pool.POOL2)
    ids = [entry["component_id"] for entry in dev["orders"]]
    require(dev["pool"] == holdout.DEVELOPMENT and ids == development and len(ids) == 12
            and set(dev["recorded_exposure_and_test_component_ids"]) == history,
            "REGISTERED_POOL2_CHANGED")
    holdout.assert_isolation(formal, ids, history)
    archive = read(repo / pool.ARCHIVE)
    library = memory.build_default_tier_e_library(repo)
    gate = diag.retrieval_config(.86) | {"max_upper_geometry_advantage": 0.0}
    require(library["library_digest"] == archive["library_digest"] and gate == archive["gate_config"],
            "GATE_OR_LIBRARY_DRIFT")
    history_aliases = {alias for cid in history for alias in components[cid].identities}
    require(all(card["private_provenance"]["original_order"] in history_aliases
                for card in memory._select_library_cards(library, "fs_only")[0]), "NONHISTORICAL_FS_CARD")
    return components, dev, archive, library, gate


def source_tags(components, cid):
    aliases = set(components[cid].identities) | {cid}
    return aliases | {f"SG_{alias}" for alias in aliases} | {f"BEDBPP_COMPONENT_{cid}"}


def audit_views(body, *, library, gate, tags, answer=None, canary=False):
    """Use the same exact local context for M4, independently of either wire representation."""
    criteria = body["questions"]["next_action"]["criteria"]
    ctx = {"request_body": body, "criteria": criteria, "model_state": body["state"]}
    plan = {"library": library, "frozen": {"gate": gate}, "tags": tags}
    if canary:
        aligned = memory.add_public_floor_fit_relations(
            probe.enrich_public_criteria_with_2d_floor_features(body["state"], criteria)
        )
        first = next((label for label in aligned if aligned[label]["features"].get("is_floor_fit_dominated")), None)
        if first is None:
            first = next(iter(criteria))
        answer = {"choice": first, "probabilities": {label: float(label == first) for label in criteria}}
    if answer is None:
        query = memory.query_from_online_public(body["state"], criteria, route="CHOICE_REQUIRED")
        _, receipt = memory.retrieve_experience(query, library, gate, excluded_sources=tags, public_criteria=criteria)
        original = {"gate_outcome": receipt["gate_outcome"], "gate_hit": receipt["injection_nonempty"],
                    "gate_cards": receipt["selected_card_ids"], "projection": "NO_ARCHIVED_PROBABILITIES"}
    else:
        chosen, original = closed.choose_after_response(
            ctx, plan, closed.M4, answer["choice"], answer["probabilities"],
        )
        original = original | {"original": answer["choice"], "selected": chosen}
    wire_bytes = {DEFAULT: byte_fields(body)}
    for mode in view.MODES:
        wire = view.request_view(body, mode)
        wire_criteria = wire["questions"]["next_action"]["criteria"]
        require(tuple(wire_criteria) == tuple(criteria) and wire["state"]["memories"] == [],
                "PUBLIC_ORDER_OR_MEMORY_CHANGED")
        require(all(all(value == wire_criteria[label][key]
                        for key, value in row.items() if key in ("pick_object", "pose", "oriented_size_mm"))
                    for label, row in criteria.items()), "PHYSICAL_ACTION_CHANGED")
        audit = probe.audit_request_body_zero_leakage(
            wire, expected_criteria_labels=list(criteria), reference_no_memory_body=wire,
            max_request_bytes=max(120000, size(wire)),
        )
        require(audit["passed"], "COMPACT_BODY_LEAKAGE")
        probe.assert_desensitized_artifact(wire)
        if answer is not None:
            label, receipt = closed.choose_after_response(ctx, plan, closed.M4, answer["choice"], answer["probabilities"])
            require(label == original["selected"] and all(original[key] == val for key, val in receipt.items()),
                    "M4_LOCAL_PROJECTION_DRIFT")
        else:
            _, repeated = memory.retrieve_experience(query, library, gate, excluded_sources=tags, public_criteria=criteria)
            require(receipt == repeated, "FULL_PRECISION_GATE_DRIFT")
        wire_bytes[mode] = byte_fields(wire)
    return {"candidates": len(criteria), "by_mode": wire_bytes, "gate": original,
            "gate_and_projection_exact_context_match": True, "probability_source": (
                "synthetic_public_canary" if canary else "historical_M0" if answer else "not_available"
            )}


def archive_audit(repo, components, library, gate):
    raw = repo / closed.LIVE / "raw"
    requests = sorted(raw.glob("*.request.json"))
    require(len(requests) == 19 and len(list(raw.glob("*.response.json"))) == 19, "E3M_ARCHIVE_DENOMINATOR_CHANGED")
    archived = []
    for path in requests:
        name = path.name.removesuffix(".request.json")
        req, resp = read(path), read(raw / f"{name}.response.json")
        body = req["request_body"]
        for record in (req, resp):
            probe.assert_desensitized_artifact(record)
            require(record["slot_id"] == name and record["task_id"] == closed.TASK
                    and record["request_body_sha256"] == digest(body), "E3M_SLOT_NOT_AUTHORIZED")
        require(req["request_body_utf8_bytes"] == size(body) and resp["network_attempted"] is True,
                "ARCHIVED_WIRE_ACCOUNTING_CHANGED")
        require(resp["http_status"] in (200, 400) and (resp["http_status"] == 400) == (name == FAILURE),
                "ARCHIVED_STOP_STATUS_CHANGED")
        if resp["http_status"] == 200:
            require(resp["served_model"] == probe.DEFAULT_MODEL and resp["parse_status"] == "selected",
                    "E3M_HISTORICAL_MODEL_CHANGED")
        answer = resp["raw_response_json"]["answers"]["next_action"] if resp["raw_response_json"] else None
        audit = audit_views(body, library=library, gate=gate, tags=source_tags(components, closed.DEV), answer=answer)
        row = {"decision": name, "status": resp["http_status"], "request_digest": digest(body),
               "input_tokens_observed": (resp["usage"] or {}).get("input_tokens"), **audit}
        if name == FAILURE:
            row["display_json_bytes"] = byte_fields(body, lambda value: len(json.dumps(value).encode("utf-8")))
        archived.append(row)
    return archived


def development_audit(repo, components, dev, archive, library, gate):
    expected = {row["component_id"]: row for row in archive["development_orders"]}
    allowed = {row["component_id"] for row in dev["orders"]}
    require(expected.keys() == allowed, "E3H_ORDER_SET_CHANGED")
    spec = dataset_packaging.packaging_spec()
    config = read(repo / "semantic_pallet_dataset_v1/configs/mvd_v0.1.json")
    weights = read(repo / "semantic_pallet_dataset_v1/statistics/dataset_summary.json")["weight_class_thresholds_kg"]
    normalizer = holdout.load_normalizer(repo)
    output = []
    for entry in dev["orders"]:
        cid = entry["component_id"]
        raw = pool_order(repo / holdout.RAW, entry, allowed)
        task = holdout.development_task(entry, raw, spec, config, weights, normalizer)
        runtime = packaging_remote.load_remote_config(data_identity=digest(dev), task_digest=digest(task), enabled=True)
        require(runtime["per_object_top_k"] == 16 and runtime["display_order_seed"] == probe.DEFAULT_DISPLAY_ORDER_SEED,
                "E3H_CANDIDATE_OR_ORDER_CHANGED")
        run = episode.run_episode(task, diag.LocalSelector(holdout.LOCAL_METHOD), runtime, job_id=task["task_id"],
                                  method="jev_no_memory")
        reference = expected[cid]
        events = [event for event in run["events"] if event.get("decision_id")]
        require(len(events) == len(reference["steps"]) and digest(task) == reference["task_digest"]
                and run["checkpoint"]["reason"] == reference["termination"], "E3H_REPLAY_DRIFT", cid)
        rows = []
        for event, old in zip(events, reference["steps"]):
            ctx = event["context"]
            require(event["decision_id"] == old["decision_id"] and event["route"] == old["route"],
                    "E3H_DECISION_OR_ROUTE_CHANGED")
            hashes = {"state_digest": digest(event["before"]), "pool_digest": event["bundle"]["selectable_digest"],
                      "display_mapping_digest": digest(ctx["display_mapping"])}
            require(all(old[key] == value for key, value in hashes.items()), "E3H_PUBLIC_CONTEXT_DRIFT")
            row = {"decision": event["decision_id"], "route": event["route"],
                   "placed": event["before"]["placed_count"], **hashes}
            if event["route"] == "CHOICE_REQUIRED":
                audit = audit_views(ctx["request_body"], library=library, gate=gate,
                                    tags=source_tags(components, cid), canary=True)
                require(audit["gate"]["gate_hit"] == old["gate_hit"] and audit["gate"]["gate_cards"] == old["cards"],
                        "E3H_GATE_DRIFT")
                row.update(audit)
            rows.append(row)
        output.append({"component": cid, "planned": entry["items"], "termination": reference["termination"],
                       "steps": rows})
    require(sum(len(row["steps"]) for row in output) == 145 and
            sum("by_mode" in row for order in output for row in order["steps"]) == 134,
            "E3H_REPLAY_DENOMINATOR_CHANGED")
    return output

def verify_error_capture():
    """Exercise the real HTTPError handler and Tier-E raw receipt parser with local doubles."""
    cfg = packaging_remote.load_remote_config(data_identity="0" * 64, task_digest="0" * 64)
    fake_credential = "only" + "-synthetic-value"
    path_echo = "/" + "Users/example/private"
    request = {"model": probe.DEFAULT_MODEL, "state": {}, "questions": {}}
    tests = (
        (400, {"error": {"code": "context_length_exceeded",
                         "message": f"Context length exceeds the limit. Bearer {fake_credential} {path_echo}",
                         "input_tokens": 41000}, "authorization": fake_credential}),
        (429, {"error": {"code": "rate_limit_exceeded",
                         "message": f"Too many requests. {fake_credential} {path_echo} " + "X" * 3000}}),
        (503, {"error": {"code": "service_unavailable", "message": "Service unavailable"}}),
    )
    records = {}
    for status, content in tests:
        raw = canonical(content).encode()
        error = HTTPError("https://example.invalid", status, "synthetic", HTTPMessage(), BytesIO(raw))
        with patch.object(transport, "credential", return_value=fake_credential), patch.object(
            transport.urllib.request, "build_opener",
        ) as opener:
            opener.return_value.open.side_effect = error
            response = transport.JevTransport(cfg, capture_http_error_body=True).complete(request)
            require(opener.return_value.open.call_count == 1, "HTTP_ERROR_WAS_RETRIED")
        safe = transport.validate_transport(response)
        require(len(safe) <= transport.HTTP_ERROR_BODY_LIMIT and fake_credential.encode() not in safe
                and path_echo.encode() not in safe, "HTTP_ERROR_SECRET_OR_PATH_LEAK")
        parsed = probe.parse_choice_transport_outcome(response, criteria_labels=[], display_mapping={})
        probe.assert_desensitized_artifact(parsed)
        require(parsed["parse_status"] == "provider_failure" and parsed["http_status"] == status
                and parsed["http_error_body"]["truncated"] == (len(raw) > transport.HTTP_ERROR_BODY_LIMIT),
                "HTTP_ERROR_RECEIPT_CHANGED")
        records[str(status)] = {"retained_bytes": len(safe), "http_error_body": parsed["http_error_body"]}
    return records


def peaks(rows, factor):
    output = {}
    for mode in (DEFAULT, *view.MODES):
        biggest = max(rows, key=lambda row: row["by_mode"][mode]["request"])
        sizes = [row["by_mode"][mode]["request"] for row in rows]
        output[mode] = {"max_bytes": max(sizes), "peak_decision": biggest["decision"],
                        "max_estimated_tokens": estimate(max(sizes), factor),
                        "at_or_above_target": sum(estimate(value, factor) >= CONTEXT_TARGET for value in sizes)}
    return output


def estimate(byte_count, factor):
    return int((Decimal(byte_count) * factor).to_integral_value(rounding=ROUND_CEILING))


def run(repo):
    with step.offline() as guard:
        components, dev, e3h, library, gate = source_inputs(repo)
        archived = archive_audit(repo, components, library, gate)
        development = development_audit(repo, components, dev, e3h, library, gate)
        diagnostics = verify_error_capture()
    require(dict(guard) == {"credential_reads": 0, "network_attempts": 0}, "OFFLINE_GUARD_FAILED")
    calibrated = [row for row in archived if row["input_tokens_observed"] is not None]
    require(len(calibrated) == 18, "TOKEN_CALIBRATION_DENOMINATOR_CHANGED")
    def rate(row):
        return Decimal(row["input_tokens_observed"]) / Decimal(row["by_mode"][DEFAULT]["request"])
    max_row = max(calibrated, key=rate)
    observed_factor = rate(max_row)
    factor = observed_factor * TOKEN_FACTOR_MARGIN
    dev_wire = [step for row in development for step in row["steps"] if "by_mode" in step]
    for row in archived + dev_wire:
        for fields in row["by_mode"].values():
            fields["estimated_tokens_upper_heuristic"] = estimate(fields["request"], factor)
    metrics = {
        "base": BASE, "api_calls": 0, "offline_guard": dict(guard),
        "isolation": {"pool1_manifest_or_order_reads": 0, "pool1_replays": 0,
                      "development_components": [row["component"] for row in development]},
        "api_docs": {"url": step.MODEL_DOC, "per_question_context": "32k", "long_context": False},
        "calibration": {"observed_rows": len(calibrated), "peak_ratio_slot": max_row["decision"],
                        "max_native_tok_per_byte": str(observed_factor), "safety_multiplier": str(TOKEN_FACTOR_MARGIN),
                        "estimate_factor": str(factor), "target_tokens_exclusive": CONTEXT_TARGET},
        "archived": archived, "development": development, "http_error_capture": diagnostics,
        "peaks": {"E3m": peaks(archived, factor), "pool2": peaks(dev_wire, factor)},
        "deep_placed_peaks": peaks([row for row in dev_wire if 16 <= row["placed"] <= 22], factor),
        "development_counts": {"orders": len(development), "decisions": 145, "choice_requests": len(dev_wire)},
        "equivalence_counts": {"archived_real_probabilities": len(calibrated), "archive_failed_no_probabilities": 1,
                               "development_synthetic_canaries": len(dev_wire), "formats_checked": len(view.MODES)},
    }
    eligible = [mode for mode in view.MODES if not any(panel[mode]["at_or_above_target"]
                                                       for panel in metrics["peaks"].values())]
    metrics["recommendation"] = eligible[0] if eligible else "NO_FORMAT_MEETS_24K"
    return metrics


def render(metrics):
    factor = metrics["calibration"]
    fail = next(row for row in metrics["archived"] if row["decision"] == FAILURE)
    a = fail["by_mode"][DEFAULT]
    formatted = fail["display_json_bytes"]
    lines = [
        "# E3n · 公开请求紧凑化与 HTTP 错误诊断", "",
        "0 模型调用、0 凭证读取、0 网络请求。只读 E3m 的 19 个请求，并按 E3h 原策略复现池 2 的 12 单。"
        "池 1 清单与订单未打开，正式池零枚举、零回放。",
        "",
        f"R02 M4 D0004 原请求 {a['request']:,} B，其中 criteria {a['criteria']:,} B。逐候选载荷变更"
        f"序列值合计 {a['load_changes']:,} B（{a['load_changes']/a['request']:.1%}），"
        f"支撑分数列表合计 {a['support_fractions']:,} B。统计按同一 UTF-8 canonical JSON，"
        "字段值聚合不含其重复键名与外层分隔符。每个祖先重复展示 6 个键和未经舍入的浮点数。",
        f"带空格的本地 JSON 复现此前报告的 criteria {formatted['criteria']:,} B、"
        f"载荷变更 {formatted['load_changes']:,} B、支撑分数 {formatted['support_fractions']:,} B。",
        "D0004 返回 HTTP 400，缺少服务端原错误正文和实际 Token 账单，超上下文属于与证据一致的解释。",
        "", "默认每问题 32k，本方案没有启用 Long Context。 "
        "[TypeSafe 模型文档](" + metrics["api_docs"]["url"] + ")",
        "", "| R02 M4 决策 | 原生 B | 祖先模式 B | 汇总模式 B | 实测输入 token | HTTP |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    for row in metrics["archived"]:
        if row["decision"].startswith("E3M_R02__M4_"):
            amounts = [row["by_mode"][mode]["request"] for mode in (DEFAULT, *view.MODES)]
            billed = row["input_tokens_observed"]
            observed = f"{billed:,}" if billed is not None else "—"
            lines.append(f"| {row['decision'].rsplit('_', 1)[-1]} | "
                         f"{amounts[0]:,} | {amounts[1]:,} | {amounts[2]:,} | {observed} | {row['status']} |")
    lines += [
        "",
        f"估算以 18 个原生成功请求的最大实测比率 {float(factor['max_native_tok_per_byte']):.6f} tok/B "
        f"上浮 10%，采用 {float(factor['estimate_factor']):.6f} tok/B 向上取整。"
        "这是离线保守代理量，紧凑编码的实际分词及服务端限制尚未实测。",
        "",
        "| 范围 | 格式 | 峰值 B | 估算峰值 token | ≥24k 步 | 峰值决策 |",
        "|---|---|---:|---:|---:|---|",
    ]
    panels = metrics["peaks"] | {"已放 16–22 件的开发池请求": metrics["deep_placed_peaks"]}
    for group, formats in panels.items():
        for mode, row in formats.items():
            lines.append(f"| {group} | {mode} | {row['max_bytes']:,} | {row['max_estimated_tokens']:,} | "
                         f"{row['at_or_above_target']} | `{row['peak_decision']}` |")
    lines += [
        "", "开发池 145 个决策步包含 134 个多候选请求。所有发送视图保留标签及顺序、原箱、坐标和朝向。"
        "祖先模式保留各祖先及增量、剩余载荷。汇总模式保留数量、最小剩余、最紧祖先和最大增量。"
        "关键剩余值向下舍入至 0.001 kg，增量向上舍入，同一状态的两臂共用相同序列化函数。",
        "Gate-1、Gate-2 与 M4 始终使用原始全精度本地状态。18 个成功归档与 134 个开发池合成分布"
        "在固定概率下逐路检验，两种格式均复现本地判定。失败请求没有 M4 回包可重放。"
        "本轮等价性只涉及固定概率下的本地决策，无法预判新线格式会怎样改变模型出分。",
        "",
        "HTTP 错误留存可显式启用。读取上限为 2,048 B 加 1 B 截断探针。"
        "归档仅保存识别出的服务错误码、诊断类别及少量数值，任意自由文本、凭证和本机路径均不持久化。"
        "HTTP 400/429/503 通过模拟；429 超长正文保留截断标记。历史默认关闭。",
        "",
    ]
    choice = metrics["recommendation"]
    if choice == "NO_FORMAT_MEETS_24K":
        lines.append("两档至少有一处归档或开发池状态超出 24k 估算门槛。建议暂缓 E3m 补齐实跑，"
                     "先继续在开发池核算最坏请求。不要将压测代理量作为供应商保证。")
    else:
        margin = CONTEXT_TARGET - max(panel[choice]["max_estimated_tokens"] for panel in metrics["peaks"].values())
        lines.append(f"推荐两臂共同冻结 `{choice}`。如获另行授权，另起目录对 00100555/D0002 做一组"
                     "同批 M0/M4 闭环，max_sends=24、max_retries=0，先验证紧凑协议可用。"
                     f"离线峰值距 24k 目标还有 {margin:,} token。"
                     "汇总表示在祖先较少时因固定字段开销可能更大。"
                     "线格式改变，应将这组配对单列，历史 E3m 第二组继续保留缺测。")
    lines += ["池 1 继续冻结。逐步字节、门控与投影摘要见 [metrics.json](metrics.json)。"]
    return "\n".join(lines) + "\n"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-root", type=Path, default=Path.cwd())
    parser.add_argument("--output", type=Path, default=OUTPUT)
    args = parser.parse_args(argv)
    repo = args.repo_root.resolve()
    output = (repo / args.output).resolve()
    if output.exists():
        parser.error("Choose a new output directory.")
    metrics = run(repo)
    output.mkdir(parents=True)
    probe._atomic_write_json(output / "metrics.json", metrics)
    probe._atomic_write_text(output / "diagnosis.md", render(metrics))
    print(canonical({"api_calls": 0, "offline_guard": metrics["offline_guard"],
                     "development_counts": metrics["development_counts"], "recommendation": metrics["recommendation"]}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

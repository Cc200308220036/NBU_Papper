"""Run the six authorized E5c-final slots once under an exclusive batch lock."""
import argparse
import ast
from datetime import datetime, timezone
from tempfile import TemporaryDirectory
from time import monotonic

from semantic_pallet_planner.jev_select import episode
from semantic_pallet_planner.jev_select.contracts import canonical, digest
from semantic_pallet_planner.jev_select.ledger import exclusive, read, write
from semantic_pallet_planner.jev_select.tier_e.datasets import file_sha256
from semantic_pallet_planner.jev_select.tier_p.runner import NATURAL, record_exact
from semantic_pallet_planner.jev_select.tier_p.wire import labels
from semantic_pallet_planner.jev_select.transport import credential, outcome, validate_transport, strict_json

from e5c3_archive import check_request_links, open_archive, unsigned, verify_attempts, verify_unchanged
from e5c3_config import (
    CREDENTIAL_FILE, DRY, HARD_CAP, LIVE, OLD_RESERVED, OUT, REMOTE, REPO, TEST, TIMEOUT, TOTAL_CAP,
    continuation, guard, need, prepare, source_identity,
)
from e5c3_control import AUTH, FINISHED, FinalLedger, FinalTransport, classify, request_control, safe_code
from e5c3_policy import LocalPolicy, RemotePolicy
from e5c3_report import missing, report, request_stats, save_report, slot_row


def slot_requests(ledger, identifier):
    return [r for r in ledger._load()["requests"] if r["job_id"] == identifier]


def run_slot(root, slot, task, config, cards, ledger, transport, *, check_wire=None):
    path = root / "checkpoint.json"
    source, arm = task["source_group_id"], slot["arm"]
    if arm in REMOTE:
        policy = RemotePolicy(config, slot, cards, source, ledger, transport, root, check_wire=check_wire)
    else:
        need(transport is None, "E5C3_LOCAL_HAS_TRANSPORT")
        policy = LocalPolicy(arm, config, cards, source, root)
    run = episode.run_episode(task, policy, config, job_id=slot["id"], method="jev_no_memory",
                              on_checkpoint=lambda cp: write(path, cp))
    rows = slot_requests(ledger, slot["id"])
    row = slot_row(slot, task, run["checkpoint"], rows, root)
    failures = [(r, classify(r)) for r in rows if classify(r)[1]]
    if failures:
        failed, (classification, reason) = failures[0]
        need(len(failures) == 1 and failed == rows[-1] and row["termination"] not in NATURAL,
             "E5C3_REQUEST_FAILURE_NOT_TERMINAL")
        row |= {"technical_stop": reason, "failure_category": classification, "failed_attempt": failed["attempt_id"]}
    elif row["termination"] not in NATURAL:
        row["technical_stop"] = row["decision_error"] or row["termination"]
    record_exact(root / "outcome.json", row)
    return row


def begin_slot(root, slot, ledger):
    path = root / slot["id"]
    need(not slot_requests(ledger, slot["id"]), "E5C3_SLOT_ALREADY_STARTED")
    path.mkdir(exist_ok=False)
    record_exact(path / "start.json", slot)
    write(root / "active_slot.json", slot)
    return path


def drive(root, tasks, cards, configs, ledger, factory, *, check_wire=None):
    for slot in continuation():
        stop, _ = request_control(ledger._load()["requests"])
        if stop:
            return stop
        identifier, cid = slot["id"], slot["component"]
        path = begin_slot(root, slot, ledger)
        print(f"Starting {identifier}", flush=True)
        ledger.active = identifier
        try:
            transport = factory(slot, configs[cid]) if slot["arm"] in REMOTE else None
            row = run_slot(path, slot, tasks[cid], configs[cid], cards, ledger, transport, check_wire=check_wire)
        finally:
            ledger.active = None
        print(f"{identifier} {row.get('technical_stop', row['termination'])} "
              f"{row['placed_items']}/{slot['planned_items']}", flush=True)
    return request_control(ledger._load()["requests"])[0] or FINISHED


def read_outcomes(root, tasks, ledger, stop):
    outputs = []
    for slot in continuation():
        path = root / slot["id"]
        if not (path / "start.json").is_file():
            continue
        if (path / "outcome.json").is_file():
            outputs.append(read(path / "outcome.json"))
        elif (path / "checkpoint.json").is_file():
            rows = slot_requests(ledger, slot["id"])
            row = slot_row(slot, tasks[slot["component"]], read(path / "checkpoint.json"), rows, path, interrupted=True)
            outputs.append(row | {"technical_stop": stop, "termination": stop})
        else:
            outputs.append(missing(slot, stop) | {"technical_stop": stop})
    return outputs


def verify_ledgers(root, archive, binding, ledger, rows, *, origin):
    requests = ledger._load()["requests"]
    verify_attempts(requests)
    old_keys = {(r["job_id"], r["decision_id"]) for r in archive["requests"]}
    new_keys = {(r["job_id"], r["decision_id"]) for r in requests}
    old_jobs = {r["id"] for r in archive["rows"]}
    reserved = sum(r["send_started"] for r in requests)
    need(not old_keys & new_keys and not old_jobs & {r["job_id"] for r in requests}
         and len(new_keys) == len(requests) <= HARD_CAP and OLD_RESERVED + reserved <= TOTAL_CAP
         and all(r["job_id"] in ledger.jobs for r in requests), "E5C3_LEDGER_BUDGET_OR_SCOPE")
    checked = []
    for index, row in enumerate(rows):
        slot = continuation()[index]
        path = root / slot["id"]
        need(all(row[k] == v for k, v in slot.items()), "E5C3_OUT_OF_ORDER_SLOT")
        checkpoint_path = path / "checkpoint.json"
        associated = slot_requests(ledger, slot["id"])
        if not checkpoint_path.is_file():
            need(not associated, "E5C3_REQUEST_WITHOUT_CHECKPOINT")
            continue
        cp = read(checkpoint_path)
        config = binding["configs"][slot["component"]]
        need(cp["record_digest"] == unsigned(cp) and cp["job_id"] == slot["id"]
             and cp["task_digest"] == binding["task_digests"][slot["component"]]
             and cp["config_digest"] == digest(config), "E5C3_CHECKPOINT_IDENTITY")
        check_request_links(path, cp, associated, origin=origin)
        need(sum(r.get("selection", {}).get("status") == "selected" for r in associated if r["selection"])
             + sum(classify(r)[1] is not None for r in associated) == len(associated),
             "E5C3_REQUEST_UNACCOUNTED")
        checked.append(slot["id"])
    need({r["job_id"] for r in requests} <= set(checked), "E5C3_REQUEST_WITHOUT_SLOT")
    return {"archives": {path: {"tree_sha256": info["sha"], "file_sha256": info["files"],
                               "ledger_digest": info["ledger_digest"], "directories": info["directories"],
                               "directory_tree_sha256": digest(info["directories"])}
                         for path, info in archive["archives"].items()},
            "carried_natural_slots": [r["id"] for r in archive["rows"] if r["termination"] in NATURAL],
            "historical_failed_prefixes": [{"job_id": r["job_id"], "attempt_id": r["attempt_id"],
                                            "decision_id": r["decision_id"], "transport_digest": r["transport_digest"]}
                                           for r in archive["requests"] if r["state"] == "UNKNOWN_SEND"],
            "verified_new_slots": checked, "old_reservations": OLD_RESERVED, "new_reservations": reserved,
            "combined_reservations": OLD_RESERVED + reserved, "new_ledger_sha256": file_sha256(ledger.path),
            "new_ledger_digest": read(ledger.path)["record_digest"], "max_sends": HARD_CAP}


def no_forbidden_imports():
    for name in source_identity():
        if "/scripts/" not in name:
            continue
        for node in ast.walk(ast.parse((REPO / name).read_text(encoding="utf-8"))):
            modules = ([node.module or ""] + [n.name for n in node.names] if isinstance(node, ast.ImportFrom)
                       else [n.name for n in node.names] if isinstance(node, ast.Import) else [])
            need(not any("stability" in name.split(".") or name.startswith(("e5c2_", "e5c_")) for name in modules),
                 "E5C3_FORBIDDEN_IMPORT")
    return True


class DryTransport:
    origin = "test_double"

    def __init__(self, slot, config, *, timeout_s):
        need(timeout_s == TIMEOUT and config["max_retries"] == 0, "E5C3_DRY_TIMEOUT")
        self.slot, self.calls = slot, 0

    def complete(self, body):
        self.calls += 1
        index = continuation().index(self.slot)
        if index == 0 and self.calls == 2:
            return outcome("UNKNOWN_IN_FLIGHT", error="NETWORK_OUTCOME_UNKNOWN", network_attempted=True,
                           error_stage="connection_and_headers", error_code="TIMEOUT")
        if index == 3 and self.calls == 2:
            return outcome("PROVIDER_FAILURE", http_status=422, error="HTTP_422", network_attempted=True)
        criteria = labels(body)
        choice = min(criteria)
        answer = {"type": "choice", "choice": choice, "probabilities": {key: int(key == choice) for key in criteria},
                  "confidence": 1}
        payload = {"model": body["model"], "usage": {"input_tokens": 32000 if index == 4 else 500, "output_tokens": 100},
                   "answers": {"next_action": answer}}
        return outcome("OK", canonical(payload).encode(), http_status=200)


def run_dry(root, unit_exit):
    need(unit_exit == 0, "E5C3_UNIT_TESTS_REQUIRED")
    with exclusive(root), guard(raw=True) as prep:
        need(not (root / "batch.json").exists(), "E5C3_LIVE_ALREADY_BOUND")
        archive = open_archive()
        tasks, cards, binding = prepare(archive)
        with TemporaryDirectory(dir=root, prefix=".dry-") as tmp:
            work = root / tmp
            ledger = FinalLedger(work / "requests")
            with guard() as execution:
                need(drive(work, tasks, cards, binding["configs"], ledger,
                           lambda slot, config: DryTransport(slot, config, timeout_s=binding["timeout_s"])) == FINISHED,
                     "E5C3_DRY_MATRIX_NOT_FINISHED")
                rows = read_outcomes(work, tasks, ledger, FINISHED)
                checks = verify_ledgers(work, archive, binding, ledger, rows, origin="test_double")
                reqs = ledger._load()["requests"]
                _, trace = request_control(reqs)
                failures = {r.get("technical_stop") for r in rows}
                need(len(rows) == 6 and {"UNKNOWN_SEND", "HTTP_422", "E5C3_MEASURED_CONTEXT_EXCEEDED"} <= failures
                     and any(t["category"] == "GLOBAL" and t["global_streak"] == 1 for t in trace)
                     and trace[-1]["category"] == "VALIDATED_REMOTE" and trace[-1]["global_streak"] == 0
                     and all(r["wire_audited"] for r in rows if r["arm"] in REMOTE),
                     "E5C3_DRY_FAULT_OR_WIRE_COVERAGE_MISSING")
                try:
                    begin_slot(work, continuation()[0], ledger)
                except ValueError as exc:
                    need(safe_code(exc) == "E5C3_SLOT_ALREADY_STARTED", "E5C3_DRY_REPLAY_WRONG_GUARD")
                else:
                    need(False, "E5C3_DRY_REPLAY_ALLOWED")
                unchanged = verify_unchanged(archive)
                need(no_forbidden_imports() and unchanged and not any(prep.values()) and not any(execution.values()),
                     "E5C3_DRY_ISOLATION_FAILED")
            write(root / "preflight.json", {"unit_command": TEST, "dry_command": DRY, "unit_exit": unit_exit,
                  "dry_exit": 0, "frozen_binding_digest": digest(binding), "real_model_http": 0, "credential_loads": 0,
                  "synthetic_requests": request_stats(reqs), "synthetic_rows": rows, "synthetic_control_trace": trace,
                  "isolation": {"setup": prep, "execution": execution}, "historical_new_identity": checks,
                  "old_trees_and_ledgers_unchanged": unchanged, "no_import_of_stability_or_historical_scripts": True})
    return 0


def write_card(root, binding):
    urls = "，".join(f"[官方资料 {i}]({url})" for i, url in enumerate(binding["official_docs"], 1))
    lines = ["# E5c-final 实验卡", "", "**EXPOSED_EXPLORATION**。只使用三个已暴露开发来源。",
             "", "核对延用同日原批书面正式接口记录。固定 jev-1.14.0，Bearer JSON POST /v1/systemone，"
             "Choice 概率与 input/output usage。配置合同的 timeout_s 上限为 60 秒，保留原 episode 配置的 30 秒。"
             "独立 transport 收据使用 90.0 秒，由公共客户端内部副本传入 urllib 实际 I/O，max_retries=0。",
             f"官方资料核对日期 {binding['docs_accessed']}。{urls}。", "",
             "三批上限 225 次预留，历史 63 次，本批 max_sends=162。每次先持久预留。"
             "历史槽、已启动槽和已绑定批次入口禁止重发。", "",
             "严格执行顺序"] + [f"{i}. {s['id']}" for i, s in enumerate(continuation(), 1)]
    lines += ["", "FRESH 从第 0 步开始。M0 裸远程，M3 使用公开检索动态 Top-3 semantic_layer，"
              "M4 裸远程先验加本地冻结后验，Uniform 和 M5f 纯本地。沿用 compact_ancestors_v1，"
              "独立选后 pct_contact_network_v2，capture_http_error_body=True，响应和错误主体按公共传输脱敏。", "",
              "UNKNOWN_SEND、任意 HTTP 4xx/5xx、实测总 usage>32000 冻结当前槽及已提交前缀。"
              "网络超时、DNS、断连及 HTTP 5xx 计为全局故障，HTTP 429、其他槽级 4xx 和用量超限保留原计数。"
              "仅有效 HTTP 200、模型匹配、用量合规及有效选择重置计数。凭证失败（本地、401、403）、"
              "预算耗尽或连续两个全局故障立即停批。绑定后整批禁止二次启动。", "",
              f"单测 `{TEST}`", f"干跑 `{DRY}`", f"实跑 `{LIVE}`", ""]
    (root / "exp_card.md").write_text("\n".join(lines), encoding="utf-8")


def live_execution(root, tasks, cards, binding, ledger):
    with guard(live=True) as counters:
        key_file = REPO / CREDENTIAL_FILE
        try:
            need(key_file.is_file() and not key_file.is_symlink(), "E5C3_CREDENTIAL_SOURCE_UNAVAILABLE")
            key = credential("TYPESAFE_API_KEY", key_file)
        except (OSError, ValueError):
            return AUTH, counters, None
        try:
            stop = drive(root, tasks, cards, binding["configs"], ledger,
                         lambda slot, config: FinalTransport(config, key_file, timeout_s=binding["timeout_s"]),
                         check_wire=lambda body: need(key not in canonical(body), "E5C3_CREDENTIAL_IN_WIRE"))
        except (Exception, KeyboardInterrupt) as exc:
            stop = safe_code(exc)
        return stop, counters, key


def scan_receipts(root, requests, key):
    if key is None:
        need(not requests, "E5C3_REQUEST_WITHOUT_CREDENTIAL")
        return "NO_CREDENTIAL_LOADED"
    need(all(key.encode() not in p.read_bytes() for p in root.rglob("*") if p.is_file()),
         "E5C3_CREDENTIAL_LITERAL_IN_RECEIPTS")
    for r in requests:
        if r["transport"]:
            raw = validate_transport(r["transport"])
            need(key.encode() not in raw and (not raw or key not in str(strict_json(raw))),
                 "E5C3_CREDENTIAL_IN_DECODED_RESPONSE")
    return "CHECKED"


def seal_run(root, archive, tasks, binding, ledger, proof, stop, counters, key, started):
    ledger.seal_inflight()
    with guard() as audit_counters:
        rows = read_outcomes(root, tasks, ledger, stop)
        requests = ledger._load()["requests"]
        checks, errors = {}, []
        for name, check in (
            ("ledger_identity", lambda: verify_ledgers(root, archive, binding, ledger, rows, origin="jev")),
            ("old_trees_and_ledgers_unchanged", lambda: verify_unchanged(archive)),
            ("credential_scan", lambda: scan_receipts(root, requests, key)),
        ):
            try:
                checks[name] = check()
            except Exception as exc:
                errors.append({"check": name, "error": safe_code(exc)})
        if any(counters.values()) or any(audit_counters.values()):
            errors.append({"check": "isolation", "error": "E5C3_LIVE_ISOLATION_VIOLATION"})
        checks["errors"] = errors
        audit_ok = not errors
        _, trace = request_control(requests)
        code = 0 if stop == FINISHED and audit_ok else 2
        receipt = {"command": LIVE, "unit_command": TEST, "dry_command": DRY, "stop": stop,
                   "exit_code": code, "unit_exit": proof["unit_exit"], "dry_exit": proof["dry_exit"], "python_environment": "NBU",
                   "finished_at": datetime.now(timezone.utc).isoformat(), "wall_s": monotonic() - started,
                   "slots": [{"job_id": r["id"], "status": r["status"], "termination": r["termination"],
                              "technical_stop": r.get("technical_stop"), "failed_attempt": r.get("failed_attempt")}
                             for r in rows],
                   "request_control": trace, "audit_ok": audit_ok, "isolation": {"live": counters, "audit": audit_counters}}
        write(root / "ledger_check.json", checks)
        save_report(root, report(archive, rows, requests, receipt))
        write(root / "execution.json", receipt)
    print(f"E5c-final {stop} exit {code}", flush=True)
    return code


def run_live(root):
    started = monotonic()
    with exclusive(root):
        need(not (root / "batch.json").exists() and not (root / "execution.json").exists(),
             "E5C3_BATCH_ALREADY_STARTED_OR_SETTLED")
        proof = read(root / "preflight.json")
        with guard(raw=True) as setup:
            archive = open_archive()
            tasks, cards, binding = prepare(archive)
            need(proof["unit_exit"] == proof["dry_exit"] == proof["real_model_http"] == proof["credential_loads"] == 0
                 and proof["old_trees_and_ledgers_unchanged"] and proof["frozen_binding_digest"] == digest(binding)
                 and not any(setup.values()), "E5C3_FROZEN_PREFLIGHT_REQUIRED")
            record_exact(root / "batch.json", binding)
            write_card(root, binding)
            ledger = FinalLedger(root / "requests")
        stop, counters, key = live_execution(root, tasks, cards, binding, ledger)
        return seal_run(root, archive, tasks, binding, ledger, proof, stop, counters, key, started)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("dry", "live"))
    parser.add_argument("--unit-exit", type=int)
    parser.add_argument("--authorize-live-sends", type=int)
    args = parser.parse_args()
    root = REPO / OUT
    root.mkdir(parents=True, exist_ok=True)
    if args.mode == "dry":
        need(args.authorize_live_sends is None, "E5C3_DRY_WITH_LIVE_AUTHORIZATION")
        return run_dry(root, args.unit_exit)
    need(args.authorize_live_sends == HARD_CAP and args.unit_exit is None, "E5C3_LIVE_AUTHORIZATION_REQUIRED")
    return run_live(root)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(safe_code(exc), flush=True)
        raise SystemExit(2) from None

"""Run the authorized E5c continuation with a separate durable budget."""
import argparse
from datetime import datetime, timezone
import re
from tempfile import TemporaryDirectory
from time import monotonic

from semantic_pallet_planner.jev_select import episode
from semantic_pallet_planner.jev_select.contracts import canonical, digest
from semantic_pallet_planner.jev_select.ledger import exclusive, read, write
from semantic_pallet_planner.jev_select.packaging_remote import RequestLedger
from semantic_pallet_planner.jev_select.tier_p.runner import NATURAL, record_exact
from semantic_pallet_planner.jev_select.tier_p.wire import CAP, labels
from semantic_pallet_planner.jev_select.transport import JevTransport, credential, outcome

from e5c2_archive import check_request_links, open_archive, tree, unsigned
from e5c2_config import (
    CREDENTIAL_FILE, DRY, HARD_CAP, LIVE, OLD, OLD_RESERVED, OUT, REMOTE, REPO, TEST, TOTAL_CAP,
    continuation, guard, need, prepare,
)
from e5c2_policy import LocalPolicy, RemotePolicy
from e5c2_report import missing, read_usage, report, request_stats, save_report, slot_row

FINISHED = "MATRIX_FINISHED"


def safe_code(exc):
    code = getattr(exc, "code", "")
    return code if re.fullmatch(r"[A-Za-z0-9_]{1,80}", code) else type(exc).__name__


def request_stop(row):
    if row["state"] in {"UNKNOWN_SEND", "SENDING"}:
        return "UNKNOWN_SEND"
    saved = row["transport"]
    if saved is None:
        return None
    http = saved["http_status"]
    if http is not None and 400 <= http <= 599:
        return f"HTTP_{http}"
    usage = read_usage(row)
    if usage is not None and sum(usage.values()) > CAP:
        return "E5C2_MEASURED_CONTEXT_EXCEEDED"
    selected = row["selection"]
    if row["state"] == "FAILED" or (selected is not None and selected["status"] != "selected"):
        return (selected or {}).get("error_code") or saved.get("error_code") or "E5C2_REQUEST_FAILED"
    return None


class ContinuationLedger(RequestLedger):
    def __init__(self, root, *, hook=None):
        self.jobs = {s["id"] for s in continuation() if s["arm"] in REMOTE}
        self.halt = root.parent / "halt.json"
        super().__init__(root, max_sends=HARD_CAP, hook=hook)

    def admit_request(self, job_id, decision_id):
        need(job_id in self.jobs and re.fullmatch(re.escape(job_id) + r"_D[0-9]{4,}", decision_id),
             "E5C2_SEND_SLOT_OUT_OF_SCOPE")
        need(not self.halt.exists() and not any(request_stop(r) for r in self.data["requests"]),
             "E5C2_TECHNICAL_STOP_LATCHED")
        reserved = sum(r["send_started"] for r in self.data["requests"])
        need(reserved < HARD_CAP and OLD_RESERVED + reserved < TOTAL_CAP, "E5C2_BUDGET_EXHAUSTED")

    def admit_send(self, row):
        self.admit_request(row["job_id"], row["decision_id"])

    def request(self, context, job_id, decision_id, transport):
        need(job_id in self.jobs, "E5C2_SEND_SLOT_OUT_OF_SCOPE")
        return super().request(context, job_id, decision_id, transport)

    def recover_stop(self):
        with exclusive(self.root):
            for row in self._load()["requests"]:
                if row["state"] == "SENDING":
                    row["transport"] = outcome("UNKNOWN_IN_FLIGHT", error="UNKNOWN_SEND", network_attempted=None)
                    row["transport_digest"] = digest(row["transport"])
                    self._transition(row, "UNKNOWN_SEND")
                if stop := request_stop(row):
                    return stop
        return None


def slot_requests(ledger, identifier):
    return [r for r in ledger._load()["requests"] if r["job_id"] == identifier]


def run_slot(root, slot, task, config, cards, ledger, transport, *, check_wire=None):
    path = root / "checkpoint.json"
    source, arm = task["source_group_id"], slot["arm"]
    if arm in REMOTE:
        policy = RemotePolicy(config, slot, cards, source, ledger, transport, root, check_wire=check_wire)
    else:
        need(transport is None, "E5C2_LOCAL_HAS_TRANSPORT")
        policy = LocalPolicy(arm, config, cards, source, root)
    run = episode.run_episode(task, policy, config, job_id=slot["id"], method="jev_no_memory",
                              resume=read(path) if path.is_file() else None,
                              on_checkpoint=lambda cp: write(path, cp))
    rows = slot_requests(ledger, slot["id"])
    row = slot_row(slot, task, run["checkpoint"], rows, root)
    if row["termination"] in NATURAL:
        check_request_links(root, run["checkpoint"], rows, origin=transport.origin if transport else "jev")
    record_exact(root / "outcome.json", row)
    return row


def drive(root, tasks, cards, configs, ledger, factory, *, check_wire=None, origin="jev"):
    if ledger.halt.exists():
        return read(ledger.halt)["reason"]
    if stop := ledger.recover_stop():
        return stop
    for slot in continuation():
        identifier, cid = slot["id"], slot["component"]
        path = root / identifier
        existing = path / "outcome.json"
        if existing.is_file():
            row = read(existing)
            cp = read(path / "checkpoint.json")
            need(all(row[k] == v for k, v in slot.items()) and cp["record_digest"] == unsigned(cp)
                 and cp["config_digest"] == digest(configs[cid]) and cp["task_digest"] == digest(tasks[cid])
                 and cp["job_id"] == identifier and cp["reason"] == row["termination"],
                 "E5C2_RECOVERY_SLOT_IDENTITY_CHANGED")
            check_request_links(path, cp, slot_requests(ledger, identifier), origin=origin)
        else:
            write(root / "active_slot.json", slot)
            print(f"Starting {identifier}", flush=True)
            transport = factory(configs[cid]) if slot["arm"] in REMOTE else None
            row = run_slot(path, slot, tasks[cid], configs[cid], cards, ledger, transport, check_wire=check_wire)
            print(f"{identifier} {row['termination']} {row['placed_items']}/{slot['planned_items']}", flush=True)
        if row["termination"] not in NATURAL:
            return ledger.recover_stop() or row["decision_error"] or row["termination"]
    return FINISHED


class DryTransport:
    origin = "test_double"

    def complete(self, body):
        criteria = labels(body)
        choice = min(criteria)
        answer = {"type": "choice", "choice": choice, "probabilities": {key: int(key == choice) for key in criteria},
                  "confidence": 1}
        payload = {"model": body["model"], "usage": {"input_tokens": 500, "output_tokens": 100},
                   "answers": {"next_action": answer}}
        return outcome("OK", canonical(payload).encode(), http_status=200)


def run_dry(root, unit_exit):
    need(unit_exit == 0, "E5C2_UNIT_TESTS_REQUIRED")
    with exclusive(root), guard(raw=True) as prep:
        need(not (root / "batch.json").exists(), "E5C2_LIVE_ALREADY_BOUND")
        archive = open_archive()
        tasks, cards, binding = prepare(archive)
        with TemporaryDirectory(dir=root, prefix=".dry-") as tmp:
            work = root / tmp
            ledger = ContinuationLedger(work / "requests")
            with guard() as execution:
                need(drive(work, tasks, cards, binding["configs"], ledger, lambda _: DryTransport()) == FINISHED,
                     "E5C2_DRY_MATRIX_NOT_FINISHED")
                before = file_hash(ledger.path)
                need(drive(work, tasks, cards, binding["configs"], ledger, forbidden_factory, origin="test_double") == FINISHED
                     and file_hash(ledger.path) == before, "E5C2_DRY_REUSE_CHANGED")
                rows = [read(work / s["id"] / "outcome.json") for s in continuation()]
            unchanged = tree(REPO / OLD) == archive["files"]
            need(unchanged and not any(prep.values()) and not any(execution.values()), "E5C2_DRY_ISOLATION_FAILED")
            write(root / "preflight.json", {"unit_command": TEST, "dry_command": DRY, "unit_exit": unit_exit,
                  "dry_exit": 0, "frozen_binding_digest": digest(binding), "zero_replay_transport": True,
                  "real_model_http": 0, "credential_loads": 0, "dry_requests_synthetic": request_stats(ledger._load()["requests"]),
                  "dry_rows_synthetic": rows, "isolation": {"setup": prep, "execution": execution},
                  "old_files_unchanged": unchanged})
    return 0


def file_hash(path):
    from semantic_pallet_planner.jev_select.tier_e.datasets import file_sha256
    return file_sha256(path)


def forbidden_factory(_):
    raise AssertionError("E5C2_REPLAY_TRANSPORT_CREATED")


def read_outcomes(root, tasks, ledger, stop):
    active_path = root / "active_slot.json"
    active = read(active_path) if active_path.is_file() else None
    outcomes = []
    for slot in continuation():
        path = root / slot["id"]
        if (path / "outcome.json").is_file():
            outcomes.append(read(path / "outcome.json"))
        elif active == slot:
            checkpoint = path / "checkpoint.json"
            if checkpoint.is_file():
                rows = slot_requests(ledger, slot["id"])
                partial = slot_row(slot, tasks[slot["component"]], read(checkpoint), rows, path, interrupted=True)
                outcomes.append(partial | {"termination": stop, "status": "PARTIAL"})
            else:
                outcomes.append(missing(slot, stop))
    return outcomes


def live_drive(root, archive, proof):
    with guard(raw=True) as setup:
        tasks, cards, binding = prepare(archive)
        need(proof["unit_exit"] == proof["dry_exit"] == proof["real_model_http"] == proof["credential_loads"] == 0
             and proof["old_files_unchanged"] and proof["frozen_binding_digest"] == digest(binding),
             "E5C2_FROZEN_PREFLIGHT_REQUIRED")
        record_exact(root / "batch.json", binding)
    ledger = ContinuationLedger(root / "requests")
    stop, live_counts = ledger.recover_stop(), {}
    try:
        if not stop and not ledger.halt.exists():
            with guard(live=True) as live_counts:
                key_file = REPO / CREDENTIAL_FILE
                need(key_file.is_file() and not key_file.is_symlink(), "E5C2_CREDENTIAL_SOURCE_UNAVAILABLE")
                key = credential("TYPESAFE_API_KEY", key_file)
                stop = drive(root, tasks, cards, binding["configs"], ledger, lambda config: JevTransport(
                    config, api_key_file=key_file, redact_response_credentials=True, capture_http_error_body=True),
                    check_wire=lambda body: need(key not in canonical(body), "E5C2_CREDENTIAL_IN_WIRE"))
    except (Exception, KeyboardInterrupt) as exc:
        stop = safe_code(exc)
    stop = stop or read(ledger.halt)["reason"]
    if stop != FINISHED and not ledger.halt.exists():
        write(ledger.halt, {"reason": stop})
    stop = ledger.recover_stop() or stop
    return stop, tasks, ledger, {"setup": setup, "live": live_counts}


def verify_ledgers(archive, ledger, rows):
    requests = ledger._load()["requests"]
    old_keys = {(r["job_id"], r["decision_id"]) for r in archive["requests"]}
    new_keys = {(r["job_id"], r["decision_id"]) for r in requests}
    reserved = sum(r["send_started"] for r in requests)
    need(not old_keys & new_keys and len(new_keys) == len(requests) <= HARD_CAP
         and OLD_RESERVED + reserved <= TOTAL_CAP, "E5C2_LEDGER_BUDGET_OR_SCOPE")
    need(all(r["job_id"] in ledger.jobs and sum(h["state"] == "SENDING" for h in r["history"]) ==
             int(r["send_started"]) for r in requests), "E5C2_LEDGER_RESERVATION_IDENTITY")
    checked = []
    for row in rows:
        root = ledger.root.parent / row["id"]
        selected = slot_requests(ledger, row["id"])
        if row["termination"] in NATURAL:
            check_request_links(root, read(root / "checkpoint.json"), selected)
            checked.append(row["id"])
    return {"old_tree_sha256": archive["sha"], "old_file_sha256": archive["files"],
            "old_natural_slot_ids": [r["id"] for r in archive["rows"] if r["termination"] in NATURAL],
            "historical_unknown": {"attempt_id": "A000043", "job_id": archive["requests"][-1]["job_id"]},
            "natural_new_slots_checked": checked, "no_cross_batch_decision_overlap": True,
            "old_reservations": OLD_RESERVED, "new_reservations": reserved, "combined_reservations": OLD_RESERVED + reserved,
            "new_ledger_sha256": file_hash(ledger.path), "redacted_response_capture": True}


def run_live(root):
    start = monotonic()
    with exclusive(root):
        need(not (root / "execution.json").exists(), "E5C2_BATCH_ALREADY_SETTLED")
        proof = read(root / "preflight.json")
        with guard():
            archive = open_archive()
        try:
            stop, tasks, ledger, counters = live_drive(root, archive, proof)
            with guard():
                rows = read_outcomes(root, tasks, ledger, stop)
                checks = verify_ledgers(archive, ledger, rows)
                requests = ledger._load()["requests"]
        except (Exception, KeyboardInterrupt) as exc:
            stop = safe_code(exc)
            if not (root / "halt.json").exists():
                write(root / "halt.json", {"reason": stop})
            ledger = ContinuationLedger(root / "requests")
            ledger.recover_stop()
            requests = ledger._load()["requests"]
            rows = [read(root / s["id"] / "outcome.json") for s in continuation()
                    if (root / s["id"] / "outcome.json").is_file()]
            checks, counters = {"error": stop}, {}
        with guard():
            checks["old_tree_equal_at_end"] = tree(REPO / OLD) == archive["files"]
            if not checks["old_tree_equal_at_end"]:
                stop = "E5C2_ARCHIVE_CHANGED_DURING_RUN"
            code = 0 if stop == FINISHED else 2
            receipt = {"command": LIVE, "stop": stop, "exit_code": code, "unit_exit": proof["unit_exit"],
                       "dry_exit": proof["dry_exit"], "finished_at": datetime.now(timezone.utc).isoformat(),
                       "wall_s": monotonic() - start, "isolation": counters}
            write(root / "ledger_check.json", checks)
            save_report(root, report(archive, rows, requests, receipt))
            write(root / "execution.json", receipt)
        print(f"E5c-cont {stop} exit {code}", flush=True)
        return code


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("dry", "live"))
    parser.add_argument("--unit-exit", type=int)
    parser.add_argument("--authorize-live-sends", type=int)
    args = parser.parse_args()
    root = REPO / OUT
    root.mkdir(parents=True, exist_ok=True)
    if args.mode == "dry":
        need(args.authorize_live_sends is None, "E5C2_DRY_WITH_LIVE_AUTHORIZATION")
        return run_dry(root, args.unit_exit)
    need(args.authorize_live_sends == HARD_CAP and args.unit_exit is None, "E5C2_LIVE_AUTHORIZATION_REQUIRED")
    return run_live(root)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(safe_code(exc), flush=True)
        raise SystemExit(2) from None

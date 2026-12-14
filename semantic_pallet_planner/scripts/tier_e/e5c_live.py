"""Execute the single owner-authorized E5c batch or record its zero-call preflight."""
import argparse
from datetime import datetime, timezone
import re
from time import monotonic

from semantic_pallet_planner.jev_select import episode
from semantic_pallet_planner.jev_select.ledger import exclusive, read, write
from semantic_pallet_planner.jev_select.packaging_remote import RequestLedger
from semantic_pallet_planner.jev_select.tier_e.guards import GuardPolicy, isolation_guard, pool1_isolation_guard
from semantic_pallet_planner.jev_select.tier_p.runner import NATURAL, record_exact
from semantic_pallet_planner.jev_select.transport import JevTransport, credential

from e5c_config import (
    API_DOCS, CREDENTIAL_FILE, FIRST, FIRST_CAP, HARD_CAP, M0, OUT, REMOTE, REPO, matrix, need, prepare, source_identity,
)
from e5c_policy import LocalPolicy, RemotePolicy
from e5c_report import first_gate, save_report, slot_row

TEST = "PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=semantic_pallet_planner/src python -m unittest "        "semantic_pallet_planner/tests/unit/test_e5c_live_runner.py"
LIVE = "PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=semantic_pallet_planner/src python "        "semantic_pallet_planner/scripts/tier_e/e5c_live.py live --authorize-live-sends 225"


class BatchLedger(RequestLedger):
    def __init__(self, root, *, hard_cap=HARD_CAP, first_cap=FIRST_CAP, hook=None):
        self.first_cap = first_cap
        self.released = False
        self.jobs = {s["id"]: s["component"] for s in matrix() if s["arm"] in REMOTE}
        super().__init__(root, max_sends=hard_cap, hook=hook)

    def admit_request(self, job_id, decision_id):
        need(job_id in self.jobs, "E5C_SEND_SLOT_OUT_OF_SCOPE")
        if self.jobs[job_id] != FIRST:
            need(self.released, "E5C_FIRST_GATE_BLOCKED")
        else:
            need(sum(row["send_started"] and self.jobs[row["job_id"]] == FIRST
                     for row in self.data["requests"]) < self.first_cap, "E5C_FIRST_BUDGET_EXHAUSTED")

    def admit_send(self, row):
        self.admit_request(row["job_id"], row["decision_id"])


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def saved_requests(ledger):
    return ledger._load()["requests"]


def for_slot(ledger, slot):
    return [row for row in saved_requests(ledger) if row["job_id"] == slot["id"]]


def run_slot(root, slot, task, cfg, cards, ledger, transport, *, hook=None):
    root.mkdir(parents=True, exist_ok=True)
    source = task["source_group_id"]
    worker = (RemotePolicy(cfg, slot, [] if slot["arm"] == M0 else cards, source, ledger, transport, root) if slot["arm"] in REMOTE
              else LocalPolicy(slot["arm"], cfg, cards, source, root))
    path = root / "checkpoint.json"
    run = episode.run_episode(task, worker, cfg, job_id=slot["id"], method="jev_no_memory",
                              resume=read(path) if path.is_file() else None,
                              on_checkpoint=lambda cp: write(path, cp), hook=hook)
    row = slot_row(slot, task, run["checkpoint"], for_slot(ledger, slot), root)
    record_exact(root / "outcome.json", row)
    return row


def existing_rows(root):
    rows = []
    for slot in matrix():
        path = root / slot["id"] / "outcome.json"
        if path.is_file():
            row = read(path)
            need(all(row[k] == v for k, v in slot.items()), "E5C_OUTCOME_BINDING_CHANGED")
            rows.append(row)
    return rows


def drive(root, tasks, cards, configs, ledger, transport_factory):
    rows = existing_rows(root)
    prior = {row["id"]: row for row in rows}
    technical = next((row for row in rows if row["termination"] not in NATURAL), None)
    if technical:
        return technical["decision_error"] or technical["termination"]
    for slot in matrix():
        if slot["id"] in prior:
            continue
        if slot["component"] != FIRST and not ledger.released:
            if not first_gate(rows):
                return "FIRST_ORDER_GATE_NOT_RELEASED"
            record_exact(root / "first_gate.json", {"passed": True, "first_component": FIRST,
                         "first_remote": [row for row in rows if row["component"] == FIRST and row["arm"] in REMOTE]})
            ledger.released = True
        cfg = configs[slot["component"]]
        write(root / "active_slot.json", slot)
        transport = transport_factory(cfg) if slot["arm"] in REMOTE else None
        print(f"Starting {slot['id']}", flush=True)
        row = run_slot(root / slot["id"], slot, tasks[slot["component"]], cfg, cards, ledger, transport)
        rows.append(row)
        print(f"{slot['id']}: {row['termination']} · {row['placed_items']}/{slot['planned_items']} "
              f"· {row['http_responses']} HTTP responses", flush=True)
        if row["termination"] not in NATURAL:
            return row["decision_error"] or row["termination"]
    return "MATRIX_FINISHED"


def exception_code(exc):
    code = getattr(exc, "code", "")
    return code if re.fullmatch(r"[A-Za-z0-9_]{1,80}", code) else type(exc).__name__


def record_preflight(root, test_exit):
    with exclusive(root):
        need(not (root / "batch.json").exists(), "E5C_PREFLIGHT_ALREADY_BOUND")
        receipt = {"command": TEST, "recorded_at": utc_now(), "exit_code": test_exit,
                   "sources": source_identity(REPO), "real_model_http": 0, "credential_loads": 0}
        write(root / "preflight.json", receipt)
        save_report(root, [], [], status="PRECHECK_PASSED" if test_exit == 0 else "PRECHECK_FAILED",
                    stop="AWAITING_LIVE_START" if test_exit == 0 else "UNIT_TEST_FAILURE", test_exit=test_exit)
    return test_exit


def start_live(root):
    started = monotonic()
    with exclusive(root):
        need(not (root / "execution.json").is_file(), "E5C_BATCH_ALREADY_SETTLED")
        proof = read(root / "preflight.json")
        need(proof["exit_code"] == 0 and proof["sources"] == source_identity(REPO)
             and proof["real_model_http"] == proof["credential_loads"] == 0, "E5C_VALID_PREFLIGHT_REQUIRED")
        ledger = None
        tasks = {}
        guards = {}
        phase = "STARTUP"
        try:
            with pool1_isolation_guard() as startup_guard:
                tasks, cards, binding = prepare(REPO)
            guards["startup"] = dict(startup_guard)
            key_file = REPO / CREDENTIAL_FILE
            need(key_file.is_file() and not key_file.is_symlink(), "E5C_PROJECT_CREDENTIAL_SOURCE_UNAVAILABLE")
            # Use the same account source as E3o. No account discovery request.
            credential("TYPESAFE_API_KEY", key_file)
            record_exact(root / "batch.json", binding | {"official_docs": list(API_DOCS), "docs_accessed": "2026-12-14"})
            ledger = BatchLedger(root / "requests")
            with isolation_guard(GuardPolicy(block_raw=True, block_credentials=False, block_network=False)) as live_guard:
                phase = "LIVE"
                try:
                    stop = drive(root, tasks, cards, binding["configs"], ledger, lambda cfg: JevTransport(
                        cfg, api_key_file=key_file, redact_response_credentials=True, capture_http_error_body=True))
                finally:
                    guards["live"] = dict(live_guard)
        except Exception as exc:
            stop = exception_code(exc)
        requests = saved_requests(ledger) if ledger else []
        rows = existing_rows(root)
        active_path = root / "active_slot.json"
        if active_path.is_file():
            active = read(active_path)
            slot_root = root / active["id"]
            if all(r["id"] != active["id"] for r in rows) and (slot_root / "checkpoint.json").is_file():
                row = slot_row(active, tasks[active["component"]], read(slot_root / "checkpoint.json"),
                               for_slot(ledger, active), slot_root, interrupted=True)
                rows.append(row | {"termination": stop, "status": "PARTIAL"})
        code = 0 if stop == "MATRIX_FINISHED" else 2
        status = "COMPLETE" if code == 0 else "STARTUP_BLOCKED" if phase == "STARTUP" else "FAST_FAIL_STOP"
        save_report(root, rows, requests, status=status, stop=stop, live_exit=code)
        write(root / "execution.json", {"command": LIVE, "finished_at": utc_now(), "exit_code": code,
                                       "phase": phase, "stop": stop, "wall_s": monotonic() - started,
                                       "isolation": guards, "credential_source_verified": ledger is not None})
        print(f"{status}: {stop}", flush=True)
        return code


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("record-preflight", "live"))
    parser.add_argument("--test-exit", type=int)
    parser.add_argument("--authorize-live-sends", type=int)
    args = parser.parse_args()
    root = REPO / OUT
    root.mkdir(parents=True, exist_ok=True)
    if args.mode == "record-preflight":
        need(args.test_exit is not None and args.authorize_live_sends is None, "E5C_TEST_EXIT_REQUIRED")
        return record_preflight(root, args.test_exit)
    need(args.authorize_live_sends == HARD_CAP and args.test_exit is None, "E5C_LIVE_AUTHORIZATION_REQUIRED")
    return start_live(root)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(exception_code(exc), flush=True)
        raise SystemExit(2) from None

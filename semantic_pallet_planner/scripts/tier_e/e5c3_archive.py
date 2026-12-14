"""Read-only verification of both frozen batches and current request identities."""
from semantic_pallet_planner.jev_select.contracts import DecisionContext, digest
from semantic_pallet_planner.jev_select.ledger import read
from semantic_pallet_planner.jev_select.packaging_remote import RequestLedger
from semantic_pallet_planner.jev_select.tier_e.datasets import file_sha256
from semantic_pallet_planner.jev_select.tier_p.runner import NATURAL

from e5c3_config import (
    CONT, ENDPOINT, M0, M3, M4, M5F, MODEL, OLD, OLD_RESERVED, POOL_SHA, REMOTE, REPO,
    SECOND, THIRD, TOTAL_CAP, UNIFORM, continuation, matrix, need, slot,
)

TREE_SHA = "2ab13c0125d9d54812deab4500011a9702b960637b3db28fe990415c33855ae5"
CONT_SHA = "5f5d6250db0df1b35b6973d338303f1f364d06b79daa5cd36eca2ee3e44cae32"
DIRECTORY_SHA = {
    OLD: "2c97e42b42fefec9ec25e8943c7b4ad13a19df3793d03a138850e4956d4161ab",
    CONT: "7a95be37d10e027cd6afb591bf8abeef2f0096919f014f4b5f08ddeee9407d48",
}
OLD_FAILURE = slot(SECOND, M3)["id"]
CONT_FAILURE = slot(THIRD, M0)["id"]
FAILURES = {OLD_FAILURE: ("A000043", 3, "NETWORK_ERROR"), CONT_FAILURE: ("A000020", 9, "TIMEOUT")}


def unsigned(data):
    return digest({key: value for key, value in data.items() if key != "record_digest"})


def tree(root):
    files = {}
    for path in sorted(root.rglob("*")):
        need(not path.is_symlink(), "E5C3_ARCHIVE_SYMLINK")
        need(path.is_file() or path.is_dir(), "E5C3_ARCHIVE_UNSUPPORTED_ENTRY")
        if path.is_file():
            files[str(path.relative_to(root))] = file_sha256(path)
    return files


def directories(root):
    return sorted(str(path.relative_to(root)) for path in root.rglob("*") if path.is_dir())


def rows_readonly(path, cap):
    # Reuse the public engine's validation without invoking its writer constructor.
    ledger = RequestLedger.__new__(RequestLedger)
    ledger.path, ledger.max_sends = path, cap
    return ledger._load()["requests"]


def check_request_links(root, checkpoint, rows, *, origin="jev"):
    events = checkpoint["events"] + ([checkpoint["pending_event"]] if checkpoint["pending_event"] else [])
    decisions = {event["decision_id"]: event for event in events if event.get("decision_id")}
    for row in rows:
        event = decisions[row["decision_id"]]
        context = DecisionContext.from_dict(event["context"])
        identities = RequestLedger.identity(context, checkpoint["job_id"], row["decision_id"])
        need(all(row[key] == value for key, value in identities.items()), "E5C3_ARCHIVE_REQUEST_IDENTITY")
        need(event["selection"] == row["selection"] and row["model"] == MODEL and row["origin"] == origin,
             "E5C3_ARCHIVE_SELECTION_IDENTITY")
        need(row["selection"]["attempt_ids"] == [row["attempt_id"]]
             and row["selection"]["raw_response_digest"] == row["transport"]["raw_sha256"],
             "E5C3_ARCHIVE_RESPONSE_IDENTITY")
        receipt = read(root / "wire" / f"{row['decision_id']}.json")
        need(digest(receipt["wire"]) == receipt["audit"]["wire_digest"]
             and receipt["audit"]["format"] == "compact_ancestors_v1"
             and receipt["wire"]["model"] == MODEL and receipt["audit"]["checks"], "E5C3_ARCHIVE_WIRE_IDENTITY")
    return decisions


def archived_slot(path, entry, rows, batch):
    identifier, cid = entry["id"], entry["component"]
    root = path / identifier
    checkpoint, outcome = read(root / "checkpoint.json"), read(root / "outcome.json")
    config = batch["configs"][cid]
    need(checkpoint["record_digest"] == unsigned(checkpoint) and checkpoint["job_id"] == identifier
         and checkpoint["task_digest"] == batch["task_digests"][cid] and checkpoint["method"] == "jev_no_memory"
         and checkpoint["config_digest"] == digest(config)
         and checkpoint["runtime_identity"] == config["runtime_identity"] and checkpoint["phase"] == "TERMINATED"
         and checkpoint["pending_event"] is None and checkpoint["reason"] == outcome["termination"]
         and all(outcome[k] == v for k, v in entry.items())
         and len(checkpoint["state"]["placed_items"]) == outcome["placed_items"], "E5C3_ARCHIVE_CHECKPOINT_IDENTITY")
    request_rows = [row for row in rows if row["job_id"] == identifier]
    decisions = check_request_links(root, checkpoint, request_rows)
    need(len(request_rows) == outcome["reservations"] and
         (entry["arm"] in REMOTE or not request_rows), "E5C3_ARCHIVE_SLOT_BUDGET")
    monitored = [event["monitor"] for event in decisions.values()
                 if (event["selection"] or {}).get("status") in {"selected", "singleton"}]
    need(outcome["monitor_complete"] and all(m and m["result"]["version"] == "pct_stability_result_v2"
                                              for m in monitored), "E5C3_ARCHIVE_MONITOR_IDENTITY")
    return outcome


def verify_attempts(rows):
    need(all(sum(h["state"] == "SENDING" for h in r["history"]) == int(r["send_started"])
             for r in rows), "E5C3_RESERVATION_IDENTITY")


def open_one(repo, rel, expected, count, cap, sends, entries, failure):
    path = repo / rel
    files = tree(path)
    dirs = directories(path)
    need(len(files) == count and digest(files) == expected and digest(dirs) == DIRECTORY_SHA[rel],
         "E5C3_ARCHIVE_TREE_CHANGED")
    batch, metrics = read(path / "batch.json"), read(path / "metrics.json")
    card, summary = [(path / name).read_text(encoding="utf-8") for name in ("exp_card.md", "summary.md")]
    need(batch["max_retries"] == 0 and batch["model"] == MODEL and batch["pool_sha256"] == POOL_SHA
         and batch["endpoint"] == ENDPOINT and batch["wire"] == "compact_ancestors_v1"
         and batch["capture_http_error_body"] and batch["redact_response_credentials"]
         and batch["docs_accessed"] == "2026-12-14", "E5C3_ARCHIVE_PROTOCOL_CHANGED")
    if rel == OLD:
        need(batch["slots"] == matrix() and all(url in card for url in batch["official_docs"]),
             "E5C3_OFFICIAL_RECORD_CHANGED")
        expected_rows, stats = metrics["rows"], metrics["requests"]
    else:
        need(batch["archive_tree_sha256"] == TREE_SHA and str(OLD / "exp_card.md") == batch["official_record"],
             "E5C3_ARCHIVE_CHAIN_CHANGED")
        expected_rows = metrics["conservative_original_matrix"]["rows"]
        stats = metrics["new_requests"]
    ledger_path = path / "requests/requests.json"
    requests = rows_readonly(ledger_path, cap)
    verify_attempts(requests)
    need(len(requests) == sends == stats["reservations"] == stats["transport_attempts"]
         and stats["unknown_sends"] == 1 and all(row["send_started"] for row in requests)
         and all(row["transport"]["http_status"] == 200 and row["state"] == "SELECTION_SAVED"
                 and row["selection"]["served_model"] == MODEL for row in requests[:-1]),
         "E5C3_ARCHIVE_HTTP_COUNT")
    aid, placed, error = FAILURES[failure]
    last = requests[-1]
    need(last["attempt_id"] == aid and aid in summary and last["job_id"] == failure
         and last["state"] == "UNKNOWN_SEND" and last["decision_id"] == f"{failure}_D{placed:04d}"
         and last["transport"]["http_status"] is None and last["transport"]["error_code"] == error,
         "E5C3_ARCHIVE_UNKNOWN_CHANGED")
    outcomes = [archived_slot(path, entry, requests, batch) for entry in entries]
    indexed = {row["id"]: row for row in expected_rows}
    need(len(indexed) == 15 and all(row == indexed[row["id"]] for row in outcomes)
         and {row["job_id"] for row in requests} <= {row["id"] for row in outcomes}
         and all(row["termination"] in NATURAL and row["status"] == "TERMINATED" for row in outcomes[:-1])
         and outcomes[-1]["termination"] == "UNKNOWN_IN_FLIGHT" and outcomes[-1]["status"] == "PARTIAL"
         and outcomes[-1]["placed_items"] == placed, "E5C3_ARCHIVE_OUTCOME_CHANGED")
    return {"sha": expected, "files": files, "directories": dirs, "batch": batch, "rows": outcomes, "requests": requests,
            "ledger_digest": read(ledger_path)["record_digest"]}


def open_archive(repo=REPO):
    first = [entry for entry in matrix() if entry["component"] == "00100555"
             or entry == slot(SECOND, M0) or entry["id"] == OLD_FAILURE]
    second = [slot(SECOND, arm) for arm in (M4, UNIFORM, M5F)] + [slot(THIRD, M0)]
    old = open_one(repo, OLD, TREE_SHA, 95, TOTAL_CAP, 43, first, OLD_FAILURE)
    cont = open_one(repo, CONT, CONT_SHA, 62, 182, 20, second, CONT_FAILURE)
    rows = old["rows"] + cont["rows"]
    carried = {r["id"] for r in rows}
    requests = old["requests"] + cont["requests"]
    need(len(requests) == OLD_RESERVED and len(carried) == 11
         and not carried.intersection(s["id"] for s in continuation())
         and old["batch"]["official_docs"] == cont["batch"]["official_docs"], "E5C3_CARRY_SCOPE_CHANGED")
    return {"archives": {str(OLD): old, str(CONT): cont}, "batch": old["batch"],
            "continuation_batch": cont["batch"], "rows": rows, "requests": requests}


def verify_unchanged(archive, repo=REPO):
    for path, info in archive["archives"].items():
        need(tree(repo / path) == info["files"] and directories(repo / path) == info["directories"],
             "E5C3_ARCHIVE_CHANGED_DURING_RUN")
        ledger_path = repo / path / "requests/requests.json"
        need(read(ledger_path)["record_digest"] == info["ledger_digest"]
             and rows_readonly(ledger_path, read(ledger_path)["max_sends"]) == info["requests"],
             "E5C3_ARCHIVE_LEDGER_CHANGED")
    return True

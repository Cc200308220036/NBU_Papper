"""Read-only verification and carry-forward of the frozen E5c batch."""
from semantic_pallet_planner.jev_select.contracts import DecisionContext, digest
from semantic_pallet_planner.jev_select.ledger import read
from semantic_pallet_planner.jev_select.packaging_remote import RequestLedger
from semantic_pallet_planner.jev_select.tier_e.datasets import file_sha256
from semantic_pallet_planner.jev_select.tier_p.runner import NATURAL

from e5c2_config import ENDPOINT, M0, M3, MODEL, OLD, OLD_RESERVED, POOL_SHA, REMOTE, REPO, SECOND, TOTAL_CAP, matrix, need, slot

TREE_SHA = "2ab13c0125d9d54812deab4500011a9702b960637b3db28fe990415c33855ae5"
OLD_FAILURE = slot(SECOND, M3)["id"]


def unsigned(data):
    return digest({key: value for key, value in data.items() if key != "record_digest"})


def tree(root):
    files = {}
    for path in sorted(root.rglob("*")):
        need(not path.is_symlink(), "E5C2_ARCHIVE_SYMLINK")
        if path.is_file():
            files[str(path.relative_to(root))] = file_sha256(path)
    return files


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
        need(all(row[key] == value for key, value in identities.items()), "E5C2_ARCHIVE_REQUEST_IDENTITY")
        need(event["selection"] == row["selection"] and row["model"] == MODEL and row["origin"] == origin,
             "E5C2_ARCHIVE_SELECTION_IDENTITY")
        need(row["selection"]["attempt_ids"] == [row["attempt_id"]]
             and row["selection"]["raw_response_digest"] == row["transport"]["raw_sha256"],
             "E5C2_ARCHIVE_RESPONSE_IDENTITY")
        receipt = read(root / "wire" / f"{row['decision_id']}.json")
        need(digest(receipt["wire"]) == receipt["audit"]["wire_digest"]
             and receipt["audit"]["format"] == "compact_ancestors_v1"
             and receipt["wire"]["model"] == MODEL and receipt["audit"]["checks"], "E5C2_ARCHIVE_WIRE_IDENTITY")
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
         and len(checkpoint["state"]["placed_items"]) == outcome["placed_items"], "E5C2_ARCHIVE_CHECKPOINT_IDENTITY")
    request_rows = [row for row in rows if row["job_id"] == identifier]
    decisions = check_request_links(root, checkpoint, request_rows)
    need(len(request_rows) == outcome["reservations"] and
         (entry["arm"] in REMOTE or not request_rows), "E5C2_ARCHIVE_SLOT_BUDGET")
    monitored = [event["monitor"] for event in decisions.values()
                 if (event["selection"] or {}).get("status") in {"selected", "singleton"}]
    need(outcome["monitor_complete"] and all(m and m["result"]["version"] == "pct_stability_result_v2"
                                              for m in monitored), "E5C2_ARCHIVE_MONITOR_IDENTITY")
    return outcome


def open_archive(repo=REPO):
    path = repo / OLD
    files = tree(path)
    need(len(files) == 95 and digest(files) == TREE_SHA, "E5C2_ARCHIVE_TREE_CHANGED")
    batch, metrics = read(path / "batch.json"), read(path / "metrics.json")
    card, summary = [(path / name).read_text(encoding="utf-8") for name in ("exp_card.md", "summary.md")]
    need(batch["slots"] == matrix() and batch["max_retries"] == 0 and batch["model"] == MODEL
         and batch["pool_sha256"] == POOL_SHA and batch["endpoint"] == ENDPOINT
         and batch["wire"] == "compact_ancestors_v1" and batch["capture_http_error_body"]
         and batch["redact_response_credentials"] and batch["docs_accessed"] == "2026-12-14"
         and all(url in card for url in batch["official_docs"]) and "A000043" in summary,
         "E5C2_ARCHIVE_PROTOCOL_CHANGED")
    requests = rows_readonly(path / "requests/requests.json", TOTAL_CAP)
    need(len(requests) == OLD_RESERVED and all(row["send_started"] for row in requests)
         and all(row["transport"]["http_status"] == 200 and row["state"] == "SELECTION_SAVED"
                 and row["selection"]["served_model"] == MODEL for row in requests[:-1]), "E5C2_ARCHIVE_HTTP_COUNT")
    last = requests[-1]
    need(last["attempt_id"] == "A000043" and last["job_id"] == OLD_FAILURE and last["state"] == "UNKNOWN_SEND"
         and last["decision_id"] == f"{OLD_FAILURE}_D0003" and last["transport"]["http_status"] is None
         and metrics["requests"]["reservations"] == OLD_RESERVED and metrics["requests"]["unknown_sends"] == 1,
         "E5C2_ARCHIVE_UNKNOWN_CHANGED")
    identities = [entry for entry in matrix() if entry["component"] == "00100555"
                  or entry == slot(SECOND, M0) or entry["id"] == OLD_FAILURE]
    outcomes = [archived_slot(path, entry, requests, batch) for entry in identities]
    indexed = {row["id"]: row for row in metrics["rows"]}
    need(len(indexed) == 15 and all(row == indexed[row["id"]] for row in outcomes)
         and {row["job_id"] for row in requests} <= {row["id"] for row in outcomes}
         and all(row["termination"] in NATURAL and row["status"] == "TERMINATED" for row in outcomes[:-1])
         and outcomes[-1]["termination"] == "UNKNOWN_IN_FLIGHT" and outcomes[-1]["status"] == "PARTIAL",
         "E5C2_ARCHIVE_OUTCOME_CHANGED")
    return {"sha": TREE_SHA, "files": files, "batch": batch, "rows": outcomes, "requests": requests}

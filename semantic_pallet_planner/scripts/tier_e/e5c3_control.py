"""Single-launch admission and per-slot failure classification."""
from http.client import IncompleteRead, RemoteDisconnected
import re
from time import monotonic

from semantic_pallet_planner.jev_select.contracts import digest
from semantic_pallet_planner.jev_select.ledger import exclusive
from semantic_pallet_planner.jev_select.packaging_remote import RequestLedger
from semantic_pallet_planner.jev_select.tier_p.wire import CAP
from semantic_pallet_planner.jev_select.transport import JevTransport, outcome

from e5c3_config import HARD_CAP, OLD_RESERVED, REMOTE, TIMEOUT, TOTAL_CAP, continuation, need
from e5c3_report import read_usage


FINISHED = "MATRIX_FINISHED"
BUDGET = "E5C3_BUDGET_EXHAUSTED"
AUTH = "CREDENTIAL_FAILURE"
NETWORK_CODES = {"TIMEOUT", "DNS_FAILURE", "CONNECTION_FAILURE", "NETWORK_ERROR", "DISCONNECTED"}


def safe_code(exc):
    code = getattr(exc, "code", "")
    return code if re.fullmatch(r"[A-Za-z0-9_]{1,80}", code) else type(exc).__name__


def classify(row):
    saved = row.get("transport") or {}
    http, code = saved.get("http_status"), saved.get("error_code")
    if http in {401, 403} or saved.get("error_stage") == "credential":
        return AUTH, f"HTTP_{http}" if http else "LOCAL_CREDENTIAL_LOAD_FAILED"
    if row["state"] in {"UNKNOWN_SEND", "SENDING"}:
        return ("GLOBAL" if code in NETWORK_CODES else "SLOT"), "UNKNOWN_SEND"
    if http is not None and 400 <= http <= 599:
        return ("GLOBAL" if http >= 500 else "SLOT"), f"HTTP_{http}"
    usage, selection = read_usage(row), row.get("selection") or {}
    if usage is not None and sum(usage.values()) > CAP:
        return "SLOT", "E5C3_MEASURED_CONTEXT_EXCEEDED"
    if http == 200 and selection.get("status") == "selected" and usage is not None:
        return "VALIDATED_REMOTE", None
    if row["state"] != "INTENT":
        return "SLOT", selection.get("error_code") or code or "REQUEST_FAILED"
    return "NO_SEND", None


def request_control(rows):
    streak, stop, trace = 0, None, []
    for row in rows:
        category, reason = classify(row)
        if category == "GLOBAL":
            streak += 1
            if streak >= 2:
                stop = stop or "CONSECUTIVE_GLOBAL_FAILURES"
        elif category == "VALIDATED_REMOTE":
            streak = 0
        elif category == AUTH:
            stop = stop or AUTH
        trace.append({"job_id": row["job_id"], "attempt_id": row["attempt_id"],
                      "category": category, "reason": reason, "global_streak": streak})
    if sum(r["send_started"] for r in rows) >= HARD_CAP:
        stop = stop or BUDGET
    return stop, trace


class FinalLedger(RequestLedger):
    def __init__(self, root, *, hook=None):
        self.jobs = {s["id"] for s in continuation() if s["arm"] in REMOTE}
        self.active = None
        super().__init__(root, max_sends=HARD_CAP, hook=hook)

    def request(self, context, job_id, decision_id, transport):
        need(job_id in self.jobs and job_id == self.active, "E5C3_SEND_SLOT_OUT_OF_SCOPE")
        return super().request(context, job_id, decision_id, transport)

    def admit_request(self, job_id, decision_id):
        need(job_id == self.active and job_id in self.jobs
             and re.fullmatch(re.escape(job_id) + r"_D[0-9]{4,}", decision_id), "E5C3_SEND_SLOT_OUT_OF_SCOPE")
        rows = self.data["requests"]
        reserved = sum(r["send_started"] for r in rows)
        need(reserved < HARD_CAP and OLD_RESERVED + reserved < TOTAL_CAP, BUDGET)
        need(not any(classify(r)[1] for r in rows if r["job_id"] == job_id),
             "E5C3_FAILED_SLOT_FROZEN")
        stop, _ = request_control(rows)
        need(stop is None, stop)

    def admit_send(self, row):
        self.admit_request(row["job_id"], row["decision_id"])

    def seal_inflight(self):
        with exclusive(self.root):
            for row in self._load()["requests"]:
                if row["state"] == "SENDING":
                    row["transport"] = outcome("UNKNOWN_IN_FLIGHT", error="UNKNOWN_SEND", network_attempted=None)
                    row["transport_digest"] = digest(row["transport"])
                    self._transition(row, "UNKNOWN_SEND")


class FinalTransport(JevTransport):
    def __init__(self, config, key_file, *, timeout_s):
        need(timeout_s == TIMEOUT and config["max_retries"] == 0, "E5C3_TRANSPORT_CONFIG_CHANGED")
        super().__init__(config, api_key_file=key_file, redact_response_credentials=True, capture_http_error_body=True)
        # The public episode config remains schema-valid. Only this private HTTP client copy sets I/O timeout.
        self.config["timeout_s"] = timeout_s

    def complete(self, body):
        started = monotonic()
        try:
            return super().complete(body)
        except (IncompleteRead, RemoteDisconnected) as exc:
            stage = "response_read" if isinstance(exc, IncompleteRead) else "connection_and_headers"
            return outcome("UNKNOWN_IN_FLIGHT", latency_s=monotonic() - started,
                           error="NETWORK_OUTCOME_UNKNOWN", network_attempted=True,
                           error_stage=stage, error_code="DISCONNECTED")

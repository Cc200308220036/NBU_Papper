"""Archived asset identities and no-network E5c-final execution checks."""
from copy import deepcopy
import io
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO / "semantic_pallet_planner/scripts/tier_e"))

from semantic_pallet_planner.jev_select.config import generator_config_for
from semantic_pallet_planner.jev_select.contracts import DecisionContext, JevSelectError, canonical
from semantic_pallet_planner.jev_select.ledger import exclusive, read
from semantic_pallet_planner.jev_select.selector import bind_decision
from semantic_pallet_planner.jev_select.tier_e import audit_request_body_zero_leakage
from semantic_pallet_planner.jev_select.tier_p.wire import labels
from semantic_pallet_planner.jev_select.transport import outcome, validate_transport

from e5c3_archive import CONT_FAILURE, OLD_FAILURE, open_archive, verify_unchanged
from e5c3_config import HARD_CAP, M0, M3, M4, M5F, OLD, REMOTE, SECOND, THIRD, TOTAL_CAP, UNIFORM, continuation, guard, prepare, slot
from e5c3_control import AUTH, BUDGET, FinalLedger, FinalTransport, classify, request_control
from e5c3_live import begin_slot, drive, no_forbidden_imports, run_live
from e5c3_policy import RemotePolicy, wire_request
from e5c3_report import report


class FakeTransport:
    origin = "test_double"

    def __init__(self, mode=None, *, hook=None):
        self.mode, self.calls, self.hook = mode, 0, hook

    def complete(self, body):
        self.calls += 1
        if self.hook:
            self.hook()
        if self.mode == "timeout":
            return outcome("UNKNOWN_IN_FLIGHT", error="NETWORK_OUTCOME_UNKNOWN", network_attempted=True,
                           error_stage="connection_and_headers", error_code="TIMEOUT")
        if self.mode == "credential":
            return outcome("PROVIDER_FAILURE", error="MISSING_OR_INVALID_API_KEY",
                           error_stage="credential", error_code="MISSING_OR_INVALID_API_KEY")
        if isinstance(self.mode, int):
            return outcome("PROVIDER_FAILURE", http_status=self.mode, error=f"HTTP_{self.mode}", network_attempted=True)
        criteria = labels(body)
        choice = min(criteria)
        answer = {"type": "choice", "choice": choice, "probabilities": {key: int(key == choice) for key in criteria},
                  "confidence": 1}
        payload = {"model": body["model"], "usage": {"input_tokens": 32000 if self.mode == "oversize" else 500,
                                                    "output_tokens": 100}, "answers": {"next_action": answer}}
        return outcome("OK", canonical(payload).encode(), http_status=200)


class E5cFinalTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with guard(raw=True) as counters:
            cls.archive = open_archive()
            cls.tasks, cls.cards, cls.binding = prepare(cls.archive)
            root = REPO / OLD / slot(SECOND, M0)["id"]
            checkpoint = read(root / "checkpoint.json")
            raw = next(e["context"] for e in checkpoint["events"] if e.get("route") == "CHOICE_REQUIRED")
            cls.context = DecisionContext.from_dict(raw)
            if any(counters.values()):
                raise AssertionError(counters)
        cls.config = cls.binding["configs"][SECOND]
        cls.source = cls.tasks[SECOND]["source_group_id"]

    def new_context(self, entry, number=0):
        identifier = f"{entry['id']}_D{number:04d}"
        return bind_decision(self.context, entry["id"], identifier), identifier

    def test_archived_sha_identity_scope_and_pairing(self):
        a = self.archive
        self.assertTrue(verify_unchanged(a))
        self.assertEqual([len(i["files"]) for i in a["archives"].values()], [95, 62])
        self.assertEqual(sum(r["status"] == "TERMINATED" for r in a["rows"]), 9)
        self.assertEqual(len(a["requests"]), 63)
        self.assertEqual([(r["attempt_id"], r["job_id"]) for r in a["requests"] if r["state"] == "UNKNOWN_SEND"],
                         [("A000043", OLD_FAILURE), ("A000020", CONT_FAILURE)])
        slots = continuation()
        self.assertEqual([s["component"] for s in slots], [THIRD] * 5 + [SECOND])
        self.assertEqual([s["arm"] for s in slots], [M4, UNIFORM, M5F, M3, M0, M3])
        self.assertEqual([s["id"] for s in slots[-2:]],
                         ["E5C3_00103924__M0_F0_N_FRESH", "E5C3_00102102__M3_Bank_Text_FRESH"])
        partial_fresh = slots[-2] | {"status": "PARTIAL", "placed_items": 2, "termination": "UNKNOWN_IN_FLIGHT"}
        metrics = report(a, [partial_fresh], [], {})
        for view in ("conservative_original_matrix", "fresh_pairing"):
            self.assertEqual(metrics[view]["planned_slots"], 15)
            self.assertEqual(metrics[view]["planned_items"], 375)
        failed = metrics["historical_technical_stops_retained"]
        self.assertEqual({key: row["placed_items"] for key, row in failed.items()},
                         {CONT_FAILURE: 9, OLD_FAILURE: 3})
        self.assertEqual(metrics["fresh_retests"][CONT_FAILURE]["status"], "PARTIAL")
        self.assertEqual(metrics["fresh_retests"][OLD_FAILURE]["status"], "NOT_RUN")
        with patch("e5c3_archive.tree", return_value={}):
            with self.assertRaisesRegex(JevSelectError, "ARCHIVE_TREE_CHANGED"):
                open_archive()

    def test_original_slots_and_landed_attempt_zero_resends(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            ledger = FinalLedger(root / "requests")
            transport = FakeTransport(hook=lambda: self.assertTrue(read(ledger.path)["requests"][-1]["send_started"]))
            for row in self.archive["rows"]:
                with self.assertRaisesRegex(JevSelectError, "SEND_SLOT_OUT_OF_SCOPE"):
                    ledger.request(self.context, row["id"], "old", transport)
            self.assertEqual(transport.calls, 0)
            entry = continuation()[0]
            ledger.active = entry["id"]
            context, decision = self.new_context(entry)
            policy = RemotePolicy(self.config, entry, self.cards, self.source, ledger, transport, root)
            first = policy.select(context, decision_id=decision)
            self.assertEqual(policy.select(context, decision_id=decision).data, first.data)
            self.assertEqual(transport.calls, 1)
            with self.assertRaisesRegex(JevSelectError, "SLOT_ALREADY_STARTED"):
                begin_slot(root, entry, ledger)

    def test_budget_gate_counts_all_prior_reservations(self):
        with TemporaryDirectory() as tmp:
            ledger = FinalLedger(Path(tmp) / "requests")
            domain = continuation()[0]["id"]
            ledger.active = domain
            good = {"state": "SELECTION_SAVED", "job_id": domain, "attempt_id": "synthetic",
                    "selection": {"status": "selected"}, "transport": FakeTransport().complete(
                        self.context.data["request_body"]), "send_started": True}
            ledger.data["requests"] = [good] * (HARD_CAP - 1)
            ledger.admit_request(domain, f"{domain}_D0000")
            ledger.data["requests"].append(good)
            with self.assertRaisesRegex(JevSelectError, BUDGET):
                ledger.admit_send({"job_id": domain, "decision_id": f"{domain}_D0000"})
            self.assertEqual(request_control(ledger.data["requests"])[0], BUDGET)
            self.assertEqual(len(self.archive["requests"]) + ledger.max_sends, TOTAL_CAP)

    def test_failed_slot_freezes_and_landed_failure_reuses_without_send(self):
        entry = continuation()[0]
        for mode, category, reason in (("timeout", "GLOBAL", "UNKNOWN_SEND"), (429, "SLOT", "HTTP_429"),
                                       (503, "GLOBAL", "HTTP_503"), ("oversize", "SLOT", "E5C3_MEASURED_CONTEXT_EXCEEDED"),
                                       (401, AUTH, "HTTP_401"), (403, AUTH, "HTTP_403"),
                                       ("credential", AUTH, "LOCAL_CREDENTIAL_LOAD_FAILED")):
            with self.subTest(mode=mode), TemporaryDirectory() as tmp:
                root = Path(tmp)
                ledger = FinalLedger(root / "requests")
                ledger.active = entry["id"]
                transport = FakeTransport(mode)
                policy = RemotePolicy(self.config, entry, self.cards, self.source, ledger, transport, root)
                context, decision = self.new_context(entry)
                first = policy.select(context, decision_id=decision)
                self.assertNotEqual(first.data["status"], "selected")
                self.assertEqual(policy.select(context, decision_id=decision).data, first.data)
                self.assertEqual(classify(ledger._load()["requests"][0]), (category, reason))
                context, decision = self.new_context(entry, 1)
                with self.assertRaisesRegex(JevSelectError, "FAILED_SLOT_FROZEN"):
                    policy.select(context, decision_id=decision)
                self.assertEqual(transport.calls, 1)

    def test_two_global_failures_stop_after_independent_local_slots(self):
        config = self.binding["configs"]
        with TemporaryDirectory() as tmp, guard() as counters:
            root = Path(tmp)
            ledger = FinalLedger(root / "requests")
            started = []

            def factory(entry, settings):
                started.append(entry["id"])
                return FakeTransport("timeout" if entry == continuation()[0] else 503)

            stop = drive(root, self.tasks, self.cards, config, ledger, factory)
            self.assertEqual(stop, "CONSECUTIVE_GLOBAL_FAILURES")
            self.assertEqual(started, [s["id"] for s in continuation()[::3]])
            self.assertEqual(len(list(root.glob("*/outcome.json"))), 4)
            self.assertEqual([r["global_streak"] for r in request_control(ledger._load()["requests"])[1]], [1, 2])
            self.assertFalse(any(counters.values()))

    def test_global_reset_only_on_validated_remote(self):
        def attempt(mode, label, state="FAILED"):
            return {"state": state, "job_id": label, "attempt_id": label, "send_started": True,
                    "transport": FakeTransport(mode).complete(self.context.data["request_body"]),
                    "selection": {"status": "selected"} if state == "SELECTION_SAVED" else None}
        rows = [attempt("timeout", "s1", "UNKNOWN_SEND"), attempt(429, "s2"),
                attempt(None, "s3", "SELECTION_SAVED"), attempt(500, "s4")]
        stop, trace = request_control(rows)
        self.assertIsNone(stop)
        self.assertEqual([r["global_streak"] for r in trace], [1, 1, 0, 1])
        self.assertEqual(request_control(rows + [attempt(403, "s5")])[0], AUTH)
        self.assertEqual(request_control(rows + [attempt(503, "s5")])[0], "CONSECUTIVE_GLOBAL_FAILURES")

    def test_exclusive_and_bound_batch_prevents_second_start(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            with exclusive(root):
                with self.assertRaisesRegex(JevSelectError, "experiment_locked"):
                    run_live(root)
            (root / "batch.json").write_text("{}")
            with self.assertRaisesRegex(JevSelectError, "BATCH_ALREADY_STARTED_OR_SETTLED"):
                run_live(root)

    def test_interrupted_send_is_sealed_without_transport(self):
        def abort_at_sending(state, _):
            if state == "SENDING":
                raise KeyboardInterrupt

        with TemporaryDirectory() as tmp:
            entry = continuation()[0]
            context, decision = self.new_context(entry)
            transport = FakeTransport()
            ledger = FinalLedger(Path(tmp) / "requests", hook=abort_at_sending)
            ledger.active = entry["id"]
            with self.assertRaises(KeyboardInterrupt):
                ledger.request(context, entry["id"], decision, transport)
            ledger.seal_inflight()
            self.assertEqual(ledger._load()["requests"][0]["state"], "UNKNOWN_SEND")
            self.assertEqual(transport.calls, 0)

    def test_actual_http_timeout_and_redaction(self):
        secret = "fake-sensitive-value-unit"
        body, _ = wire_request(self.context, M0, [], generator_config_for(self.config),
                               self.source, self.config["max_request_bytes"])
        transport = FinalTransport(self.config, REPO / "synthetic-placeholder", timeout_s=self.binding["timeout_s"])
        self.assertEqual(self.config["timeout_s"], 30.0)
        error_body = canonical({"error": {"code": "internal_server_error", "message": secret}}).encode()
        http_error = HTTPError(self.config["endpoint"], 503, "synthetic", {}, io.BytesIO(error_body))
        with guard() as counters, patch("semantic_pallet_planner.jev_select.transport.credential", return_value=secret), \
                patch("urllib.request.build_opener") as opener:
            opener.return_value.open.side_effect = http_error
            response = transport.complete(body)
            self.assertEqual(opener.return_value.open.call_args.kwargs["timeout"], 90.0)
            self.assertEqual(opener.return_value.open.call_count, 1)
            self.assertEqual(response["http_status"], 503)
            self.assertNotIn(secret.encode(), validate_transport(response))
            self.assertTrue(transport.capture_http_error_body and transport.redact_response_credentials)
            opener.return_value.open.side_effect = None
            callback = opener.return_value.open.return_value.__enter__.return_value
            callback.status = 200
            callback.read.return_value = canonical({"echo": secret}).encode()
            self.assertEqual(validate_transport(transport.complete(body)), b"")
            self.assertFalse(any(counters.values()))

    def test_public_semantic_only_and_formal_guard(self):
        generator = generator_config_for(self.config)
        reference, base = wire_request(self.context, M0, [], generator, self.source, self.config["max_request_bytes"])
        for arm in REMOTE:
            wire, audit = wire_request(self.context, arm, self.cards, generator, self.source, self.config["max_request_bytes"])
            self.assertEqual(audit["format"], "compact_ancestors_v1")
            self.assertEqual(wire["questions"], reference["questions"])
            self.assertEqual(audit["public_binding"], base["public_binding"])
            expected = [next(c["semantic_layer"] for c in self.cards if c["card_id"] == i)
                        for i in audit["text_card_ids"]]
            self.assertEqual(wire["state"]["memories"], expected)
            self.assertLessEqual(len(expected), 3 if arm == M3 else 0)
        for key in ("future_orders", "stability_monitor"):
            mutated = deepcopy(reference)
            mutated["state"][key] = []
            with self.assertRaises(ValueError):
                audit_request_body_zero_leakage(mutated, expected_criteria_labels=list(self.context.data["criteria"]),
                                                reference_no_memory_body=reference)
        with guard() as counts:
            with self.assertRaises(PermissionError):
                (REPO / "EXP_TIER_P_synthetic_probe").open()
            self.assertEqual(counts["blocked_formal"], 1)
        self.assertTrue(no_forbidden_imports())

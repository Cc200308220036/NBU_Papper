"""E5c continuation checks with archived contexts and synthetic responses."""
import ast
from copy import deepcopy
import io
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

REPO = Path(__file__).resolve().parents[3]
SCRIPTS = REPO / "semantic_pallet_planner/scripts/tier_e"
sys.path.insert(0, str(SCRIPTS))

from semantic_pallet_planner.jev_select.config import generator_config_for
from semantic_pallet_planner.jev_select.contracts import DecisionContext, JevSelectError, canonical
from semantic_pallet_planner.jev_select.ledger import read
from semantic_pallet_planner.jev_select.selector import bind_decision
from semantic_pallet_planner.jev_select.tier_e import audit_request_body_zero_leakage
from semantic_pallet_planner.jev_select.transport import JevTransport, outcome, validate_transport

from e5c2_archive import OLD_FAILURE, TREE_SHA, open_archive
from e5c2_config import HARD_CAP, M0, M3, M4, OLD, OUT, REMOTE, SECOND, THIRD, TOTAL_CAP, continuation, guard, prepare, slot
from e5c2_live import ContinuationLedger, DryTransport, drive, forbidden_factory
from e5c2_policy import RemotePolicy, wire_request
from e5c2_report import report


class FakeTransport(DryTransport):
    def __init__(self, mode=None):
        self.mode, self.calls = mode, 0

    def complete(self, body):
        self.calls += 1
        if self.mode == "UNKNOWN_SEND":
            return outcome("UNKNOWN_IN_FLIGHT", error="NETWORK_OUTCOME_UNKNOWN", network_attempted=True)
        if isinstance(self.mode, int):
            return outcome("PROVIDER_FAILURE", http_status=self.mode, error=f"HTTP_{self.mode}", network_attempted=True)
        response = super().complete(body)
        if self.mode == "oversize":
            raw = validate_transport(response).replace(b'"input_tokens":500', b'"input_tokens":32000')
            return outcome("OK", raw, http_status=200)
        return response


class E5cContinuationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with guard(raw=True):
            cls.archive = open_archive()
            cls.tasks, cls.cards, cls.binding = prepare(cls.archive)
            root = REPO / OLD / slot(SECOND, M0)["id"]
            checkpoint = read(root / "checkpoint.json")
            raw = next(e["context"] for e in checkpoint["events"] if e.get("route") == "CHOICE_REQUIRED")
            cls.context = DecisionContext.from_dict(raw)
        cls.config = cls.binding["configs"][SECOND]
        cls.source = cls.tasks[SECOND]["source_group_id"]

    def new_context(self, entry, number=0):
        decision = f"{entry['id']}_D{number:04d}"
        return bind_decision(self.context, entry["id"], decision), decision

    def test_archived_sha_links_and_failure(self):
        archive = self.archive
        self.assertEqual(archive["sha"], TREE_SHA)
        self.assertEqual(len(archive["files"]), 95)
        self.assertEqual(sum(row["status"] == "TERMINATED" for row in archive["rows"]), 6)
        self.assertEqual(len(archive["requests"]), 43)
        self.assertEqual([r["state"] for r in archive["requests"]].count("UNKNOWN_SEND"), 1)
        last = archive["requests"][-1]
        self.assertEqual((last["attempt_id"], last["job_id"]), ("A000043", OLD_FAILURE))
        with patch("e5c2_archive.tree", return_value={}):
            with self.assertRaisesRegex(JevSelectError, "ARCHIVE_TREE_CHANGED"):
                open_archive()

    def test_sequence_and_separate_pairing(self):
        slots = continuation()
        self.assertEqual([s["component"] for s in slots], [SECOND] * 3 + [THIRD] * 5 + [SECOND])
        self.assertEqual([s["arm"] for s in slots], [
            M4, "Uniform_Bank_PoE_v4", "M5f_v3_LookaheadTopDown", M0, M4, M3,
            "Uniform_Bank_PoE_v4", "M5f_v3_LookaheadTopDown", M3,
        ])
        self.assertEqual(slots[-1]["id"], "E5C2_00102102__M3_Bank_Text_FRESH")
        self.assertTrue({s["id"] for s in slots}.isdisjoint(r["id"] for r in self.archive["rows"]))
        metrics = report(self.archive, [], [], {})
        self.assertEqual(metrics["conservative_original_matrix"]["planned_items"], metrics["fresh_pairing"]["planned_items"])
        self.assertEqual(metrics["conservative_original_matrix"]["planned_slots"], 15)
        self.assertEqual(metrics["historical_technical_stop_retained"]["placed_items"], 3)
        self.assertEqual(metrics["fresh_retest"]["placed_items"], "NOT_RUN")

    def test_old_slots_refuse_and_new_response_reuses(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            transport = FakeTransport()
            ledger = ContinuationLedger(root / "requests")
            for row in self.archive["rows"]:
                with self.assertRaisesRegex(JevSelectError, "SEND_SLOT_OUT_OF_SCOPE"):
                    ledger.request(self.context, row["id"], "old", transport)
            self.assertEqual(transport.calls, 0)
            entry = continuation()[0]
            context, decision = self.new_context(entry)
            policy = RemotePolicy(self.config, entry, self.cards, self.source, ledger, transport, root)
            a = policy.select(context, decision_id=decision)
            b = policy.select(context, decision_id=decision)
            self.assertEqual(a.data, b.data)
            self.assertEqual(transport.calls, 1)
            self.assertEqual(len(ledger._load()["requests"]), 1)

    def test_budget_hard_cap_including_prior_unknown(self):
        with TemporaryDirectory() as tmp:
            ledger = ContinuationLedger(Path(tmp) / "requests")
            domain = continuation()[0]["id"]
            frozen = {"state": "SELECTION_SAVED", "transport": None, "send_started": True}
            ledger.data["requests"] = [frozen] * (HARD_CAP - 1)
            ledger.admit_request(domain, f"{domain}_D0000")
            ledger.data["requests"].append(frozen)
            with self.assertRaisesRegex(JevSelectError, "BUDGET_EXHAUSTED"):
                ledger.admit_send({"job_id": domain, "decision_id": f"{domain}_D0000"})
            self.assertEqual(len(self.archive["requests"]) + ledger.max_sends, TOTAL_CAP)

    def test_protective_stops_block_following_requests_and_recovery(self):
        entry = continuation()[0]
        for mode, stop in (("UNKNOWN_SEND", "UNKNOWN_SEND"), (429, "HTTP_429"), (503, "HTTP_503"),
                           ("oversize", "E5C2_MEASURED_CONTEXT_EXCEEDED")):
            with self.subTest(mode=mode), TemporaryDirectory() as tmp:
                root = Path(tmp)
                ledger = ContinuationLedger(root / "requests")
                transport = FakeTransport(mode)
                policy = RemotePolicy(self.config, entry, self.cards, self.source, ledger, transport, root)
                context, decision = self.new_context(entry)
                self.assertNotEqual(policy.select(context, decision_id=decision).data["status"], "selected")
                context, decision = self.new_context(entry, 1)
                with self.assertRaisesRegex(JevSelectError, "TECHNICAL_STOP_LATCHED"):
                    policy.select(context, decision_id=decision)
                self.assertEqual(transport.calls, 1)
                reopened = ContinuationLedger(root / "requests")
                self.assertEqual(drive(root, {}, [], {}, reopened, forbidden_factory), stop)

    def test_interrupted_send_is_sealed_unknown(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            entry = continuation()[0]
            context, decision = self.new_context(entry)
            transport = FakeTransport()

            def abort_at_sending(state, _):
                if state == "SENDING":
                    raise KeyboardInterrupt

            ledger = ContinuationLedger(root / "requests", hook=abort_at_sending)
            with self.assertRaises(KeyboardInterrupt):
                ledger.request(context, entry["id"], decision, transport)
            self.assertEqual(transport.calls, 0)
            self.assertEqual(ContinuationLedger(root / "requests").recover_stop(), "UNKNOWN_SEND")
            self.assertEqual(ledger._load()["requests"][0]["state"], "UNKNOWN_SEND")

    def test_public_wire_is_semantic_only_and_compact(self):
        generator = generator_config_for(self.config)
        context, _ = self.new_context(continuation()[-1])
        naked, base = wire_request(context, M0, self.cards, generator, self.source, self.config["max_request_bytes"])
        for arm in REMOTE:
            wire, audit = wire_request(context, arm, self.cards, generator, self.source, self.config["max_request_bytes"])
            self.assertEqual(audit["format"], "compact_ancestors_v1")
            self.assertEqual(wire["questions"], naked["questions"])
            self.assertEqual(audit["public_binding"], base["public_binding"])
            expected = [next(c["semantic_layer"] for c in self.cards if c["card_id"] == i)
                        for i in audit["text_card_ids"]]
            self.assertEqual(wire["state"]["memories"], expected)
            self.assertLessEqual(len(expected), 3 if arm == M3 else 0)
        reference = deepcopy(naked)
        naked["state"]["future_orders"] = []
        with self.assertRaises((JevSelectError, ValueError)):
            audit_request_body_zero_leakage(naked, expected_criteria_labels=list(self.context.data["criteria"]),
                                            reference_no_memory_body=reference)

    def test_redaction_and_http_error_capture_without_network(self):
        secret = "fake-sensitive-value-unit"
        body, _ = wire_request(self.context, M0, [], generator_config_for(self.config),
                               self.source, self.config["max_request_bytes"])
        transport = JevTransport(self.config, redact_response_credentials=True, capture_http_error_body=True)
        with guard(), patch("semantic_pallet_planner.jev_select.transport.credential", return_value=secret):
            with patch("urllib.request.build_opener") as opener:
                raw = canonical({"error": {"message": secret}}).encode()
                opener.return_value.open.side_effect = HTTPError("", 429, "", {}, io.BytesIO(raw))
                saved = transport.complete(body)
                self.assertEqual(saved["http_status"], 429)
                self.assertNotIn(secret.encode(), validate_transport(saved))
                opener.return_value.open.side_effect = None
                stream = opener.return_value.open.return_value.__enter__.return_value
                stream.status, stream.read.return_value = 200, raw
                self.assertEqual(validate_transport(transport.complete(body)), b"")

    def test_no_direct_monitor_import_or_formal_data_access(self):
        for path in SCRIPTS.glob("e5c2_*.py"):
            for node in ast.walk(ast.parse(path.read_text())):
                if isinstance(node, ast.ImportFrom):
                    self.assertNotIn("stability", (node.module or "").split("."))
                    self.assertFalse((node.module or "").startswith("e5c_"))
                elif isinstance(node, ast.Import):
                    self.assertTrue(all("stability" not in alias.name.split(".") for alias in node.names))
        with guard() as counts:
            for name in ("Pool1_fake", "EXP_TIER_P_fake"):
                with self.assertRaises(PermissionError):
                    (REPO / OUT / name / "fabricated.json").open()
            self.assertEqual(counts["blocked_formal"], 2)


if __name__ == "__main__":
    unittest.main()

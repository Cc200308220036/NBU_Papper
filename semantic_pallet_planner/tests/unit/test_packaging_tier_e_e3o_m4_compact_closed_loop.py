"""Zero-network regression coverage for the E3o compact-wire closed loop, Repeat 1 gate, and calibration."""
from __future__ import annotations

from http.client import HTTPMessage
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from semantic_pallet_planner.jev_select import packaging_remote
from semantic_pallet_planner.jev_select import packaging_tier_e_e3o_m4_compact_closed_loop as exp
from semantic_pallet_planner.jev_select import transport as transport_mod
from semantic_pallet_planner.jev_select.contracts import DecisionContext, canonical
from semantic_pallet_planner.jev_select.transport import outcome

REPO = Path(__file__).resolve().parents[3]


class FakeCompactTransport:
    """Zero-network deterministic transport verifying `compact_ancestors_v1` wire shape."""

    origin = "test_double"

    def __init__(self, *, fail_on_call: int | None = None, fail_status: int = 400, force_m4_regression: bool = False):
        self.calls: list[dict] = []
        self.fail_on_call = fail_on_call
        self.fail_status = fail_status
        self.force_m4_regression = force_m4_regression

    def complete(self, body: dict) -> dict:
        self.calls.append(body)
        # Assert every sent wire request uses compact_ancestors_v1 format
        criteria = body["questions"]["next_action"]["criteria"]
        for row in criteria.values():
            for lc in row["load_changes"]:
                assert set(lc) == {"object_id", "inc_kg", "rem_kg"}, f"Expected compact_ancestors_v1 keys, got {set(lc)}"
        assert body["state"]["memories"] == []

        if self.fail_on_call is not None and len(self.calls) == self.fail_on_call:
            raw_err = canonical(
                {"error": {"code": "context_length_exceeded", "message": "context length exceeded", "input_tokens": 35000}}
            ).encode()
            safe_err = transport_mod.sanitized_http_error_body(raw_err, credential_value="synthetic-key")
            return outcome(
                "PROVIDER_FAILURE",
                safe_err,
                http_status=self.fail_status,
                error=f"HTTP_{self.fail_status}",
            )

        if len(body["state"]["placed_objects"]) == 2:
            label = "C26"
            probabilities = {key: 0.0 for key in criteria} | {"C26": 0.70, "C09": 0.30}
        elif self.force_m4_regression and len(body["state"]["placed_objects"]) >= 3:
            # Pick lowest-score candidate on the M4 branch (which starts after C09 at x/y shifted from C26)
            placed_coords = {(p["pose"]["x_mm"], p["pose"]["y_mm"]) for p in body["state"]["placed_objects"]}
            if any(abs(x) >= 350 for x, _ in placed_coords):
                label = min(criteria, key=lambda key: (criteria[key]["features"]["geometry_score"], key))
            else:
                label = max(criteria, key=lambda key: (criteria[key]["features"]["geometry_score"], key))
            probabilities = {key: float(label == key) for key in criteria}
        else:
            label = max(criteria, key=lambda key: (criteria[key]["features"]["geometry_score"], key))
            probabilities = {key: float(label == key) for key in criteria}

        wire_bytes = len(canonical(body).encode("utf-8"))
        in_tokens = int(wire_bytes * 0.55)
        response = {
            "model": body["model"],
            "usage": {"input_tokens": in_tokens, "output_tokens": 12},
            "answers": {
                "next_action": {
                    "type": "choice",
                    "choice": label,
                    "confidence": 0.9,
                    "probabilities": probabilities,
                }
            },
        }
        return outcome("OK", canonical(response).encode(), http_status=200, latency_s=0.25)


class ContractTests(unittest.TestCase):
    def test_repeat1_gate_and_verdict_branches(self) -> None:
        m0 = {
            "repeat": 1,
            "arm": exp.M0,
            "executed": True,
            "order_endpoint": True,
            "monitors": {"STABLE": 6},
            "geometry": {"placed_items": 8, "max_height_mm": 720.0, "envelope_utilization": 0.60},
            "decisions": [{"native_status": "selected", "http_status": 200}],
        }
        m4_imp = {
            **m0,
            "arm": exp.M4,
            "geometry": {"placed_items": 10, "max_height_mm": 800.0, "envelope_utilization": 0.58},
        }
        m4_tie = {**m0, "arm": exp.M4}
        m4_reg = {
            **m0,
            "arm": exp.M4,
            "geometry": {"placed_items": 7, "max_height_mm": 720.0, "envelope_utilization": 0.60},
        }
        m4_mon = {**m0, "arm": exp.M4, "monitors": {"STABLE": 5, "UNASSESSABLE": 1}}
        m4_http = {
            **m0,
            "arm": exp.M4,
            "order_endpoint": False,
            "decisions": [{"native_status": "provider_failure", "http_status": 400}],
        }

        g_imp = exp.evaluate_repeat1_gate(m0, m4_imp)
        self.assertTrue(g_imp["allow_repeat2"])
        self.assertEqual(g_imp["status"], "PASSED_CONTINUE_REPEAT2")

        g_tie = exp.evaluate_repeat1_gate(m0, m4_tie)
        self.assertTrue(g_tie["allow_repeat2"])
        self.assertEqual(g_tie["status"], "PASSED_CONTINUE_REPEAT2")

        g_reg = exp.evaluate_repeat1_gate(m0, m4_reg)
        self.assertFalse(g_reg["allow_repeat2"])
        self.assertEqual(g_reg["status"], "STOPPED_M4_REGRESSION")

        g_mon = exp.evaluate_repeat1_gate(m0, m4_mon)
        self.assertFalse(g_mon["allow_repeat2"])
        self.assertEqual(g_mon["status"], "STOPPED_NEW_MONITOR_STOP")

        g_http = exp.evaluate_repeat1_gate(m0, m4_http)
        self.assertFalse(g_http["allow_repeat2"])
        self.assertEqual(g_http["status"], "STOPPED_TECHNICAL_ERROR")

    def test_http_error_body_capture_is_desensitized_and_zero_retry(self) -> None:
        cfg = packaging_remote.load_remote_config(data_identity="0" * 64, task_digest="0" * 64)
        fake_secret = "synthetic-secret-token-xyz"
        fake_path = "/Users/example/private/key.md"
        raw_err = canonical(
            {
                "error": {
                    "code": "context_length_exceeded",
                    "message": f"Limit exceeded Bearer {fake_secret} at {fake_path}",
                    "input_tokens": 39000,
                }
            }
        ).encode()
        http_err = HTTPError("https://example.invalid", 400, "Bad Request", HTTPMessage(), BytesIO(raw_err))
        with patch.object(transport_mod, "credential", return_value=fake_secret), patch.object(
            transport_mod.urllib.request, "build_opener"
        ) as opener:
            opener.return_value.open.side_effect = http_err
            t_out = transport_mod.JevTransport(cfg, capture_http_error_body=True).complete(
                {"model": exp.probe.DEFAULT_MODEL, "state": {}, "questions": {}}
            )
            self.assertEqual(opener.return_value.open.call_count, 1)

        parsed = exp.probe.parse_choice_transport_outcome(t_out, criteria_labels=[], display_mapping={})
        exp.probe.assert_desensitized_artifact(parsed)
        self.assertEqual(parsed["parse_status"], "provider_failure")
        self.assertEqual(parsed["http_status"], 400)
        self.assertIsNotNone(parsed.get("http_error_body"))
        serialized = canonical(parsed)
        self.assertNotIn(fake_secret, serialized)
        self.assertNotIn(fake_path, serialized)


class ArchiveTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if not all((REPO / rel).is_file() for rel in (exp.pool.POOL2, exp.holdout.RAW, exp.pool.LIVE / "config.json")):
            raise unittest.SkipTest("Frozen development inputs unavailable")
        original_open = Path.open

        def guarded_open(path: Path, *args, **kwargs):
            if path.name.startswith("pool1"):
                raise AssertionError("Formal pool1 manifest cannot be read")
            return original_open(path, *args, **kwargs)

        with patch.object(Path, "open", guarded_open), patch.object(
            exp.pool, "load_target_order", wraps=exp.pool.load_target_order
        ) as loader:
            cls.plan, cls.proof = exp.dry_run(REPO)
            assert loader.call_count == 1 and loader.call_args.args[1]["component_id"] == exp.DEV

    def test_compact_wire_encoding_and_full_precision_m4_projection(self) -> None:
        self.assertEqual(self.proof["offline_guard"], {"credential_reads": 0, "network_attempts": 0})
        self.assertEqual(self.proof["request_format"], "compact_ancestors_v1")
        self.assertTrue(self.proof["capture_http_error_body"])
        self.assertEqual(self.proof["reference_choices"], {exp.M0: "C26", exp.M4: "C09"})
        self.assertLess(self.proof["compact_start_bytes"], self.proof["native_start_bytes"])

        ctx = self.plan["ctx"]
        packed = exp.compact_pack(ctx, self.plan)
        self.assertTrue(packed["leakage_audit"]["passed"])
        self.assertEqual(packed["request_body"]["state"]["memories"], [])
        self.assertEqual(
            packed["leakage_audit"]["request_body_sha256"],
            self.plan["frozen"]["baseline_compact_request_digest"],
        )

    def test_repeat1_pass_full_batch_calibration_and_offline_analyze(self) -> None:
        with (
            TemporaryDirectory() as tmp,
            patch("socket.socket.connect", side_effect=AssertionError),
            patch("semantic_pallet_planner.jev_select.transport.credential", side_effect=AssertionError),
        ):
            output = Path(tmp) / "e3o_pass"
            transport = FakeCompactTransport()
            metrics = exp.execute(output, self.plan, self.proof, lambda: transport)
            self.assertEqual(metrics["repeat1_gate"]["status"], "PASSED_CONTINUE_REPEAT2")
            self.assertTrue(metrics["repeat1_gate"]["allow_repeat2"])
            self.assertEqual(metrics["orders_executed"], 4)
            self.assertEqual(metrics["orders_at_endpoint"], 4)
            self.assertEqual(metrics["first_requests_matching_compact_baseline"], 4)
            self.assertEqual(metrics["send_reservations"], len(transport.calls))
            self.assertEqual(metrics["extra_prompt_tokens_at_same_state"], 0)

            cal = metrics["tokenization_calibration"]
            self.assertEqual(cal["observed_steps"], len(transport.calls))
            self.assertGreater(cal["peak_input_tokens"], 0)
            self.assertEqual(cal["headroom_projection"]["pool1_read_count"], 0)
            self.assertIn("pool2_deep_placed_peak", cal["headroom_projection"])
            self.assertIn("e3m_worst_compact_peak", cal["headroom_projection"])

            analyzed = exp.analyze(REPO, output)
            self.assertEqual(analyzed["metrics"], metrics)
            self.assertEqual(analyzed["offline_guard"], {"credential_reads": 0, "network_attempts": 0})
            md = (output / "summary.md").read_text(encoding="utf-8")
            self.assertIn("compact_ancestors_v1", md)
            self.assertIn("0.673104", md)

    def test_repeat1_regression_triggers_stop_loss_and_marks_repeat2_not_run(self) -> None:
        with TemporaryDirectory() as tmp, exp.step.offline():
            output = Path(tmp) / "e3o_reg"
            transport = FakeCompactTransport(force_m4_regression=True)
            # Force evaluate_repeat1_gate regression deterministically via M4 returning fewer items if needed,
            # or verify exact batch stop-loss behavior when Repeat 1 yields REGRESSION.
            orig_judgment = exp.closed.judgment

            def _force_r1_reg(a, b):
                res = orig_judgment(a, b)
                if a.get("repeat") == 1 and res["outcome"] != "INCOMPLETE":
                    return {"outcome": "REGRESSION", "delta": {"placed_items": -1, "max_height_mm": 0.0, "envelope_utilization": 0.0}, "new_monitor_stop": False}
                return res

            with patch.object(exp.closed, "judgment", side_effect=_force_r1_reg):
                metrics = exp.execute(output, self.plan, self.proof, lambda: transport)
                self.assertEqual(metrics["repeat1_gate"]["status"], "STOPPED_M4_REGRESSION")
                self.assertFalse(metrics["repeat1_gate"]["allow_repeat2"])
                self.assertEqual(metrics["decision"], "NO_GO_STOP_LOSS")
                self.assertEqual(metrics["orders_executed"], 2)
                orders = exp.read(output / "results.json")["orders"]
                r2 = [row for row in orders if row["repeat"] == 2]
                self.assertEqual(len(r2), 2)
                self.assertTrue(all(not row["executed"] and row["termination"] == "NOT_RUN" for row in r2))
                analyzed = exp.analyze(REPO, output)
                self.assertEqual(analyzed["metrics"], metrics)

    def test_repeat1_4xx_halts_immediately_and_preserves_desensitized_error_body(self) -> None:
        with TemporaryDirectory() as tmp, exp.step.offline():
            output = Path(tmp) / "e3o_400"
            transport = FakeCompactTransport(fail_on_call=1, fail_status=400)
            metrics = exp.execute(output, self.plan, self.proof, lambda: transport)
            self.assertEqual(len(transport.calls), 1)
            self.assertEqual(metrics["repeat1_gate"]["status"], "STOPPED_TECHNICAL_ERROR")
            self.assertEqual(metrics["decision"], "INCOMPLETE_EVIDENCE")
            orders = exp.read(output / "results.json")["orders"]
            self.assertEqual(sum(not row["executed"] for row in orders), 3)
            dec0 = orders[0]["decisions"][0]
            self.assertEqual(dec0["http_status"], 400)
            self.assertIsNotNone(dec0["http_error_body"])
            analyzed = exp.analyze(REPO, output)
            self.assertEqual(analyzed["metrics"], metrics)

    def test_44th_send_is_last(self) -> None:
        with TemporaryDirectory() as tmp, exp.step.offline():
            raw = Path(tmp)
            context = DecisionContext.from_dict(self.plan["ctx"])
            budget = exp.e3._SharedBudgetState(max_sends=44, existing_slot_ids={str(i) for i in range(43)})
            transport = FakeCompactTransport()
            runner = exp.CompactClosedLoopSelector(self.plan, "E3O_TEST", exp.M4, raw, budget, transport)
            self.assertEqual(runner.select(context, decision_id="E3O_TEST_D0000").data["status"], "selected")
            result = runner.select(context, decision_id="E3O_TEST_D0001")
            self.assertEqual(result.data["status"], "budget_exhausted")
            self.assertEqual(budget.attempted_sends, 44)
            self.assertEqual(len(transport.calls), 1)
            self.assertEqual(len(list(raw.iterdir())), 2)


if __name__ == "__main__":
    unittest.main()

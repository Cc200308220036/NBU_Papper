"""Zero-network regression coverage for the E3m closed loop."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from semantic_pallet_planner.jev_select import packaging_tier_e_e3m_m4_closed_loop as exp
from semantic_pallet_planner.jev_select.contracts import DecisionContext, canonical
from semantic_pallet_planner.jev_select.transport import outcome

REPO = Path(__file__).resolve().parents[3]


class FakeTransport:
    origin = "test_double"

    def __init__(self, fail=False):
        self.calls = []
        self.fail = fail

    def complete(self, body):
        self.calls.append(body)
        if self.fail:
            return outcome("PROVIDER_FAILURE", http_status=429, error="HTTP_429")
        criteria = body["questions"]["next_action"]["criteria"]
        if len(body["state"]["placed_objects"]) == 2:
            label = "C26"
            probabilities = {key: 0.0 for key in criteria} | {"C26": .70, "C09": .30}
        else:
            label = max(criteria, key=lambda key: criteria[key]["features"]["geometry_score"])
            probabilities = {key: float(label == key) for key in criteria}
        response = {"model": body["model"], "usage": {"input_tokens": 100, "output_tokens": 10},
                    "answers": {"next_action": {"type": "choice", "choice": label, "confidence": .9,
                                                "probabilities": probabilities}}}
        return outcome("OK", canonical(response).encode(), http_status=200, latency_s=.25)


class ContractTests(unittest.TestCase):
    def test_source_allowlist(self):
        guard = exp.ablation.authorize_development
        guard(exp.DEV, ["formal"], [exp.DEV], {"old"})
        for cid, formal, history in ((exp.DEV, [exp.DEV], set()), (exp.DEV, [], {exp.DEV}),
                                     ("other", [], set())):
            with self.assertRaises(exp.probe.TierEProbeError):
                guard(cid, formal, [cid], history)

    def test_unassessable_or_unstable_cannot_commit_or_mutate(self):
        stop = {"event": "STOP", "action": None, "before": {"placed": 2}, "after": {"placed": 2}}
        for status in ("UNSTABLE", "UNASSESSABLE", "ERROR"):
            event = stop | {"monitor": {"status": status}}
            exp.assert_post_monitor_contract(event)
            with self.assertRaisesRegex(exp.probe.TierEProbeError, "REFUSED_ACTION"):
                exp.assert_post_monitor_contract(event | {"action": {"candidate": "C09"}})
            with self.assertRaisesRegex(exp.probe.TierEProbeError, "REFUSED_ACTION"):
                exp.assert_post_monitor_contract(event | {"after": {"placed": 3}})

    def test_preregistered_pair_judgment(self):
        a = {"order_endpoint": True, "monitors": {"STABLE": 4},
             "geometry": {"placed_items": 8, "max_height_mm": 760, "envelope_utilization": .60}}
        self.assertEqual(exp.judgment(a, a)["outcome"], "TIE")
        self.assertEqual(exp.judgment(a, a | {"geometry": a["geometry"] | {"placed_items": 9}})["outcome"], "IMPROVED")
        self.assertEqual(exp.judgment(a, a | {"geometry": a["geometry"] | {"max_height_mm": 700}})["outcome"], "IMPROVED")
        tradeoff = a | {"geometry": a["geometry"] | {"max_height_mm": 700, "envelope_utilization": .59}}
        self.assertEqual(exp.judgment(a, tradeoff)["outcome"], "REGRESSION")
        self.assertEqual(exp.judgment(a, a | {"monitors": {"UNASSESSABLE": 1}})["outcome"], "REGRESSION")
        self.assertEqual(exp.judgment(a, {"order_endpoint": False})["outcome"], "INCOMPLETE")


class ArchiveTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not all((REPO / rel).is_file() for rel in (exp.pool.POOL2, exp.holdout.RAW, exp.pool.LIVE / "config.json")):
            raise unittest.SkipTest("Frozen development inputs unavailable")
        original_open = Path.open

        def guarded_open(path, *args, **kwargs):
            if path.name.startswith("pool1"):
                raise AssertionError("Formal manifest cannot be read")
            return original_open(path, *args, **kwargs)

        with patch.object(Path, "open", guarded_open), patch.object(
                exp.pool, "load_target_order", wraps=exp.pool.load_target_order) as loader:
            cls.plan, cls.proof = exp.dry_run(REPO)
            assert loader.call_count == 1 and loader.call_args.args[1]["component_id"] == exp.DEV

    def test_frozen_choice_requests_are_native_and_projection_is_local(self):
        self.assertEqual(self.proof["offline_guard"], {"credential_reads": 0, "network_attempts": 0})
        self.assertEqual(self.proof["reference_choices"], {exp.M0: "C26", exp.M4: "C09"})
        ctx = self.plan["ctx"]
        native = exp.public_pack(ctx, self.plan)
        self.assertEqual(native["request_body"], ctx["request_body"])
        self.assertEqual(native["request_body"]["state"]["memories"], [])
        label, gate = exp.choose_after_response(ctx, self.plan, exp.M4, "C09", dict.fromkeys(ctx["criteria"], 0))
        self.assertEqual(label, "C09")
        self.assertEqual(gate["projection"], "PASS_THROUGH")

    def test_whole_batch_offline_reconstruction(self):
        with (
            TemporaryDirectory() as tmp,
            patch("socket.socket.connect", side_effect=AssertionError),
            patch("semantic_pallet_planner.jev_select.transport.credential", side_effect=AssertionError),
        ):
            output = Path(tmp) / "result"
            transport = FakeTransport()
            metrics = exp.execute(output, self.plan, self.proof, lambda: transport)
            self.assertGreaterEqual(len(transport.calls), 4)
            self.assertEqual(metrics["orders_at_endpoint"], 4)
            self.assertEqual(metrics["first_requests_matching_native"], 4)
            self.assertEqual(metrics["send_reservations"], len(transport.calls))
            analyzed = exp.analyze(REPO, output)
            self.assertEqual(analyzed["metrics"], metrics)
            self.assertEqual(analyzed["offline_guard"], {"credential_reads": 0, "network_attempts": 0})

    def test_429_halts_the_batch_and_replay_does_not_send(self):
        with TemporaryDirectory() as tmp, exp.step.offline():
            transport = FakeTransport(fail=True)
            output = Path(tmp) / "result"
            metrics = exp.execute(output, self.plan, self.proof, lambda: transport)
            self.assertEqual(len(transport.calls), 1)
            self.assertEqual(metrics["network_attempts"], 0)
            self.assertEqual(metrics["decision"], "INCOMPLETE_EVIDENCE")
            self.assertEqual(sum(not row["executed"] for row in exp.read(output / "results.json")["orders"]), 3)
            self.assertEqual(exp.analyze(REPO, output)["metrics"], metrics)

    def test_44th_send_is_last(self):
        with TemporaryDirectory() as tmp, exp.step.offline():
            raw = Path(tmp)
            context = DecisionContext.from_dict(self.plan["ctx"])
            b = exp.e3._SharedBudgetState(max_sends=44, existing_slot_ids={str(i) for i in range(43)})
            transport = FakeTransport()
            runner = exp.ClosedLoopSelector(self.plan, "E3M_TEST", exp.M4, raw, b, transport)
            self.assertEqual(runner.select(context, decision_id="E3M_TEST_D0000").data["status"], "selected")
            result = runner.select(context, decision_id="E3M_TEST_D0001")
            self.assertEqual(result.data["status"], "budget_exhausted")
            self.assertEqual(b.attempted_sends, 44)
            self.assertEqual(len(transport.calls), 1)
            self.assertEqual(len(list(raw.iterdir())), 2)


if __name__ == "__main__":
    unittest.main()

"""Zero-network tests for E3k's frozen three-arm experiment."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from semantic_pallet_planner.jev_select import packaging_tier_e_e3k_m3v2_ablation as exp
from semantic_pallet_planner.jev_select.contracts import canonical
from semantic_pallet_planner.jev_select.transport import outcome

REPO = Path(__file__).resolve().parents[3]


class FakeTransport:
    origin = "test_double"

    def __init__(self, labels=(), *, fail=False):
        self.calls = 0
        self.labels = iter(labels)
        self.fail = fail

    def complete(self, body):
        self.calls += 1
        if self.fail:
            return outcome("PROVIDER_FAILURE", http_status=429, error="HTTP_429")
        label = next(self.labels)
        answer = {"type": "choice", "choice": label, "confidence": 1.0,
                  "probabilities": {key: float(key == label) for key in exp.design.question_criteria(body)}}
        payload = {"model": body["model"], "answers": {"next_action": answer}}
        return outcome("OK", canonical(payload).encode(), http_status=200)


class ContractTests(unittest.TestCase):
    def test_formal_history_and_other_development_sources_are_blocked(self):
        exp.authorize_development(exp.DEV, ["formal"], [exp.DEV], {"old"})
        for formal, history in (([exp.DEV], {"old"}), (["formal"], {exp.DEV})):
            with self.assertRaisesRegex(exp.probe.TierEProbeError, "E3K_FORMAL_OR_HISTORICAL_OVERLAP"):
                exp.authorize_development(exp.DEV, formal, [exp.DEV], history)
        with self.assertRaisesRegex(exp.probe.TierEProbeError, "UNAUTHORIZED_E3K"):
            exp.authorize_development("other", ["formal"], ["other"], {"old"})

    def test_dual_flip_threshold_and_decision(self):
        base = {"status": "selected", "choice": "C01", "probabilities": {"C01": .60, "C02": .40},
                "v2": {"status": "STABLE"}, "top_margin": .20}
        variant = base | {"choice": "C02", "probabilities": {"C01": .40, "C02": .60}}
        target = {"strict": set(), "broad": {("C01", "C02")}, "fit": {"C01": set(), "C02": {"B1"}},
                  "enriched": {"C01": {"pose": {"yaw_deg": 0}}, "C02": {"pose": {"yaw_deg": 90}}}}
        result = exp.compare(base, variant, target, "C01")
        self.assertTrue(result["clear_stable_broad_flip"])
        self.assertFalse(result["clear_stable_strict_flip"])
        for change in ({"top_margin": .01}, {"v2": {"status": "UNSTABLE"}}):
            self.assertFalse(exp.compare(base, variant | change, target, "C01")["clear_stable_broad_flip"])
        strict = target | {"strict": {("C01", "C02")}}
        self.assertTrue(exp.compare(base, variant, strict, "C01")["clear_stable_strict_flip"])
        positive = {"clear_strict_v2": 0, "clear_broad_v2": 2, "concentration_improved": True}
        negative = positive | {"clear_broad_v2": 0}
        self.assertEqual(exp.decision({"pool2": positive, "exposed": negative}, True), "GO")
        self.assertEqual(exp.decision({"pool2": negative, "exposed": negative}, True), "NO_GO_STOP_PROMPT_TUNING")
        self.assertEqual(exp.decision({"pool2": positive | {"concentration_improved": False}}, True),
                         "INCONCLUSIVE_NO_ADVANCE")
        self.assertEqual(exp.decision({"pool2": positive}, False), "INCOMPLETE_EVIDENCE")


class FrozenExperimentTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not all((REPO / rel).is_file() for rel in (exp.pool.POOL2, exp.holdout.RAW,
                                                    exp.design.OUTPUT / "metrics.json")):
            raise unittest.SkipTest("Frozen experiment inputs unavailable")
        original_open = Path.open
        original_load = exp.pool.load_target_order

        def guarded_open(path, *args, **kwargs):
            if path.name == "pool1_tier_p_holdout.json":
                raise AssertionError("Formal manifest must remain closed")
            return original_open(path, *args, **kwargs)

        with patch.object(Path, "open", guarded_open), patch.object(
            exp.pool, "load_target_order", wraps=original_load
        ) as raw_loader:
            cls.plan, cls.proof = exp.dry_run(REPO)
            assert raw_loader.call_count == 1
            assert raw_loader.call_args.args[1]["component_id"] == exp.DEV

    def test_three_request_arms_stay_aligned(self):
        self.assertEqual(self.proof["offline_guard"], {"credential_reads": 0, "network_attempts": 0})
        self.assertEqual(self.proof["checked_slots"], 18)
        self.assertEqual(len(self.plan["targets"]), 2)
        for cid, target in self.plan["targets"].items():
            start = self.plan["frozen"]["starts"][cid]
            views = {}
            for arm in exp.ARMS:
                pack = target["requests"][arm]
                self.assertTrue(pack["leakage_audit"]["passed"])
                views[arm] = exp.design.question_criteria(pack["request_body"])
                self.assertEqual(list(views[arm]), start["display_order"])
            self.assertEqual(views[exp.V2], exp.memory.add_public_floor_fit_relations(views[exp.V1]))
            self.assertEqual(start["arm_retrieval"][exp.V2]["selected_card_ids"], [start["expected_card"]])
            self.assertTrue(all(row["status"] == "STABLE" for row in self.proof["fixture_checks"][cid].values()))

    def test_18_slots_no_resend_and_readback(self):
        fixture = self.plan["frozen"]["starts"]
        labels = [fixture[slot["task_id"]]["fixture"][slot["arm"] != exp.M0]
                  for slot in self.plan["frozen"]["slots"]]
        with TemporaryDirectory() as tmp, exp.step.offline() as guard:
            output = Path(tmp) / "result"
            fake = FakeTransport(labels)
            result = exp.execute(output, self.plan, self.proof, lambda: fake)
            self.assertEqual(fake.calls, 18)
            self.assertEqual(result["statuses"], {"selected": 18})
            self.assertEqual(result["v2_statuses"], {"STABLE": 18})
            self.assertEqual(len(list((output / "raw").iterdir())), 36)
            self.assertEqual(exp.analyze(REPO, output)["metrics"], result)
            with self.assertRaises(FileExistsError):
                exp.execute(output, self.plan, self.proof, lambda: fake)
            self.assertEqual(fake.calls, 18)
        self.assertEqual(guard, {"credential_reads": 0, "network_attempts": 0})

    def test_429_stops_immediately(self):
        with TemporaryDirectory() as tmp, exp.step.offline():
            fake = FakeTransport(fail=True)
            output = Path(tmp) / "result"
            result = exp.execute(output, self.plan, self.proof, lambda: fake)
            self.assertEqual(fake.calls, 1)
            self.assertEqual(result["statuses"], {"provider_failure": 1, "NOT_RUN": 17})
            self.assertEqual(result["decision"], "INCOMPLETE_EVIDENCE")
            self.assertEqual(exp.analyze(REPO, output)["metrics"], result)


if __name__ == "__main__":
    unittest.main()

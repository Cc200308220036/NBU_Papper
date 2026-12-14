"""Zero-network tests for the frozen two-source E3f single-step runner."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from semantic_pallet_planner.jev_select import packaging_tier_e_e3f_step as step
from semantic_pallet_planner.jev_select.contracts import canonical
from semantic_pallet_planner.jev_select.transport import outcome

REPO = Path(__file__).resolve().parents[3]


class FakeTransport:
    origin = "test_double"

    def __init__(self, fail=False):
        self.fail = fail
        self.calls = []

    def complete(self, body):
        self.calls.append(body)
        if self.fail:
            return outcome("PROVIDER_FAILURE", http_status=429, error="HTTP_429")
        criteria = body["questions"]["next_action"]["criteria"]
        label = next(iter(criteria))
        answer = {"type": "choice", "choice": label, "confidence": 1.0,
                  "probabilities": {key: float(key == label) for key in criteria}}
        return outcome("OK", canonical({"model": body["model"], "answers": {"next_action": answer}}).encode(),
                       http_status=200)


class SingleStepTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.plan, cls.receipt = step.dry_run(REPO)

    def test_frozen_starts_and_paired_display(self):
        self.assertEqual(self.receipt["offline_guard"], {"credential_reads": 0, "network_attempts": 0})
        self.assertEqual(self.receipt["checked_slots"], 12)
        for task_id, target in self.plan["targets"].items():
            with self.subTest(task=task_id):
                start = self.plan["frozen"]["starts"][task_id]
                m0, m3 = (target["requests"][arm] for arm in step.ARMS)
                self.assertTrue(m3["is_cross_source_hit"])
                self.assertEqual(m3["retrieval_audit"]["selected_card_ids"], [start["expected_card"]])
                for arm in (m0, m3):
                    self.assertTrue(arm["leakage_audit"]["passed"])
                    self.assertEqual(list(arm["request_body"]["questions"]["next_action"]["criteria"]),
                                     start["display_order"])
                self.assertTrue(all(check["post_selection"]["status"] == "STABLE"
                                    for check in self.receipt["checks"][task_id].values()))

    def test_twelve_one_step_slots_and_offline_readback(self):
        with TemporaryDirectory() as tmp, step.offline() as guard:
            output = Path(tmp) / "result"
            fake = FakeTransport()
            metrics = step.execute(output, self.plan, self.receipt, lambda: fake)
            self.assertEqual(len(fake.calls), 12)
            self.assertEqual(metrics["reserved_slots"], 12)
            self.assertEqual(metrics["v2_statuses"], {"STABLE": 12})
            self.assertEqual(metrics["actual_network_attempts_flagged"], 0)
            self.assertEqual(len(list((output / "raw").iterdir())), 24)
            self.assertEqual(step.analyze(REPO, output)["metrics"], metrics)
            with self.assertRaises(FileExistsError):
                step.execute(output, self.plan, self.receipt, lambda: fake)
            self.assertEqual(len(fake.calls), 12)
        self.assertEqual(guard, {"credential_reads": 0, "network_attempts": 0})

    def test_failure_stops_batch_without_retry(self):
        with TemporaryDirectory() as tmp, step.offline():
            fake = FakeTransport(fail=True)
            metrics = step.execute(Path(tmp) / "result", self.plan, self.receipt, lambda: fake)
            self.assertEqual(len(fake.calls), 1)
            self.assertEqual(metrics["slot_statuses"], {"provider_failure": 1, "NOT_RUN": 11})
            self.assertEqual(metrics["fast_fail"]["recommendation"], "INCOMPLETE_EVIDENCE")

    def test_strict_gain_requires_clear_probability_and_stability(self):
        a = {"status": "selected", "choice": "C01", "probabilities": {"C01": .60, "C02": .40},
             "top_margin": .20, "v2": {"status": "STABLE"}}
        b = {**a, "choice": "C02", "probabilities": {"C01": .49, "C02": .51}, "top_margin": .02}
        strict = {("C01", "C02")}
        clear = step.pair_result(a, b, strict)
        self.assertTrue(clear["clear_stable_strict_flip"])
        self.assertEqual(clear["delta_probability"], {"C01": -.11, "C02": .11})
        self.assertEqual(step.pair_result(a, {**b, "top_margin": .01}, strict)["classification"],
                         "ROUNDING_SENSITIVE")
        self.assertFalse(step.pair_result(a, {**b, "v2": {"status": "UNSTABLE"}}, strict)
                         ["clear_stable_strict_flip"])


if __name__ == "__main__":
    unittest.main()

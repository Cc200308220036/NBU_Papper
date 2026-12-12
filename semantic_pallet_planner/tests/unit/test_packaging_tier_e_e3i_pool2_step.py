"""Zero-network checks for the E3i paired probe."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from semantic_pallet_planner.jev_select import packaging_tier_e_e3i_pool2_step as audit
from semantic_pallet_planner.jev_select.contracts import canonical
from semantic_pallet_planner.jev_select.transport import outcome

REPO = Path(__file__).resolve().parents[3]


class FakeTransport:
    origin = "test_double"

    def __init__(self, choices=(), *, fail=False):
        self.choices = iter(choices)
        self.fail = fail
        self.calls = 0

    def complete(self, body):
        self.calls += 1
        if self.fail:
            return outcome("PROVIDER_FAILURE", http_status=429, error="HTTP_429")
        label = next(self.choices)
        criteria = body["questions"]["next_action"]["criteria"]
        answer = {"type": "choice", "choice": label, "confidence": 1.0,
                  "probabilities": {key: float(key == label) for key in criteria}}
        payload = {"model": body["model"], "answers": {"next_action": answer}}
        return outcome("OK", canonical(payload).encode(), http_status=200)


class IsolationTests(unittest.TestCase):
    def test_rejects_formal_and_history_overlap(self):
        targets = list(audit.TARGETS)
        audit.authorize_targets(targets, ["formal"], targets, {"historical"})
        for formal, history in ((targets[:1], set()), (["formal"], {targets[0]})):
            with self.assertRaisesRegex(audit.probe.TierEProbeError, "TARGET_INTERSECTS"):
                audit.authorize_targets(targets, formal, targets, history)
        with self.assertRaisesRegex(audit.probe.TierEProbeError, "UNAUTHORIZED_E3I_TARGETS"):
            audit.authorize_targets(["formal", *targets[1:]], ["formal"], targets, set())
        with self.assertRaisesRegex(audit.probe.TierEProbeError, "UNAUTHORIZED_RAW_ORDER"):
            audit.load_target_order(Path("unopened"), {"representative_raw_key": "formal", "component_id": "formal"})

    def test_rounding_and_v2_are_kept_separate(self):
        a = {"status": "selected", "choice": "C01", "probabilities": {"C01": .60, "C02": .40},
             "top_margin": .20, "v2": {"status": "STABLE"}}
        b = {**a, "choice": "C02", "probabilities": {"C01": .49, "C02": .51}, "top_margin": .02}
        pair = {("C01", "C02")}
        self.assertTrue(audit.step.pair_result(a, b, pair)["clear_stable_strict_flip"])
        self.assertEqual(audit.step.pair_result(a, {**b, "top_margin": .01}, pair)["classification"],
                         "ROUNDING_SENSITIVE")
        self.assertFalse(audit.step.pair_result(a, {**b, "v2": {"status": "UNSTABLE"}}, pair)
                         ["clear_stable_strict_flip"])


class ArchiveTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not all((REPO / rel).is_file() for rel in (*audit.SEALED_INPUTS, audit.holdout.RAW)):
            raise unittest.SkipTest("Frozen E3h local inputs unavailable")
        cls.plan, cls.receipt = audit.dry_run(REPO)

    def test_frozen_prefixes_and_identical_display_order(self):
        self.assertEqual(self.receipt["offline_guard"], {"credential_reads": 0, "network_attempts": 0})
        self.assertEqual(self.receipt["checked_slots"], 18)
        self.assertEqual(len(self.plan["targets"]), 3)
        self.assertEqual(self.plan["frozen"]["e3h_breakdown"][-1]["negative_reasons"],
                         {"REJECTED_STAGE_GATE": 44, "REJECTED_TRADEOFF_GATE": 27,
                          "STOP_NO_PHYSICAL_CANDIDATE": 4, "REJECTED_LOW_SIMILARITY": 1})
        for task, target in self.plan["targets"].items():
            with self.subTest(task=task):
                start = self.plan["frozen"]["starts"][task]
                for arm in audit.ARMS:
                    request = target["requests"][arm]
                    self.assertTrue(request["leakage_audit"]["passed"])
                    self.assertEqual(list(request["request_body"]["questions"]["next_action"]["criteria"]),
                                     start["display_order"])
                    self.assertEqual(self.receipt["checks"][task][arm]["post_selection"]["status"], "STABLE")
                self.assertEqual(target["requests"][audit.ARMS[1]]["retrieval_audit"]["selected_card_ids"],
                                 [start["expected_card"]])

    def test_18_slots_and_offline_readback(self):
        starts = self.plan["frozen"]["starts"]
        choices = [starts[slot["task_id"]]["strict_pair_fixture"][audit.ARMS.index(slot["arm"])]
                   for slot in self.plan["frozen"]["slots"]]
        with TemporaryDirectory() as tmp, audit.step.offline() as guard:
            output = Path(tmp) / "result"
            fake = FakeTransport(choices)
            metrics = audit.execute(output, self.plan, self.receipt, lambda: fake)
            self.assertEqual(fake.calls, 18)
            self.assertEqual(metrics["slot_statuses"], {"selected": 18})
            self.assertEqual(metrics["v2_statuses"], {"STABLE": 18})
            self.assertEqual(metrics["actual_network_attempts_flagged"], 0)
            self.assertEqual(len(list((output / "raw").iterdir())), 36)
            self.assertEqual(audit.analyze(REPO, output)["metrics"], metrics)
            with self.assertRaises(FileExistsError):
                audit.execute(output, self.plan, self.receipt, lambda: fake)
            self.assertEqual(fake.calls, 18)
        self.assertEqual(guard, {"credential_reads": 0, "network_attempts": 0})

    def test_429_stops_without_retry(self):
        with TemporaryDirectory() as tmp, audit.step.offline():
            fake = FakeTransport(fail=True)
            metrics = audit.execute(Path(tmp) / "result", self.plan, self.receipt, lambda: fake)
            self.assertEqual(fake.calls, 1)
            self.assertEqual(metrics["slot_statuses"], {"provider_failure": 1, "NOT_RUN": 17})
            self.assertEqual(metrics["fast_fail"]["recommendation"], "INCOMPLETE_EVIDENCE")


if __name__ == "__main__":
    unittest.main()

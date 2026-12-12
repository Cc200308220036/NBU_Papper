"""Archive accounting, deterministic output and strict offline isolation."""
import json
import os
from pathlib import Path
import socket
import tempfile
import unittest

from semantic_pallet_planner.jev_select import packaging_tier_e_e3_evidence_atlas as atlas


class EvidenceAtlasTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.repo = Path(__file__).resolve().parents[2]
        cls.result = atlas.run(cls.repo)

    def test_guard_refuses_pool1_manifest_directory_and_any_raw_inputs(self):
        with tempfile.TemporaryDirectory() as dirname:
            root = Path(dirname)
            hidden = root / "Pool1" / "nested"
            hidden.mkdir(parents=True)
            alias = root / "ordinary"
            alias.symlink_to(hidden, target_is_directory=True)
            with atlas.offline_guard() as counters:
                for path in (root / "pool1_tier_p_holdout.json", hidden / "data.json",
                             root / "raw" / "bed_bpp" / "order.json", alias / "data.json"):
                    with self.assertRaisesRegex(PermissionError, "raw inputs or pool 1"):
                        path.open()
                with self.assertRaisesRegex(PermissionError, "raw inputs or pool 1"):
                    list(hidden.iterdir())
                self.assertEqual(counters["blocked_pool1_or_raw"], 5)

    def test_guard_refuses_network_and_credential_reads(self):
        with atlas.offline_guard() as counters:
            with self.assertRaisesRegex(PermissionError, "sockets"):
                socket.getaddrinfo("localhost", 80)
            with self.assertRaisesRegex(PermissionError, "credential environment"):
                os.getenv("TYPESAFE_API_KEY")
            with self.assertRaisesRegex(PermissionError, "credential paths"):
                Path(".env").read_text()
            self.assertEqual(counters["blocked_network_or_process"], 1)
            self.assertEqual(counters["blocked_credentials"], 2)

    def test_inventory_and_live_accounting(self):
        self.assertEqual(len(self.result["archives"]), 25)
        self.assertEqual(self.result["inventory"]["recorded_live_attempts"], 274)
        self.assertEqual(set(self.result["archives"]), set(atlas.SOURCES))
        for row in self.result["archives"].values():
            self.assertTrue(row["git"], row["id"])
            self.assertTrue(row["tasks"], row["id"])
            self.assertEqual(len(row["files"]["metrics.json"]["sha256"]), 64)
            if row["mode"] != "LIVE":
                self.assertEqual(row["calls"]["attempted"], 0)
        self.assertFalse(any(self.result["isolation"]["blocked_accesses"].values()))
        self.assertEqual(self.result["archives"]["E3m"]["decision"], "INCOMPLETE_EVIDENCE")
        self.assertIn("NOT_RUN", {row["termination"] for row in self.result["archives"]["E3m"]["observations"]["orders"]})

    def test_historical_m0_scope_does_not_expand_e3p_denominator(self):
        scope = self.result["near_tie_scope"]
        self.assertEqual((scope["included_total"], scope["near_ties"], scope["changes"]), (48, 4, 1))
        self.assertEqual(scope["earlier_native_m0_counts_outside_e3p"], {"E3_LIVE": 15, "E3e_LIVE": 12})
        self.assertEqual(scope["earlier_near_tie_outcomes"], "NOT_REPLAYED_IN_E3P")

    def test_budget_estimates_use_only_e3h_aggregate_and_e3o_telemetry(self):
        budget = self.result["holdout_decision"]
        self.assertEqual((budget["formal_order_count"], budget["formal_planned_items"],
                          budget["static_necessary_condition_failures"]), (6, 162, 1))
        self.assertEqual(budget["e3o_call_fraction"], 25 / 64)
        rows = budget["scenarios"]
        self.assertEqual([rows[key]["hard_cap"] for key in atlas.SCENARIOS], [0, 324, 648])
        self.assertEqual([rows[key]["planning_proxy_ceiling"] for key in atlas.SCENARIOS], [0, 127, 254])
        self.assertTrue(all(row["actual_calls"] == row["authorized_calls"] == 0 for row in rows.values()))
        self.assertEqual(budget["recommendation"], "FROZEN_NOT_RUN")

    def test_rendering_survives_sorted_json_round_trip(self):
        wire = json.dumps(self.result, ensure_ascii=False, sort_keys=True)
        decoded = json.loads(wire)
        self.assertEqual(atlas.render_atlas(self.result), atlas.render_atlas(decoded))
        self.assertEqual(atlas.render_report_evidence(self.result), atlas.render_report_evidence(decoded))
        self.assertIsNone(atlas.PRIVATE_TEXT.search(wire))


if __name__ == "__main__":
    unittest.main()

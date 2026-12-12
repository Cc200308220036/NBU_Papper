"""Focused E3f tests using inline cases and an optional historical archive."""
from pathlib import Path
import unittest

from semantic_pallet_planner.jev_select import packaging_tier_e_e3f_cross_source_diag as diag
from semantic_pallet_planner.jev_select.dataset_j4 import offline_dataset_guard

REPO_ROOT = Path(__file__).resolve().parents[3]


class TierEE3FCrossSourceTests(unittest.TestCase):
    def test_strict_pairs_preserve_box_yaw_and_fit_identity(self):
        def candidate(box, yaw, x):
            return {"pick_object": box, "pose": {"yaw_deg": yaw, "x_mm": x}}

        criteria = {
            "low": candidate("B001", 0, 0),
            "high": candidate("B001", 0, 10),
            "other_yaw": candidate("B001", 90, 10),
            "other_box": candidate("B002", 0, 10),
            "incomparable": candidate("B001", 0, 20),
        }
        fits = {
            "low": {"B002"}, "high": {"B002", "B003"},
            "other_yaw": {"B002", "B003"}, "other_box": {"B001", "B003"},
            "incomparable": {"B004"},
        }
        self.assertEqual(diag.strict_pairs(criteria, fits), [("low", "high")])

    def test_gate2_threshold_rejection_requires_all_other_gates(self):
        card = {"family_id": diag.FAMILY, "source_excluded": False, "stage_ok": True,
                "tradeoff_ok": True, "gap_ok": True, "score_ok": False}
        self.assertTrue(diag.blocked_by_threshold(card))
        for key in ("source_excluded", "stage_ok", "tradeoff_ok", "gap_ok", "score_ok"):
            with self.subTest(key=key):
                self.assertFalse(diag.blocked_by_threshold({**card, key: not card[key]}))
        self.assertTrue(diag.retrieval_config(0.80)["exclude_same_source"])

    def test_matrix_requires_same_starts_in_two_sources_across_adjacent_thresholds(self):
        def start(key, source):
            return {
                "record_id": key, "source": source, "task_id": source,
                "corpus": "native", "method": "local_geometry_test_double",
                "placed": 5, "planned": 10, "state_digest": key, "pool_digest": key,
                "opportunity": {"baseline_label": "C01", "v2_stable_floor_pairs": [("C01", "C02")]},
            }

        rows = {"left": start("left", "S1"), "right": start("right", "S2")}
        hits = {("default", 0.86): {"left"}, ("default", 0.84): {"left", "right"}}
        self.assertIsNone(diag.matrix_for_rows(rows, hits))
        hits[("default", 0.82)] = {"left", "right"}
        matrix = diag.matrix_for_rows(rows, hits)
        self.assertEqual([row["source"] for row in matrix["starts"]], ["S1", "S2"])
        self.assertEqual(matrix["paired_one_step_calls"], 12)
        self.assertEqual(matrix["uncapped_suffix_worst_case_calls"], 60)

    def test_e3e_opening_archive_recomputes_public_features(self):
        root = REPO_ROOT / diag.LIVE
        if not (root / "results.json").is_file():
            self.skipTest("local E3e live archive is outside Git")
        with offline_dataset_guard() as guard:
            opening = diag.analyze_opening(REPO_ROOT)
            self.assertEqual(opening["status"], "VERIFIED")
            self.assertEqual((opening["m0_choice"], opening["m3_choice"]), ("C03", "C03"))
            self.assertEqual(opening["m3_memory_families"], ["F_R_OPENING_CROSS_BOX"])
            self.assertEqual(opening["candidates"]["C03"]["visible_floor_fit_count"], 2)
            self.assertEqual(opening["candidates"]["C03"]["p_m3"], 0.17)
        self.assertEqual(guard, {"credential_reads": 0, "network_attempts": 0})


if __name__ == "__main__":
    unittest.main()

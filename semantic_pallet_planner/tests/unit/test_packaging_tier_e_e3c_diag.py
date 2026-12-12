"""Zero-network unit tests for Tier-E Stage E3c offline top-load mismatch diagnostic."""
from __future__ import annotations

import copy
import json
from pathlib import Path
import platform
import tempfile
import unittest

from semantic_pallet_planner.jev_select import packaging_tier_e_e3c_diag as e3c
from semantic_pallet_planner.jev_select import packaging_tier_e_probe as probe
from semantic_pallet_planner.jev_select.dataset_j4 import offline_dataset_guard

REPO_ROOT = Path(__file__).resolve().parents[3]
_E3B_LIVE_DIR = REPO_ROOT / "semantic_pallet_planner/outputs/EXP_TIER_E_20261209_E3B_LIVE"
_E3B_LIVE_RAW_DIR = _E3B_LIVE_DIR / "raw"
_E3B_LIVE_R3_D2_REQ = (
    _E3B_LIVE_RAW_DIR / "NEW_00100027_source_difficult__M3_GatedF1E__R003_D0002.request.json"
)
_E3_LIVE_DIR = REPO_ROOT / "semantic_pallet_planner/outputs/EXP_TIER_E_20261209_E3_LIVE"
_HAS_E3B_LIVE_RAW = _E3B_LIVE_R3_D2_REQ.is_file()
_HAS_E3C_LIVE_ARCHIVES = (
    _E3B_LIVE_RAW_DIR.is_dir()
    and (_E3B_LIVE_DIR / "results.json").is_file()
    and (_E3_LIVE_DIR / "results.json").is_file()
    and (_E3_LIVE_DIR / "raw").is_dir()
)


def _inline_r3_d2_like_fixture() -> tuple[dict, dict]:
    """Minimal self-contained public state & criteria fixture independent of gitignored outputs."""
    model_state = {
        "placed_objects": [
            {"object_id": "B001", "mass_kg": 9.8, "stackable": True, "remaining_top_load_kg": 492.96},
            {"object_id": "B002", "mass_kg": 3.2, "stackable": True, "remaining_top_load_kg": 4.09},
        ],
        "available_objects": [
            {"object_id": "B004", "mass_kg": 2.04, "stackable": False},
            {"object_id": "B006", "mass_kg": 6.53, "stackable": False},
            {"object_id": "B007", "mass_kg": 5.00, "stackable": True},
        ],
    }
    criteria = {
        "C01": {
            "pick_object": "B004",
            "pose": {"x_mm": 0.0, "y_mm": 0.0, "z_base_mm": 0.0, "yaw_deg": 0},
            "features": {"supported_by": []},
            "load_changes": [],
        },
        "C27": {
            "pick_object": "B004",
            "pose": {"x_mm": 0.0, "y_mm": 0.0, "z_base_mm": 320.0, "yaw_deg": 0},
            "features": {"supported_by": ["B001"]},
            "load_changes": [{"object_id": "B001", "before_top_load_kg": 0.0, "max_top_load_kg": 492.96}],
        },
        "C02": {
            "pick_object": "B004",
            "pose": {"x_mm": 200.0, "y_mm": 0.0, "z_base_mm": 130.0, "yaw_deg": 0},
            "features": {"supported_by": ["B002"]},
            "load_changes": [{"object_id": "B002", "before_top_load_kg": 0.0, "max_top_load_kg": 4.09}],
        },
        "C14": {
            "pick_object": "B006",
            "pose": {"x_mm": 0.0, "y_mm": 0.0, "z_base_mm": 320.0, "yaw_deg": 0},
            "features": {"supported_by": ["B001"]},
            "load_changes": [{"object_id": "B001", "before_top_load_kg": 0.0, "max_top_load_kg": 492.96}],
        },
        "C30": {
            "pick_object": "B007",
            "pose": {"x_mm": 0.0, "y_mm": 0.0, "z_base_mm": 320.0, "yaw_deg": 0},
            "features": {"supported_by": ["B001"]},
            "load_changes": [{"object_id": "B001", "before_top_load_kg": 0.0, "max_top_load_kg": 492.96}],
        },
    }
    return model_state, criteria


class TierEE3CDiagTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        platform.platform()

    def test_public_top_load_features_inline_fixture_and_zero_leakage(self) -> None:
        with offline_dataset_guard() as counters:
            state, criteria = _inline_r3_d2_like_fixture()
            feats = e3c.extract_public_top_load_features(state, criteria)

            # Floor candidate returns None for all top-load support features
            self.assertEqual(
                feats["C01"],
                {
                    "support_min_remaining_top_load_kg": None,
                    "nonstackable_sealed_top_load_kg": None,
                    "same_box_lower_capacity_support_available": None,
                },
            )
            # Non-stackable light box on high-cap support with lower-cap alternative in pool
            self.assertEqual(feats["C27"]["support_min_remaining_top_load_kg"], 492.96)
            self.assertEqual(feats["C27"]["nonstackable_sealed_top_load_kg"], 492.96)
            self.assertTrue(feats["C27"]["same_box_lower_capacity_support_available"])

            # Same box on low-cap support has no strictly lower-cap alternative
            self.assertEqual(feats["C02"]["support_min_remaining_top_load_kg"], 4.09)
            self.assertEqual(feats["C02"]["nonstackable_sealed_top_load_kg"], 4.09)
            self.assertFalse(feats["C02"]["same_box_lower_capacity_support_available"])

            # Heavy non-stackable box only feasible on high-cap support
            self.assertEqual(feats["C14"]["support_min_remaining_top_load_kg"], 492.96)
            self.assertEqual(feats["C14"]["nonstackable_sealed_top_load_kg"], 492.96)
            self.assertFalse(feats["C14"]["same_box_lower_capacity_support_available"])

            # Stackable box does not seal top-load capacity (sealed == 0.0)
            self.assertEqual(feats["C30"]["support_min_remaining_top_load_kg"], 492.96)
            self.assertEqual(feats["C30"]["nonstackable_sealed_top_load_kg"], 0.0)
            self.assertFalse(feats["C30"]["same_box_lower_capacity_support_available"])

            # Verify none of the proposed public feature keys trigger forbidden cheating-key tokens
            for fk in e3c.PUBLIC_TOP_LOAD_FEATURE_KEYS:
                for tok in probe.FORBIDDEN_CHEATING_FEATURE_TOKENS:
                    self.assertNotIn(tok, fk.lower())

        self.assertEqual(counters, {"credential_reads": 0, "network_attempts": 0})

    def test_classify_step_mismatch_inline_fixture(self) -> None:
        with offline_dataset_guard() as counters:
            state, criteria = _inline_r3_d2_like_fixture()
            row_mismatch = e3c._classify_step_mismatch(
                archive_group="INLINE_FIXTURE",
                is_primary=True,
                episode_id="EP_INLINE",
                task_id="NEW_00100027_source_difficult",
                source_key="00100027",
                decision_id="D0002",
                model_state=state,
                criteria=criteria,
                chosen_label="C27",
            )
            self.assertTrue(row_mismatch["d1_same_box_strict_2x"])
            self.assertTrue(row_mismatch["d2_pool_coexistence_2x"])
            self.assertTrue(row_mismatch["d3_pool_coexistence_any"])

            row_low = e3c._classify_step_mismatch(
                archive_group="INLINE_FIXTURE",
                is_primary=True,
                episode_id="EP_INLINE",
                task_id="NEW_00100027_source_difficult",
                source_key="00100027",
                decision_id="D0002",
                model_state=state,
                criteria=criteria,
                chosen_label="C02",
            )
            self.assertFalse(row_low["d1_same_box_strict_2x"])
            self.assertFalse(row_low["d2_pool_coexistence_2x"])

            row_heavy = e3c._classify_step_mismatch(
                archive_group="INLINE_FIXTURE",
                is_primary=True,
                episode_id="EP_INLINE",
                task_id="NEW_00100027_source_difficult",
                source_key="00100027",
                decision_id="D0002",
                model_state=state,
                criteria=criteria,
                chosen_label="C14",
            )
            self.assertFalse(row_heavy["d1_same_box_strict_2x"])
            self.assertTrue(row_heavy["d2_pool_coexistence_2x"])

        self.assertEqual(counters, {"credential_reads": 0, "network_attempts": 0})

    @unittest.skipUnless(
        _HAS_E3B_LIVE_RAW,
        "Skipped on clean checkout: requires gitignored local archive semantic_pallet_planner/outputs/EXP_TIER_E_20261209_E3B_LIVE/raw",
    )
    def test_public_top_load_features_zero_leakage_and_r3_d2_separation(self) -> None:
        with offline_dataset_guard() as counters:
            req = json.loads(_E3B_LIVE_R3_D2_REQ.read_text(encoding="utf-8"))
            body = copy.deepcopy(req["request_body"])
            feats = e3c.extract_public_top_load_features(
                body["state"],
                body["questions"]["next_action"]["criteria"],
            )
            # Floor vs stacked separation and exact expected values on C27 / C02 / C14
            self.assertEqual(feats["C27"]["support_min_remaining_top_load_kg"], 492.96)
            self.assertEqual(feats["C27"]["nonstackable_sealed_top_load_kg"], 492.96)
            self.assertTrue(feats["C27"]["same_box_lower_capacity_support_available"])

            self.assertEqual(feats["C02"]["support_min_remaining_top_load_kg"], 4.09)
            self.assertEqual(feats["C02"]["nonstackable_sealed_top_load_kg"], 4.09)
            self.assertFalse(feats["C02"]["same_box_lower_capacity_support_available"])

            self.assertEqual(feats["C14"]["support_min_remaining_top_load_kg"], 492.96)
            self.assertEqual(feats["C14"]["nonstackable_sealed_top_load_kg"], 492.96)
            self.assertFalse(feats["C14"]["same_box_lower_capacity_support_available"])

        self.assertEqual(counters, {"credential_reads": 0, "network_attempts": 0})

    @unittest.skipUnless(
        _HAS_E3C_LIVE_ARCHIVES,
        "Skipped on clean checkout: requires gitignored local archives EXP_TIER_E_20261209_E3_LIVE and EXP_TIER_E_20261209_E3B_LIVE",
    )
    def test_e3c_diagnostics_zero_network_and_consistent_conclusions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "e3c_diag_test"
            metrics = e3c.run_e3c_diagnostics(REPO_ROOT, out_dir)
            self.assertEqual(metrics["offline_guard_counters"], {"credential_reads": 0, "network_attempts": 0})
            self.assertEqual(metrics["api_calls_attempted"], 0)
            self.assertEqual(metrics["model_cost_usd"], 0)
            self.assertTrue((out_dir / "metrics.json").is_file())
            self.assertFalse((out_dir / "code_snapshot").exists())

            qa = metrics["question_a_counterfactual_upper_bound"]
            self.assertTrue(qa["can_break_5_of_19_stably"])
            self.assertEqual(qa["best_placed_items_observed"], 7)
            self.assertTrue(qa["all_branches_physical_valid"])
            self.assertFalse(qa["any_branch_predicted_instability"])

            # Both local continuations break 5/19 -> 7/19 on C44 -> C25 -> C02 and -> 6/19 on C14
            for fb in ("local_geometry_test_double", "local_first_test_double"):
                rows = qa["branches_by_fallback"][fb]
                self.assertTrue(all(r["termination_category"] == "EMPTY_POOL" for r in rows))
                by_id = {r["branch_id"]: r for r in rows}
                self.assertEqual(by_id["REF_M0_C02"]["placed_items"], 5)
                self.assertEqual(by_id["M3_C44_C25_D2_LIVE_R3_C27"]["placed_items"], 5)
                self.assertEqual(by_id["M3_C44_C25_D2_CF_ITEM03_ON_ITEM01"]["placed_items"], 7)
                self.assertEqual(by_id["M3_C44_C25_D2_CF_ITEM03_ON_ITEM01"]["monitor_statuses"]["STABLE"], 5)
                self.assertEqual(by_id["M3_C44_C25_D2_CF_HEAVY_ON_ITEM02"]["placed_items"], 6)
                self.assertEqual(by_id["M3_C44_C25_D2_CF_HEAVY_ON_ITEM02"]["monitor_statuses"]["STABLE"], 4)

            qb = metrics["question_b_cross_source_prevalence"]
            prim = qb["primary_summary"]
            self.assertEqual(prim["total_choice_steps"], 89)
            self.assertEqual(prim["criteria"]["D1_same_box_strict_2x"]["hit_steps"], 1)
            self.assertEqual(prim["criteria"]["D1_same_box_strict_2x"]["cross_source_non_00100027_hits"], 0)
            self.assertEqual(prim["criteria"]["D2_pool_coexistence_2x"]["hit_steps"], 5)
            self.assertEqual(prim["criteria"]["D2_pool_coexistence_2x"]["cross_source_non_00100027_hits"], 0)

            qc = metrics["question_c_public_features_and_fast_fail"]
            self.assertEqual(qc["fast_fail_decision"], "NO-GO")


if __name__ == "__main__":
    unittest.main()

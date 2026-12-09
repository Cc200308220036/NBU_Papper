"""Zero-network unit tests for Tier-E Stage E3d cross-source top-k pruning upper-bound diagnostic.

Uses only git-tracked repository datasets under offline_dataset_guard():
  - 0 network requests, 0 credential reads, 0 paid API calls.
  - Clean-checkout safe (no dependency on gitignored EXP_TIER_E_* directories).
"""
from __future__ import annotations

from pathlib import Path
import platform
import tempfile
import unittest

from semantic_pallet_planner.jev_select import config as cfg_mod
from semantic_pallet_planner.jev_select import packaging_runtime as runtime_mod
from semantic_pallet_planner.jev_select import packaging_tier_e_e3_episode as e3
from semantic_pallet_planner.jev_select import packaging_tier_e_e3d_topk_diag as e3d
from semantic_pallet_planner.jev_select.dataset_j4 import offline_dataset_guard
from semantic_pallet_planner.o4.buffer.buffer_state import can_wait, initial, ordered, receive
from semantic_pallet_planner.o4.extensions.e2.candidates import generate as official_e2_generate

REPO_ROOT = Path(__file__).resolve().parents[3]


class TierEE3DTopKDiagTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        platform.platform()

    def test_public_generator_default_unchanged_and_top16_exact_match(self) -> None:
        """Verify public generator default top_k=16 is untouched and parameterized top_k=16 matches e2.generate."""
        with offline_dataset_guard() as counters:
            gen_cfg = cfg_mod.generator_config()
            self.assertEqual(gen_cfg["candidate_generator"]["top_k"], 16)

            ds = runtime_mod.load_runtime_dataset(REPO_ROOT / e3.DEFAULT_DATASET_REL)
            task = next(t for t in ds["tasks"] if t["task_id"] == "NEW_00100027_source_difficult")
            state = initial(task["container"], 3)
            cursor = 0
            while can_wait(state):
                obj = task["items"][cursor]
                state = receive(state, obj, task["attributes"][obj["item_id"]])
                cursor += 1

            cache: dict = {}
            for pending in ordered(state):
                pick = pending["item"]["item_id"]
                official_cands, official_audit = official_e2_generate(state, pick, [], gen_cfg)
                c16, cfull = e3d.generate_e2_with_topk(state, pick, [], gen_cfg, top_k=16, cache=cache)
                c32, _ = e3d.generate_e2_with_topk(state, pick, [], gen_cfg, top_k=32, cache=cache)

                self.assertEqual(
                    [c["candidate_id"] for c in c16],
                    [c["candidate_id"] for c in official_cands],
                )
                self.assertEqual(len(cfull), official_audit["public_enriched_physical_count"])
                self.assertLessEqual(len(c16), len(c32))
                self.assertLessEqual(len(c32), len(cfull))
                self.assertTrue({c["candidate_id"] for c in c16}.issubset({c["candidate_id"] for c in c32}))
                self.assertTrue({c["candidate_id"] for c in c32}.issubset({c["candidate_id"] for c in cfull}))

        self.assertEqual(counters, {"credential_reads": 0, "network_attempts": 0})

    def test_e3d_four_source_diagnostics_zero_network_and_artifacts(self) -> None:
        """Run 4-source representative diagnostic (1 task per source) under offline_dataset_guard."""
        rep_task_ids = [
            "NEW_00100027_source_difficult",
            "NEW_00100090_source_difficult",
            "NEW_00100150_source_difficult",
            "NEW_00100153_source_difficult",
        ]
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "e3d_topk_diag_test"
            metrics = e3d.run_e3d_diagnostics(
                REPO_ROOT,
                out_dir,
                task_ids=rep_task_ids,
                verify_equivalence=True,
                write_markdown=True,
            )

            self.assertEqual(metrics["offline_guard_counters"], {"credential_reads": 0, "network_attempts": 0})
            self.assertEqual(metrics["api_calls_attempted"], 0)
            self.assertEqual(metrics["model_cost_usd"], 0)
            self.assertEqual(metrics["exposure_disclosure"], "EXPOSED_EXPLORATION")
            self.assertEqual(metrics["feasibility_status"], "UNKNOWN")
            self.assertEqual(metrics["stability_algorithm"], "pct_contact_network_v2")
            self.assertEqual(metrics["sources_covered"], ["00100027", "00100090", "00100150", "00100153"])

            self.assertTrue((out_dir / "metrics.json").is_file())
            self.assertTrue((out_dir / "diagnosis.md").is_file())
            self.assertFalse((out_dir / "code_snapshot").exists())
            md = (out_dir / "diagnosis.md").read_text(encoding="utf-8")
            self.assertIn("EXPOSED_EXPLORATION", md)
            self.assertIn("NO-GO", md)
            self.assertNotIn("Git `UNKNOWN`", md)
            self.assertNotIn("-0.0000", md)

            # Equivalence with official episode.run_episode at top_k=16 across all 4 sources x 2 methods
            eq = metrics["equivalence_verification"]
            self.assertEqual(eq["checked_episodes"], 8)
            self.assertTrue(eq["all_matched"])

            # Question 1: JM1 real Jev states across 4 sources + baseline_4+C44 deterministic case study
            q1 = metrics["question_1_pruning_rates"]
            jm1 = q1["archived_jm1_jev_states"]["overall"]
            self.assertEqual(jm1["decision_steps"], 44)
            self.assertEqual(jm1["has_2x_capacity_steps"], 4)
            self.assertEqual(jm1["low_cap_pruned_steps_16"], 1)
            self.assertEqual(jm1["low_cap_pruned_steps_32"], 1)

            b4_c44 = q1["baseline4_after_c44_d0001_case_study"]
            self.assertIsNotNone(b4_c44)
            self.assertTrue(b4_c44["low_cap_pruned_16_step"])
            self.assertTrue(b4_c44["low_cap_pruned_32_step"])
            p_item03 = next(p for p in b4_c44["per_pick"] if p["pick_item_id"] == "item_03")
            self.assertEqual(p_item03["n_full"], 89)
            self.assertEqual(p_item03["surfaces_full_count"], 2)
            self.assertEqual(p_item03["surfaces_16_count"], 1)
            self.assertEqual(p_item03["surfaces_32_count"], 1)

            # Question 2: local_geometry strictly unchanged across top_k=16, 32, unpruned on all 4 sources
            q2 = metrics["question_2_baseline_upper_bound_deltas"]
            self.assertEqual(len(q2["per_task_runs"]), 4 * 2 * 3)
            self.assertTrue(all(r["physical_valid"] for r in q2["per_task_runs"]))
            g_all = q2["overall"]["local_geometry_test_double"]
            self.assertEqual(g_all["delta_top_k_32_vs_16"]["sum_delta_placed_items"], 0)
            self.assertEqual(g_all["delta_unpruned_vs_16"]["sum_delta_placed_items"], 0)
            self.assertEqual(g_all["posthoc_best_across_k_ceiling"]["sum_gain_over_top_k_16"], 0)

            # Question 3: explicit NO-GO decision
            q3 = metrics["question_3_go_nogo_decision"]
            self.assertEqual(q3["decision"], "NO-GO")


if __name__ == "__main__":
    unittest.main()

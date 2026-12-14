"""Zero-network tests for E3j's opt-in alignment and archive-only inputs."""
from decimal import Decimal
from pathlib import Path
import unittest
from unittest.mock import patch

from semantic_pallet_planner.jev_select import packaging_tier_e_e3j_m3v2_alignment_design as design

REPO = Path(__file__).resolve().parents[3]
memory = design.memory


def row(box, fit, yaw=0, z=0):
    return {"pick_object": box, "pose": {"z_base_mm": z, "yaw_deg": yaw, "x_mm": fit or 0},
            "features": {"visible_buffer_floor_fit_count": fit}}


class PublicAlignmentTests(unittest.TestCase):
    def test_same_box_cross_yaw_floor_only_preserves_order(self):
        criteria = {"C03": row("B001", 0), "C01": row("B001", 2, yaw=90),
                    "C08": row("B002", 1), "C02": row("B001", None, z=100)}
        out = memory.add_public_floor_fit_relations(criteria)
        self.assertEqual(tuple(out), tuple(criteria))
        self.assertEqual(out["C03"]["features"]["floor_fit_deficit_vs_box_best"], 2)
        self.assertIs(out["C03"]["features"]["is_floor_fit_dominated"], True)
        for label in ("C01", "C08"):
            self.assertIs(out[label]["features"]["is_floor_fit_dominated"], False)
        self.assertEqual(out["C02"], criteria["C02"])
        self.assertNotIn("is_floor_fit_dominated", criteria["C03"]["features"])

    def test_counts_do_not_imply_strict_set_containment_or_same_yaw(self):
        criteria = {"C01": row("B001", 0), "C02": row("B001", 2, yaw=90),
                    "C03": row("B002", 1), "C04": row("B001", 1)}
        fits = {"C01": set(), "C02": {"a", "b"}, "C03": {"a"}, "C04": {"c"}}
        strict, broad = design.comparisons(criteria, fits)
        self.assertIn(("C01", "C04"), strict)
        self.assertNotIn(("C01", "C02"), strict)
        self.assertIn(("C01", "C02"), broad)
        self.assertNotIn(("C04", "C02"), broad)
        self.assertNotIn(("C01", "C03"), broad)

    def test_probability_dispersion_uses_only_positive_deltas(self):
        a = dict(zip("abc", map(Decimal, (".2", ".2", ".6"))))
        b = dict(zip("abc", map(Decimal, (".3", ".4", ".3"))))
        stats = design.probability_shifts(a, b, list(a))
        self.assertEqual(stats["positive_gain_count"], 2)
        self.assertEqual(stats["positive_gain_sum"], .3)
        self.assertAlmostEqual(stats["largest_gain_share"], 2 / 3)
        self.assertAlmostEqual(stats["gain_hhi"], 5 / 9)
        self.assertEqual(stats["net_change"], 0)

    def test_template_opt_in_requires_stock_gates(self):
        old = design.diag.retrieval_config(.86)
        self.assertEqual(old["injection_template"], "compact_structured_v1")
        new = old | {"injection_template": memory.ALIGNED_TEMPLATE, "max_upper_geometry_advantage": 0.0}
        self.assertEqual(memory.validate_retrieval_config(new), new)
        for incomplete in ({"max_upper_geometry_advantage": None}, {"min_score": .85},
                           {"exclude_same_source": False}, {"library_scope": "full_tier_e"}):
            with self.subTest(incomplete=incomplete), self.assertRaisesRegex(
                    memory.TierEMemoryError, "ALIGNED_FLOOR_GATE_CONTRACT_REQUIRED"):
                memory.validate_retrieval_config(new | incomplete)


class ArchiveDesignTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        paths = [REPO / archive / "raw" / f"{design.raw_slot(archive, stem, 1, design.M0)}.request.json"
                 for archive, _, stem, _ in design.STATES.values()]
        if not all(path.is_file() for path in paths):
            raise unittest.SkipTest("E3b/E3f/E3i historical raw archives unavailable")
        original_open = Path.open

        def guarded_open(path, *args, **kwargs):
            if path.name in {"pool1_tier_p_holdout.json", design.e3i.holdout.RAW.name}:
                raise AssertionError(f"Prohibited input opened: {path.name}")
            return original_open(path, *args, **kwargs)

        with patch.object(Path, "open", guarded_open), patch.object(
            design.e3i.episode, "run_episode", side_effect=AssertionError("E3j may not replay any order")
        ):
            cls.metrics = design.run(REPO)

    def test_six_states_k16_archived_pools_and_exact_nohit_fallback(self):
        rows = self.metrics["dry_run"]
        self.assertEqual(len(rows), 6)
        self.assertEqual(self.metrics["offline_guard"], {"credential_reads": 0, "network_attempts": 0})
        self.assertEqual(self.metrics["isolation"]["pool1_order_reads"], 0)
        negative = rows[design.GEOMETRY_NEGATIVE]
        self.assertEqual(negative["retrieval"]["gate_outcome"], "REJECTED_FLOOR_GEOMETRY_GATE")
        self.assertTrue(negative["byte_equal_to_m0"])
        self.assertEqual(negative["relation_count"], 0)
        for state, row in rows.items():
            if state == design.GEOMETRY_NEGATIVE:
                continue
            self.assertEqual(row["candidate_count"], 48)
            self.assertGreater(row["relation_count"], 0)
            self.assertTrue(row["leakage"]["passed"])
            self.assertLessEqual(row["retrieval"]["injected_utf8_bytes"], 1600)
            rule = row["aligned_memory"][0]["rule"]
            for key in (*memory.ALIGNED_FLOOR_KEYS, "geometry_score", "min_wall_clearance_mm"):
                self.assertIn(key, rule)
            self.assertNotIn("weighing height cost", rule)

    def test_probabilities_and_broad_gains_match_archives(self):
        rows = self.metrics["diagnosis"]
        self.assertEqual(len(rows), 5)
        self.assertEqual(len(rows["00100090/D0003"]["max_fit_labels"]), 13)
        pool = rows["00100555/D0002"]
        self.assertEqual(len(pool["max_fit_labels"]), 18)
        self.assertEqual([p["focus_delta"] for p in pool["repeats"]], [-.06, -.04, -.06])
        self.assertEqual(sum(p["broad_geometric_gain"] for p in pool["repeats"]), 2)
        self.assertEqual(sum(p["strict_geometric_gain"] for p in pool["repeats"]), 0)
        self.assertEqual(sum(p["clear_broad_gain"] for p in pool["repeats"]), 0)


if __name__ == "__main__":
    unittest.main()

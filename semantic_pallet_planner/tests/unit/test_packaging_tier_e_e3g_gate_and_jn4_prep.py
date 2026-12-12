"""Offline E3g gate boundary and historical replay checks."""
from pathlib import Path
import unittest

from semantic_pallet_planner.jev_select import packaging_tier_e_e3g_gate_and_jn4_prep as e3g
from semantic_pallet_planner.jev_select import packaging_tier_e_memory as memory

REPO = Path(__file__).resolve().parents[3]


def candidate(height, score):
    return {"pose": {"z_base_mm": height}, "features": {"geometry_score": score}}


def fixtures():
    vector = dict.fromkeys(memory.TIER_E_FEATURE_WEIGHTS, 0.0)
    query = {
        "route": "CHOICE_REQUIRED", "is_empty_pool": False, "tier_e_features": vector,
        "structural_indicators": {
            "stage": "MIDGAME", "placed_count": 3, "has_same_box_floor_translation": True,
            "fs_strict_pair_count": 1, "candidate_count": 3,
        },
    }
    card = {
        "card_id": "test_floor", "family_id": "F_S_FLOOR_FIT", "status": "EXPLORATION_ACTIVE",
        "private_provenance": {"original_order": "other"},
        "applicability_conditions": {
            "stages": ["MIDGAME"], "placed_count_min": 1, "placed_count_max": 5,
            "placed_footprint_max": 1.0, "key_features": [], "required_tradeoff": "fs_strict_floor_superset",
        },
        "index_query": {"tier_e_features": vector}, "action_guidance": {"rule": "Prefer more free floor."},
        "facts": {"outcome_summary": "Fixture evidence."},
        "counterexamples_and_limits": {"counterexamples": "Ground cases only."},
    }
    criteria = {"C01": candidate(0, 0.69), "C02": candidate(0, 0.68), "C03": candidate(115, 0.73)}
    return query, {"cards": [card]}, criteria


class E3gTests(unittest.TestCase):
    def test_opt_in_uses_inclusive_decimal_margin_and_default_is_unchanged(self):
        query, lib, criteria = fixtures()
        cfg = e3g.diag.retrieval_config(.86)
        before = memory.retrieve_experience(query, lib, cfg)
        self.assertEqual(before, memory.retrieve_experience(query, lib, cfg, public_criteria=criteria))
        self.assertTrue(before[1]["injection_nonempty"])
        for limit, expected in ((0, False), (.0399, False), (.04, True)):
            with self.subTest(limit=limit):
                _, audit = memory.retrieve_experience(
                    query, lib, cfg | {"max_upper_geometry_advantage": limit}, public_criteria=criteria,
                )
                self.assertIs(audit["injection_nonempty"], expected)
                self.assertEqual(audit["floor_geometry_gate"]["upper_advantage"], .04)
        with self.assertRaises(memory.TierEMemoryError):
            memory.retrieve_experience(query, lib, cfg | {"max_upper_geometry_advantage": 0})

    def test_gate_preserves_source_and_tradeoff_rejection_and_floor_only(self):
        query, lib, criteria = fixtures()
        criteria["C03"] = candidate(0, .73)
        cfg = e3g.diag.retrieval_config(.86) | {"max_upper_geometry_advantage": 0}
        def gate(**kwargs):
            return memory.retrieve_experience(query, lib, cfg, public_criteria=criteria, **kwargs)[1]

        self.assertTrue(gate()["floor_geometry_gate"]["passed"])
        self.assertEqual(gate(excluded_sources=["other"])["gate_outcome"], "REJECTED_SOURCE_EXCLUDED")
        query["structural_indicators"]["fs_strict_pair_count"] = 0
        self.assertEqual(gate()["gate_outcome"], "REJECTED_TRADEOFF_GATE")
        self.assertEqual(memory.floor_geometry_competitiveness({}), {
            "floor_max": None, "upper_max": None, "upper_advantage": None,
        })
        self.assertIsNone(memory.floor_geometry_competitiveness({"C01": candidate(110, .7)})["floor_max"])

    def test_archived_inputs_keep_all_three_controls_with_zero_false_hits(self):
        if not all((REPO / rel).exists() for rel in (e3g.step.LIVE, e3g.JN4_COVERAGE, e3g.C1_ARCHIVE)):
            self.skipTest("Missing local E3f or historical replay archive.")
        with e3g.step.offline() as guard:
            cases, library = e3g.gate_cases(REPO)
            result = e3g.evaluate_gate(cases, library)
        self.assertEqual(guard, {"credential_reads": 0, "network_attempts": 0})
        selected = next(row for row in result["sweeps"] if row["limit"] == 0)
        for name in (*e3g.C1_POSITIVES, e3g.FLOOR_CASE):
            self.assertTrue(selected["controls"][name]["hit"], name)
        self.assertFalse(result["controls"]["baseline_3/D0005"]["strict_cross_source_with_gate"]["hit"])
        self.assertEqual(selected["controls"][e3g.UPPER_CASE]["reason"], "REJECTED_FLOOR_GEOMETRY_GATE")
        self.assertEqual(selected["groups"]["JN4"]["steps"], 216)
        self.assertEqual(selected["groups"]["C1"]["no_fs_tradeoff_steps"], 36)
        for group in selected["groups"].values():
            self.assertEqual([group[key] for key in ("no_fs_tradeoff_hits", "cross_stage_hits", "same_source_errors")],
                             [0, 0, 0])


if __name__ == "__main__":
    unittest.main()

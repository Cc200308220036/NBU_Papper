"""Allocation, release guard, inference unit and zero-leakage request assertions."""
from pathlib import Path
import unittest
from unittest.mock import patch

from semantic_pallet_planner.jev_select.contracts import JevSelectError, canonical, digest
from semantic_pallet_planner.jev_select.tier_e import pool1_isolation_guard, replay_decision_prefix
from semantic_pallet_planner.jev_select.tier_e.posterior import project_same_object
from semantic_pallet_planner.jev_select.tier_p.analysis import analyze, signed_rank_exact
from semantic_pallet_planner.jev_select.tier_p.batch import dry_order, first_gate, materialize, matrix, run_formal, source_tags
from semantic_pallet_planner.jev_select.tier_p.manifest import freeze
from semantic_pallet_planner.jev_select.tier_p.retrieval import Gate, load_cards
from semantic_pallet_planner.jev_select.tier_p.wire import M0, M3V1, M3V2, M4, wire_request


REPO = Path(__file__).resolve().parents[3]


class TierPManifestAnalysisTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.manifest = freeze(REPO)

    def test_core_and_expansion_are_ranked_and_denominators_preserved(self):
        rows = self.manifest["orders"]
        self.assertEqual(len({r["component_id"] for r in rows}), 12)
        self.assertEqual([row["rank"] for row in rows], [1, 2, 7, 8] * 3)
        self.assertEqual(self.manifest["history_excluded"], 126)
        self.assertEqual(self.manifest["development_excluded"], 12)
        self.assertEqual([self.manifest["budget"][key]["hard_cap"] for key in ("Core-6", "Full-12")], [1944, 3720])
        negative = next(row for row in rows if row["component_id"] == "00102117")
        self.assertFalse(negative["static_necessary_conditions"]["volume_within_container"])
        self.assertEqual(self.manifest["access"]["holdout_strategy_replays"], 0)
        self.assertEqual(self.manifest["access"]["holdout_candidate_enumerations"], 0)
        self.assertEqual(len(matrix(rows)), 168)

    def test_formal_access_is_blocked_before_any_task_or_transport(self):
        with patch("semantic_pallet_planner.jev_select.tier_p.batch.materialize",
                   side_effect=AssertionError("reached holdout materialization")), pool1_isolation_guard(allow_raw=False):
            with self.assertRaisesRegex(JevSelectError, "TIER_P_P2_AUTHORIZATION_REQUIRED"):
                run_formal(REPO, REPO / "unused", self.manifest, None)
            with self.assertRaisesRegex(JevSelectError, "TIER_P_ORDER_RELEASE_REQUIRED"):
                run_formal(REPO, REPO / "unused", self.manifest, {
                    "phase": "P2", "owner_approval_ref": "fixture", "manifest_digest": digest(self.manifest),
                    "max_sends": 4, "max_retries": 0, "release": "FIRST_ORDER_ONLY",
                }, gate_first_order=False)
            with self.assertRaisesRegex(JevSelectError, "TIER_P_DRY_RUN_DEVELOPMENT_ONLY"):
                dry_order(REPO, self.manifest["orders"][0]["component_id"])

    def test_formal_gate_requires_fourteen_natural_endpoints_and_live_telemetry(self):
        rows = matrix(self.manifest["orders"][:1])
        cid = rows[0]["component"]
        natural = [row | {"termination": "STOP_NO_PHYSICAL_CANDIDATE"} for row in rows]
        self.assertTrue(first_gate(natural, cid))
        self.assertFalse(first_gate(natural, cid, live=True))
        self.assertTrue(first_gate([row | {"observed_input_tokens": [100]} for row in natural], cid, live=True))
        self.assertFalse(first_gate(natural[:-1], cid))

    def test_missing_repeats_dont_become_independent_or_zero_load(self):
        rows = []
        for slot in matrix(self.manifest["orders"]):
            row = slot | {"termination": "NOT_RUN"}
            if slot["component"] == self.manifest["orders"][0]["component_id"] and slot["arm"] in (M0, M4):
                row.update(termination="ALL_ITEMS_PLACED", placed_item_ratio=.5 if slot["arm"] == M0 else .75)
            rows.append(row)
        result = analyze(rows)
        paired = result["cohorts"]["Full-12"]["versus_m0"][M4]["placed_item_ratio"]
        self.assertEqual((paired["complete_components"], len(paired["incomplete_components"])), (1, 11))
        self.assertEqual(paired["paired_mean_delta"], .25)
        self.assertEqual(result["cohorts"]["Full-12"]["arms"][M4]["planned_slots"], 36)
        self.assertEqual(signed_rank_exact([1, 2, 3])["p_two_sided"], .25)

    def test_gated_compact_variants_and_projection_preserve_original_labels(self):
        with pool1_isolation_guard(allow_raw=True):
            manifest, entry, keys = dry_order(REPO, "00100555")
            task = materialize(REPO, entry, keys, formal=False)
            event = replay_decision_prefix(task, data_identity=digest(manifest), ordinal=2)
            gate = Gate(load_cards(REPO))
            base = event["context"]["request_body"]
            wires = {arm: wire_request(base, arm, gate, source_tags(entry)) for arm in (M0, M3V1, M3V2, M4)}
            self.assertEqual(canonical(wires[M0][0]), canonical(wires[M4][0]))
            self.assertTrue(wires[M3V1][1]["gate_hit"])
            self.assertTrue(wires[M3V2][1]["gate_hit"])
            self.assertTrue(all(row[1]["eligible"] for row in wires.values()))
            self.assertEqual(len({row[1]["candidate_label_order_digest"] for row in wires.values()}), 1)
            criteria = wires[M4][2]
            probabilities = {label: float(label == "C26") for label in criteria}
            selected = project_same_object(criteria, probabilities, "C26", True)
            self.assertNotEqual(selected, "C26")
            self.assertEqual(criteria[selected]["pick_object"], criteria["C26"]["pick_object"])
            self.assertEqual(criteria[selected]["pose"]["z_base_mm"], 0)

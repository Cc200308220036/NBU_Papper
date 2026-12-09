"""Targeted unit tests for Tier-E gated experience retrieval, injection hygiene, and anti-leakage.

Compatible with both standard-library `python -m unittest` (Mac Conda NBU) and `pytest` (R7000P).
Performs zero network requests and reads zero credentials.
"""
from __future__ import annotations

import copy
import json
from pathlib import Path
import unittest

from semantic_pallet_planner.jev_select import packaging_tier_e_memory as mem
from semantic_pallet_planner.jev_select.contracts import canonical
from semantic_pallet_planner.jev_select.dataset_j4 import offline_dataset_guard

REPO_ROOT = Path(__file__).resolve().parents[3]
OUTPUTS = REPO_ROOT / "semantic_pallet_planner/outputs"


class TierEGatedMemoryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        with offline_dataset_guard():
            cls.library = mem.build_default_tier_e_library(REPO_ROOT)
            c1_pub = OUTPUTS / "JEV_JM1_C1_REAL_BASELINES_20261112_01/public"
            cls.b3_d3_prefix = json.loads((c1_pub / "baseline_3/D0003/prefix.json").read_text(encoding="utf-8"))
            cls.b3_d3_pool = json.loads((c1_pub / "baseline_3/D0003/pool.json").read_text(encoding="utf-8"))
            cls.b6_d3_prefix = json.loads((c1_pub / "baseline_6/D0003/prefix.json").read_text(encoding="utf-8"))
            cls.b6_d3_pool = json.loads((c1_pub / "baseline_6/D0003/pool.json").read_text(encoding="utf-8"))
            cls.b4_d2_prefix = json.loads((c1_pub / "baseline_4/D0002/prefix.json").read_text(encoding="utf-8"))
            cls.b4_d2_pool = json.loads((c1_pub / "baseline_4/D0002/pool.json").read_text(encoding="utf-8"))
            f00_snap = json.loads((OUTPUTS / "JEV_JN2_20261104_02/inputs/F00.json").read_text(encoding="utf-8"))
            cls.f00_ctx = f00_snap["value"]["snapshot"]["event"]["context"]

    def test_public_boundary_rejects_private_future_pct_and_recursive_memory(self) -> None:
        ms = copy.deepcopy(self.f00_ctx["model_state"])
        ms["memories"] = []
        cr = copy.deepcopy(self.f00_ctx["criteria"])

        for bad_field in (
            "future_items",
            "task_id",
            "reference_action",
            "witness",
            "pct_status",
            "reaction_forces",
            "probabilities",
            "api_key",
        ):
            tainted_state = copy.deepcopy(ms)
            tainted_state[bad_field] = "FORBIDDEN"
            with self.assertRaises(mem.TierEMemoryError):
                mem.query_from_online_public(tainted_state, cr)

            # Nested inside an allowed key must also be caught
            nested_state = copy.deepcopy(ms)
            nested_state["buffer"] = {**nested_state["buffer"], bad_field: "FORBIDDEN"}
            with self.assertRaises(mem.TierEMemoryError):
                mem.query_from_online_public(nested_state, cr)

            tainted_criteria = copy.deepcopy(cr)
            first_key = next(iter(tainted_criteria))
            tainted_criteria[first_key]["features"][bad_field] = 0.99
            with self.assertRaises(mem.TierEMemoryError):
                mem.query_from_online_public(ms, tainted_criteria)

            tainted_saved = copy.deepcopy(self.b3_d3_prefix)
            tainted_saved[bad_field] = "FORBIDDEN"
            with self.assertRaises(mem.TierEMemoryError):
                mem.query_from_saved_public(tainted_saved, self.b3_d3_pool)

            # Nested forbidden key inside an allowed saved_pool row must also be caught
            tainted_pool = copy.deepcopy(self.b3_d3_pool)
            tainted_pool[0]["support"] = {**tainted_pool[0].get("support", {}), bad_field: "FORBIDDEN"}
            with self.assertRaises(mem.TierEMemoryError) as pool_err:
                mem.query_from_saved_public(self.b3_d3_prefix, tainted_pool)
            self.assertEqual(pool_err.exception.code, "NONPUBLIC_INPUT_LEAKAGE")

        # Non-empty memories in online state must be rejected to prevent recursive query drift
        recursive_ms = copy.deepcopy(ms)
        recursive_ms["memories"] = [{"kind": "old"}]
        with self.assertRaises(mem.TierEMemoryError) as ctx_err:
            mem.query_from_online_public(recursive_ms, cr)
        self.assertEqual(ctx_err.exception.code, "RECURSIVE_MEMORY_IN_QUERY_FORBIDDEN")

    def test_online_query_strips_top_load_flag_and_defaults_missing_max_top_load(self) -> None:
        ms = copy.deepcopy(self.f00_ctx["model_state"])
        ms["memories"] = []
        ms["packaging_top_load_limit_enabled"] = False
        for obj in ms["available_objects"] + ms["placed_objects"]:
            obj.pop("max_top_load_kg", None)
        ms_snapshot = copy.deepcopy(ms)
        cr = copy.deepcopy(self.f00_ctx["criteria"])

        q = mem.query_from_online_public(ms, cr)
        self.assertEqual(ms, ms_snapshot)  # caller dict not mutated
        self.assertFalse(q["is_empty_pool"])
        self.assertEqual(q["legacy_9d"]["mean_capacity"], 0.0)
        self.assertEqual(q["tier_e_features"]["buffer_effective_top_load_scaled"], 0.0)
        self.assertEqual(q["tier_e_features"]["buffer_top_load_spread_scaled"], 0.0)

        # Also handle explicit None and empty-pool fallback safely
        ms_none = copy.deepcopy(ms)
        ms_none["available_objects"][0]["max_top_load_kg"] = None
        q_none = mem.query_from_online_public(ms_none, cr)
        self.assertEqual(q_none["legacy_9d"]["mean_capacity"], 0.0)
        q_empty = mem.query_from_online_public(ms_none, {})
        self.assertTrue(q_empty["is_empty_pool"])

    def test_online_and_saved_adapters_produce_identical_public_features(self) -> None:
        # Convert saved baseline_3/D0003 into an online model_state + criteria structure
        pre = self.b3_d3_prefix
        pool = self.b3_d3_pool
        online_state = {
            "units": {"length": "mm", "mass": "kg"},
            "coordinate_convention": "bottom_center_x_right_y_back_z_up_v1",
            "container": copy.deepcopy(pre["container"]),
            "assumptions": {"mass_distribution": "uniform"},
            "placed_objects": [
                {
                    "object_id": f"B{idx:03d}",
                    "dimensions_mm": {
                        "length": o["size_mm"][0],
                        "width": o["size_mm"][1],
                        "height": o["size_mm"][2],
                    },
                    "mass_kg": o["mass_kg"],
                    "stackable": o["stackable"],
                    "max_top_load_kg": o["max_top_load_kg"],
                    "current_top_load_kg": o["area_current_top_load_kg"],
                    "pose": copy.deepcopy(o["pose"]),
                    "oriented_size_mm": list(o["oriented_size_mm"]),
                }
                for idx, o in enumerate(pre["placed_objects"], 1)
            ],
            "available_objects": [
                {
                    "object_id": f"A{idx:03d}",
                    "dimensions_mm": {
                        "length": o["size_mm"][0],
                        "width": o["size_mm"][1],
                        "height": o["size_mm"][2],
                    },
                    "mass_kg": o["mass_kg"],
                    "stackable": o["stackable"],
                    "max_top_load_kg": o["max_top_load_kg"],
                }
                for idx, o in enumerate(pre["buffer"], 1)
            ],
            "buffer": {"capacity": 3, "end_of_stream": False, "pending": []},
            "objective": "test",
            "memories": [],
        }
        alias_map = {o["item_id"]: f"A{idx:03d}" for idx, o in enumerate(pre["buffer"], 1)}
        criteria = {
            f"C{idx:02d}": {
                "pick_object": alias_map[c["pick_item_id"]],
                "pose": copy.deepcopy(c["pose"]),
                "oriented_size_mm": list(c["oriented_size_mm"]),
                "features": {"resulting_max_height_mm": c["resulting_geometry"]["max_height_mm"]},
                "load_changes": [],
            }
            for idx, c in enumerate(pool, 1)
        }

        q_saved = mem.query_from_saved_public(pre, pool)
        q_online = mem.query_from_online_public(online_state, criteria)

        for k, v in q_saved["legacy_9d"].items():
            self.assertAlmostEqual(v, q_online["legacy_9d"][k], places=12, msg=k)
        for k, v in q_saved["tier_e_features"].items():
            self.assertAlmostEqual(v, q_online["tier_e_features"][k], places=12, msg=k)
        self.assertEqual(q_saved["structural_indicators"], q_online["structural_indicators"])

    def test_card_structure_and_action_leakage_guard(self) -> None:
        self.assertEqual(len(self.library["cards"]), 5)
        active = [c for c in self.library["cards"] if c["status"] == "EXPLORATION_ACTIVE"]
        boundary = [c for c in self.library["cards"] if c["status"] == "COUNTEREXAMPLE_BOUNDARY_ONLY"]
        self.assertEqual(len(active), 4)
        self.assertEqual(len(boundary), 1)

        q = mem.query_from_saved_public(self.b4_d2_prefix, self.b4_d2_pool)
        for card in active:
            for tpl in ("compact_structured_v1", "compact_with_public_pool_cue_v1"):
                rendered = mem.render_injection_entry(card, q, tpl)
                self.assertNotIn("private_provenance", rendered)
                self.assertNotIn("00100150", canonical(rendered))
                self.assertNotIn("00100027", canonical(rendered))
                mem.assert_no_action_leakage(rendered)

        for forbidden_snippet in (
            "Prefer candidate C25 over C11",
            "Action E2_6802a5efc30f83eb leaves more floor space",
            "Always place item_05 first",
            "When uncertain, pick the second candidate in criteria",
            "Choose rank 2 option",
            "优先选第二名候选",
            "Place box at (-300, 87.5) on floor",
            "Avoid PCT reaction_force overload",
        ):
            with self.assertRaises(mem.TierEMemoryError):
                mem.assert_no_action_leakage(forbidden_snippet)

    def test_two_stage_gating_stage_tradeoff_similarity_and_source_isolation(self) -> None:
        q_mid_fs = mem.query_from_saved_public(self.b3_d3_prefix, self.b3_d3_pool)
        q_mid_no_fs = mem.query_from_saved_public(self.b6_d3_prefix, self.b6_d3_pool)
        ms_open = copy.deepcopy(self.f00_ctx["model_state"])
        ms_open["memories"] = []
        q_open = mem.query_from_online_public(ms_open, self.f00_ctx["criteria"])

        # 1. Legacy R0 opening library falsely hits on midgame placed_count=3 state!
        legacy_entries, legacy_audit = mem.retrieve_experience(
            q_mid_fs,
            self.library,
            mem.make_retrieval_config("G0_legacy_r0_opening"),
        )
        self.assertEqual(len(legacy_entries), 1)
        self.assertTrue(legacy_audit["injection_nonempty"])

        # 2. Gated opening library cleanly rejects midgame state via Stage Gate, but hits opening state
        gated_open_entries, gated_open_audit = mem.retrieve_experience(
            q_mid_fs,
            self.library,
            mem.make_retrieval_config("G2_gated_compact_opening"),
        )
        self.assertEqual(gated_open_entries, [])
        self.assertEqual(gated_open_audit["gate_outcome"], "REJECTED_STAGE_GATE")

        open_hit_entries, open_hit_audit = mem.retrieve_experience(
            q_open,
            self.library,
            mem.make_retrieval_config("G2_gated_compact_opening"),
        )
        self.assertEqual(len(open_hit_entries), 1)
        self.assertEqual(open_hit_audit["gate_outcome"], "HIT_INJECTED")

        # 3. Full Tier-E gated library hits on baseline_3/D0003 (30 strict FS pairs)
        #    and rejects baseline_6/D0003 (P05: floor actions exist, 0 strict FS pairs -> NO_DIRECTION!)
        full_cfg = mem.make_retrieval_config("G2_gated_compact_full")
        fs_entries, fs_audit = mem.retrieve_experience(q_mid_fs, self.library, full_cfg)
        self.assertEqual(len(fs_entries), 1)
        self.assertEqual(fs_audit["selected_families"], ["F_S_FLOOR_FIT"])
        self.assertNotIn("BOUNDARY_MIDGAME_CROSS_BOX_P02_V1", fs_audit["selected_card_ids"])

        no_fs_entries, no_fs_audit = mem.retrieve_experience(q_mid_no_fs, self.library, full_cfg)
        self.assertEqual(no_fs_entries, [])
        self.assertEqual(no_fs_audit["gate_outcome"], "REJECTED_TRADEOFF_GATE")

        # 4. Source exclusion:
        #    - On baseline_4/D0002 (source 00100027), excluding 00100027 blocks P01 and accepts
        #      cross-source EXP_FS_FLOOR_FIT_C1_V1 (00100150) because similarity >= 0.86;
        #    - On baseline_3/D0003 (source 00100150), excluding 00100150 blocks C1 and rejects
        #      cross-source P01 (score ~0.801 < 0.86) via REJECTED_LOW_SIMILARITY.
        cross_cfg = mem.make_retrieval_config("G2_gated_compact_full_cross_source")
        q_b4_d2 = mem.query_from_saved_public(self.b4_d2_prefix, self.b4_d2_pool)
        cs_entries, cs_audit = mem.retrieve_experience(
            q_b4_d2,
            self.library,
            cross_cfg,
            excluded_sources=["00100027"],
        )
        self.assertEqual(cs_audit["selected_card_ids"], ["EXP_FS_FLOOR_FIT_C1_V1"])
        self.assertEqual(len(cs_entries), 1)

        low_cs_entries, low_cs_audit = mem.retrieve_experience(
            q_mid_fs,
            self.library,
            cross_cfg,
            excluded_sources=["00100150"],
        )
        self.assertEqual(low_cs_entries, [])
        self.assertEqual(low_cs_audit["gate_outcome"], "REJECTED_LOW_SIMILARITY")

        both_excl_entries, both_excl_audit = mem.retrieve_experience(
            q_b4_d2,
            self.library,
            cross_cfg,
            excluded_sources=["00100150", "00100027"],
        )
        self.assertEqual(both_excl_entries, [])
        self.assertFalse(both_excl_audit["injection_nonempty"])

        # 5. Extreme key-feature gap triggers REJECTED_KEY_FEATURE_GAP
        far_query = copy.deepcopy(q_mid_fs)
        far_query["tier_e_features"]["placed_fill"] = 0.75
        strict_gap_cfg = mem.make_retrieval_config("G2_gated_compact_full", max_key_feature_gap=0.10)
        gap_entries, gap_audit = mem.retrieve_experience(far_query, self.library, strict_gap_cfg)
        self.assertEqual(gap_entries, [])
        self.assertEqual(gap_audit["gate_outcome"], "REJECTED_KEY_FEATURE_GAP")

    def test_three_layer_nonempty_accounting_and_compression(self) -> None:
        # Empty pool: library_nonempty=True, retrieval_nonempty=False, injection_nonempty=False
        q_empty = mem.query_from_saved_public(self.b3_d3_prefix, [])
        entries_e, audit_e = mem.retrieve_experience(
            q_empty,
            self.library,
            mem.make_retrieval_config("G2_gated_compact_full"),
        )
        self.assertEqual(entries_e, [])
        self.assertTrue(audit_e["library_nonempty"])
        self.assertFalse(audit_e["retrieval_nonempty"])
        self.assertFalse(audit_e["injection_nonempty"])
        self.assertEqual(audit_e["gate_outcome"], "REJECTED_EMPTY_POOL")

        # Singleton route: even if retrieval matches, injection_nonempty MUST be False
        q_single = mem.query_from_saved_public(self.b3_d3_prefix, self.b3_d3_pool[:1])
        entries_s, audit_s = mem.retrieve_experience(
            q_single,
            self.library,
            mem.make_retrieval_config("G0_legacy_r0_opening"),
        )
        self.assertEqual(entries_s, [])
        self.assertTrue(audit_s["library_nonempty"])
        self.assertTrue(audit_s["retrieval_nonempty"])
        self.assertFalse(audit_s["injection_nonempty"])
        self.assertEqual(audit_s["gate_outcome"], "HIT_SUPPRESSED_BY_ROUTE")

        # Byte compression ratio >= 70% vs legacy verbose JSON
        q_hit = mem.query_from_saved_public(self.b3_d3_prefix, self.b3_d3_pool)
        _, audit_legacy = mem.retrieve_experience(
            q_hit,
            self.library,
            mem.make_retrieval_config("G0_legacy_r0_opening"),
        )
        entries_compact, audit_compact = mem.retrieve_experience(
            q_hit,
            self.library,
            mem.make_retrieval_config("G2_gated_compact_full"),
        )
        self.assertTrue(audit_compact["injection_nonempty"])
        self.assertLess(audit_compact["injected_utf8_bytes"], 0.30 * audit_legacy["injected_utf8_bytes"])

        # Request body builder attaches entries cleanly for CHOICE_REQUIRED and returns None for SINGLETON_BYPASS
        ms = copy.deepcopy(self.f00_ctx["model_state"])
        ms["memories"] = []
        body = mem.inject_into_public_request_state(
            ms,
            self.f00_ctx["criteria"],
            route="CHOICE_REQUIRED",
            model="jev-1.14.0",
            injected_entries=entries_compact,
        )
        self.assertIsNotNone(body)
        self.assertEqual(body["state"]["memories"], entries_compact)
        self.assertEqual(ms["memories"], [])  # caller not mutated
        self.assertIsNone(
            mem.inject_into_public_request_state(
                ms,
                self.f00_ctx["criteria"],
                route="SINGLETON_BYPASS",
                model="jev-1.14.0",
                injected_entries=entries_compact,
            )
        )

    def test_budget_and_no_retry_redlines(self) -> None:
        with self.assertRaises(mem.TierEMemoryError) as e_retry:
            mem.make_retrieval_config("G2_gated_compact_full", max_retries=1)
        self.assertEqual(e_retry.exception.code, "IMPLICIT_RETRY_FORBIDDEN")

        with self.assertRaises(mem.TierEMemoryError) as e_cap:
            mem.make_retrieval_config("G2_gated_compact_full", allow_network=True, max_sends=61)
        self.assertEqual(e_cap.exception.code, "TIER_E_BUDGET_EXCEEDS_60_CALLS")

        with self.assertRaises(mem.TierEMemoryError) as e_off:
            mem.make_retrieval_config("G2_gated_compact_full", allow_network=False, max_sends=4)
        self.assertEqual(e_off.exception.code, "OFFLINE_MODE_REQUIRES_ZERO_SENDS")

        with self.assertRaises(mem.TierEMemoryError) as e_cred:
            mem.make_retrieval_config("G2_gated_compact_full", redact_credentials=False)
        self.assertEqual(e_cred.exception.code, "CREDENTIAL_REDACTION_REQUIRED")

    def test_custom_json_config_override_and_parameter_switching(self) -> None:
        # Verify switching top_k, min_score, and injection_template via JSON dict config
        q_hit = mem.query_from_saved_public(self.b4_d2_prefix, self.b4_d2_pool)
        cfg_k1 = mem.make_retrieval_config(
            "G2_gated_compact_full",
            min_score=0.75,
            top_k=1,
            injection_template="compact_structured_v1",
        )
        cfg_k2_cue = mem.make_retrieval_config(
            "G2_gated_compact_full",
            min_score=0.75,
            top_k=2,
            max_injected_bytes=3200,
            injection_template="compact_with_public_pool_cue_v1",
        )
        entries_k1, _ = mem.retrieve_experience(q_hit, self.library, cfg_k1)
        entries_k2, _ = mem.retrieve_experience(q_hit, self.library, cfg_k2_cue)
        self.assertEqual(len(entries_k1), 1)
        self.assertNotIn("pool_cue", entries_k1[0])
        self.assertEqual(len(entries_k2), 2)
        self.assertIn("pool_cue", entries_k2[0])


if __name__ == "__main__":
    unittest.main()

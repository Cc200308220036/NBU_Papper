"""Unit tests for the shared jev_select.tier_e foundation package."""
from __future__ import annotations

import ast
import copy
import json
from pathlib import Path
import socket
import subprocess
import tempfile
import unittest

from semantic_pallet_planner.jev_select import tier_e
from semantic_pallet_planner.jev_select.contracts import DecisionContext, JevSelectError, digest

REPO_ROOT = Path(__file__).resolve().parents[3]
TIER_E_DIR = REPO_ROOT / "semantic_pallet_planner/src/semantic_pallet_planner/jev_select/tier_e"


def _sample_public_state_and_criteria() -> tuple[dict, dict, dict]:
    state = {
        "units": {"length": "mm", "mass": "kg"},
        "coordinate_convention": "center_xy_base_z",
        "container": {"length_mm": 1200, "width_mm": 800, "max_height_mm": 1500},
        "assumptions": ["axis_aligned_0_90"],
        "placed_objects": [],
        "available_objects": [
            {"object_id": "O1", "dimensions_mm": {"length": 400, "width": 300, "height": 200}},
            {"object_id": "O2", "dimensions_mm": {"length": 400, "width": 300, "height": 200}},
        ],
        "buffer": {"capacity": 4, "count": 2},
        "objective": "pack_compactly",
        "memories": [],
        "packaging_top_load_limit_enabled": True,
    }
    criteria = {
        "C01": {
            "pick_object": "O1",
            "pose": {"x_mm": -400.0, "y_mm": -250.0, "z_base_mm": 0, "yaw_deg": 0},
            "oriented_size_mm": [400, 300, 200],
            "features": {"height_mm": 200},
            "load_changes": [{"object_id": "O0", "increment_top_load_kg": 2.3451, "remaining_top_load_kg": 10.9879}],
        },
        "C02": {
            "pick_object": "O1",
            "pose": {"x_mm": 0.0, "y_mm": 0.0, "z_base_mm": 200, "yaw_deg": 0},
            "oriented_size_mm": [400, 300, 200],
            "features": {"height_mm": 400},
            "load_changes": [],
        },
    }
    body = {
        "model": "jev-test",
        "state": state,
        "questions": {
            "next_action": {
                "type": "choice",
                "instructions": "Select one physically valid placement candidate.",
                "criteria": criteria,
            }
        },
    }
    return state, criteria, body


class TestTierEFoundation(unittest.TestCase):
    def test_static_architecture_hygiene_invariants(self) -> None:
        forbidden_imports = ("unittest.mock", "packaging_tier_e_e3", "packaging_tier_e_probe", "packaging_tier_e_memory")
        for path in sorted(TIER_E_DIR.glob("*.py")):
            src = path.read_text(encoding="utf-8")
            lines = src.splitlines()
            self.assertLessEqual(len(lines), 220, f"{path.name} exceeded 220 lines ({len(lines)})")
            for banned in forbidden_imports:
                self.assertNotIn(banned, src, f"{path.name} must not depend on {banned}")
            tree = ast.parse(src)
            for node in ast.walk(tree):
                if isinstance(node, ast.FunctionDef):
                    fn_lines = node.end_lineno - node.lineno + 1
                    self.assertLessEqual(fn_lines, 80, f"{path.name}:{node.name} exceeded 80 lines ({fn_lines})")

    def test_offline_guard_blocks_pool1_raw_credentials_network_and_subprocess(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool1_file = root / "pool1_tier_p_holdout.json"
            pool1_file.write_text("{}", encoding="utf-8")
            raw_file = root / "raw" / "sample.json"
            raw_file.parent.mkdir(parents=True)
            raw_file.write_text("{}", encoding="utf-8")
            env_file = root / ".env.local"
            env_file.write_text("X=1\n", encoding="utf-8")
            pool1_link = root / "innocent_link.json"
            pool1_link.symlink_to(pool1_file)

            with tier_e.offline_archive_guard() as counters:
                with self.assertRaises(PermissionError):
                    pool1_file.read_text(encoding="utf-8")
                with self.assertRaises(PermissionError):
                    pool1_link.read_text(encoding="utf-8")
                with self.assertRaises(PermissionError):
                    raw_file.read_text(encoding="utf-8")
                with self.assertRaises(PermissionError):
                    env_file.read_text(encoding="utf-8")
                with self.assertRaises(PermissionError):
                    socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                with self.assertRaises(PermissionError):
                    subprocess.Popen(["echo", "blocked"])
                info = tier_e.collect_runtime_env(REPO_ROOT)

            self.assertEqual(counters["blocked_pool1"], 2)
            self.assertEqual(counters["blocked_raw"], 1)
            self.assertEqual(counters["blocked_credentials"], 1)
            self.assertGreaterEqual(counters["blocked_network"], 1)
            self.assertEqual(counters["blocked_subprocess"], 1)
            self.assertEqual(len(info["git_head"]), 40)

    def test_read_git_head_linked_worktree_commondir_packed_refs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            common = root / "main.git"
            wt_git = common / "worktrees" / "wt1"
            wt_git.mkdir(parents=True)
            (wt_git / "HEAD").write_text("ref: refs/heads/dev/test\n", encoding="utf-8")
            (wt_git / "commondir").write_text("../..\n", encoding="utf-8")
            sha = "a" * 40
            (common / "packed-refs").write_text(f"{sha} refs/heads/dev/test\n", encoding="utf-8")
            wt_repo = root / "wt1_checkout"
            wt_repo.mkdir()
            (wt_repo / ".git").write_text(f"gitdir: {wt_git}\n", encoding="utf-8")
            self.assertEqual(tier_e.read_git_head(wt_repo), sha)

    def test_safe_env_snapshot_filters_secrets(self) -> None:
        snap = tier_e.safe_env_snapshot({
            "PATH": "/usr/bin",
            "TYPESAFE_API_KEY": "secret-val",
            "CUSTOM_AUTH_TOKEN": "tok-val",
            "LANG": "en_US.UTF-8",
        })
        self.assertEqual(snap, {"PATH": "/usr/bin", "LANG": "en_US.UTF-8"})

    def test_public_2d_floor_enrichment_and_zero_leakage_audit(self) -> None:
        state, criteria, f0_body = _sample_public_state_and_criteria()
        orig_criteria = copy.deepcopy(criteria)
        enriched = tier_e.enrich_public_criteria_2d_floor(state, criteria)
        self.assertEqual(criteria, orig_criteria)
        self.assertEqual(enriched["C01"]["features"]["visible_buffer_floor_fit_count"], 1)
        self.assertEqual(enriched["C01"]["features"]["min_wall_clearance_mm"], 0.0)
        self.assertIsNone(enriched["C02"]["features"]["visible_buffer_floor_fit_count"])
        self.assertEqual(enriched["C02"]["features"]["min_wall_clearance_mm"], 250.0)

        f1_body = copy.deepcopy(f0_body)
        f1_body["questions"]["next_action"]["criteria"] = enriched
        audit = tier_e.audit_request_body_zero_leakage(
            f1_body, expected_criteria_labels=["C01", "C02"], reference_no_memory_body=f1_body, base_f0_body=f0_body
        )
        self.assertTrue(audit["passed"])
        self.assertIn("f1_vs_f0_public_2d_equivalence", audit["checks"])

        bad_mem = copy.deepcopy(f0_body)
        bad_mem["state"]["memories"] = [{"hint": "Always pick C01"}]
        with self.assertRaises(JevSelectError):
            tier_e.audit_request_body_zero_leakage(bad_mem, expected_criteria_labels=["C01", "C02"], reference_no_memory_body=f0_body)

        bad_feat = copy.deepcopy(f0_body)
        bad_feat["questions"]["next_action"]["criteria"]["C01"]["features"]["pareto_rank"] = 1
        with self.assertRaises(JevSelectError):
            tier_e.audit_request_body_zero_leakage(bad_feat, expected_criteria_labels=["C01", "C02"], reference_no_memory_body=bad_feat)

        compact = tier_e.render_wire_request(f0_body, tier_e.COMPACT_ANCESTORS)
        self.assertEqual(compact["questions"]["next_action"]["criteria"]["C01"]["load_changes"][0]["inc_kg"], 2.346)
        self.assertEqual(compact["questions"]["next_action"]["criteria"]["C01"]["load_changes"][0]["rem_kg"], 10.987)
        self.assertIn("increment_top_load_kg", f0_body["questions"]["next_action"]["criteria"]["C01"]["load_changes"][0])

    def test_dataset_manifest_pool1_lock_disjoint_and_mmap_decode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            p1 = root / "pool1_formal.json"
            p1.write_text(json.dumps({"pool": tier_e.FORMAL_POOL_TAG, "orders": []}), encoding="utf-8")
            with self.assertRaises(JevSelectError):
                tier_e.load_pool_manifest(root, Path("pool1_formal.json"))

            p2 = root / "pool2_dev.json"
            order_obj = {"item_sequence": {"1": {"length/mm": 300}}, "properties": {"id": 1}}
            entry = {
                "component_id": "00100999",
                "representative_raw_key": "00100999",
                "representative_order_digest": digest(order_obj),
            }
            p2.write_text(json.dumps({"pool": tier_e.DEV_POOL_TAG, "orders": [entry]}), encoding="utf-8")
            manifest, entries = tier_e.load_pool_manifest(root, Path("pool2_dev.json"))
            self.assertEqual(manifest["pool"], tier_e.DEV_POOL_TAG)
            self.assertIn("00100999", entries)

            corpus = root / "corpus.json"
            corpus.write_text(
                '{"00100999": ' + json.dumps(order_obj) + ', "00101000": {"item_sequence": {}}}',
                encoding="utf-8",
            )
            decoded = tier_e.decode_authorized_bedbpp_order(corpus, entry, allowed_keys={"00100999"})
            self.assertEqual(decoded, order_obj)
            with self.assertRaises(JevSelectError):
                tier_e.decode_authorized_bedbpp_order(corpus, entry, allowed_keys={"00100001"})

        tier_e.assert_disjoint_pools(["F1"], ["D1"], ["E1"])
        with self.assertRaises(JevSelectError):
            tier_e.assert_disjoint_pools(["F1"], ["F1"], ["E1"])

    def test_local_baseline_selector_methods_and_validation(self) -> None:
        ctx = DecisionContext.from_dict({
            "version": "jev_decision_context_v5",
            "decision_id": "T_D0001",
            "task_id": "T",
            "request_body": {"model": "jev-test"},
            "local_binding": {"task_id": "T", "decision_id": "T_D0001"},
            "criteria": {
                "C01": {"pick_object": "O1", "features": {"geometry_score": 0.2}, "pose": {"x_mm": 0, "y_mm": 0, "z_base_mm": 0, "yaw_deg": 0}},
                "C02": {"pick_object": "O1", "features": {"geometry_score": 0.9}, "pose": {"x_mm": 0, "y_mm": 0, "z_base_mm": 0, "yaw_deg": 0}},
            },
            "display_mapping": {"C01": {"candidate_id": "cand_1"}, "C02": {"candidate_id": "cand_2"}},
            "candidate_bundle_digest": "0" * 64,
            "context_digest": "1" * 64,
        })
        for geom_name in ("local_geometry", "local_geometry_test_double"):
            res = tier_e.LocalBaselineSelector(geom_name).select(ctx, decision_id="T_D0001")
            self.assertEqual(res.data["selected_display_id"], "C02")
        for first_name in ("local_first", "local_first_test_double"):
            res = tier_e.LocalBaselineSelector(first_name).select(ctx, decision_id="T_D0001")
            self.assertEqual(res.data["selected_display_id"], "C01")
        with self.assertRaises(JevSelectError):
            tier_e.LocalBaselineSelector("typo_local_geometry")

    def test_reporting_redaction_bundle_and_denominator_summary(self) -> None:
        redacted = tier_e.redact_mapping({"nested": ({"api_key": "sk-1234567890123456", "ok": 1},)})
        self.assertIsInstance(redacted["nested"], tuple)
        self.assertEqual(redacted["nested"][0]["api_key"], "[REDACTED]")
        with self.assertRaises(JevSelectError):
            tier_e.assert_desensitized_text("leaked /Users/alice/secret.txt")
        with self.assertRaises(JevSelectError):
            tier_e.assert_desensitized_text("token sk-abcdefghijklmnop")

        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "EXP_TIER_E_TEST"
            card = tier_e.render_exp_card(
                title="Test Card", hypothesis="H0", inputs="Pool2", arms=["M0", "M1"],
                budget="max_sends=0, max_retries=0", decision_rule="GO if improved",
            )
            receipts = tier_e.write_tier_e_bundle(
                out_dir, exp_card=card, config={"api_key": "sk-1234567890123456", "max_retries": 0},
                results=[], metrics={"planned_total": 0}, summary="# Summary\nAll clean.\n",
            )
            self.assertEqual(set(receipts), {"exp_card.md", "config.json", "results.json", "metrics.json", "summary.md"})
            self.assertTrue((out_dir / "raw").is_dir())
            self.assertFalse((out_dir / "code_snapshot").exists())
            self.assertIn("[REDACTED]", (out_dir / "config.json").read_text(encoding="utf-8"))

        summary = tier_e.summarize_denominator([
            {"status": "COMPLETED", "stability_status": "STABLE"},
            {"status": "PREDICTED_STATIC_INSTABILITY", "stability_status": "UNSTABLE"},
            {"status": "NOT_RUN", "stability_status": None},
        ])
        self.assertEqual(summary["planned_total"], 3)
        self.assertEqual(summary["monitor_counts"]["STABLE"], 1)
        self.assertEqual(summary["monitor_counts"]["UNSTABLE"], 1)
        self.assertEqual(summary["status_counts"]["NOT_RUN"], 1)


if __name__ == "__main__":
    unittest.main()

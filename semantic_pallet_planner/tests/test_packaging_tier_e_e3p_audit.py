"""Offline audit guards, fixed public tie rule and seam-fragmentation behavior."""
from pathlib import Path
import os
import socket
import unittest
from unittest.mock import patch

from semantic_pallet_planner.jev_select import packaging_tier_e_e3p_audit as audit
from semantic_pallet_planner.jev_select import packaging_tier_e_e3p_layer as layer


def box(label, x, y, z, length, width, height, *, yaw=0):
    return {"object_id": label, "stackable": True, "oriented_size_mm": [length, width, height],
            "pose": {"x_mm": x, "y_mm": y, "z_base_mm": z, "yaw_deg": yaw}}


class E3pAuditTests(unittest.TestCase):
    def test_offline_guard_blocks_open_enumeration_network_and_credential_lookup(self):
        with audit.offline_guard():
            with self.assertRaisesRegex(PermissionError, "formal pool"):
                Path("pool1_tier_p_holdout.json").open()
            with self.assertRaisesRegex(PermissionError, "formal pool"):
                list(Path("pool1").iterdir())
            with self.assertRaisesRegex(PermissionError, "network"):
                socket.socket()
            with self.assertRaisesRegex(PermissionError, "credential"):
                os.getenv("TYPESAFE_API_KEY")
            with self.assertRaisesRegex(PermissionError, "credential or formal pool"):
                Path(".env").read_text()

    def test_raw_decode_rejects_any_key_absent_from_pool2_before_open(self):
        repo = Path(__file__).resolve().parents[2]
        with audit.offline_guard():
            _, entries = audit.development_manifest(repo)
            with patch.object(Path, "open", side_effect=AssertionError("must refuse before any file open")):
                with self.assertRaisesRegex(RuntimeError, "outside the sealed development manifest"):
                    audit.load_development_order(repo, entries, "unlisted")

    def test_native_archive_coverage_and_candidate_binding(self):
        repo = Path(__file__).resolve().parents[2]
        with audit.offline_guard():
            result = audit.historical_near_ties(repo)
        self.assertEqual(sum(archive["archived"] for archive in result.values()), 48)
        for archive in result.values():
            for row in archive["rows"]:
                self.assertIn(row["native"], row["eligible"])
                self.assertIn(row["selected"], row["eligible"])
                if row["changed"]:
                    self.assertGreater(len(row["eligible"]), 1)

    def test_raised_layer_detects_whole_face_loss_at_seam(self):
        placed = [box("upper_left", -30, 20, 120, 60, 40, 40),
                  box("lower_left", -30, -20, 120, 60, 40, 40),
                  box("right", 30, 20, 120, 60, 40, 40)]
        state = {"placed_objects": placed, "container": {"max_height_mm": 500}}
        aligned = box("incoming", -30, 20, 160, 60, 40, 40)
        rotated = box("incoming", -30, 0, 160, 40, 60, 40, yaw=90)
        aligned.update(pick_object="incoming", features={"geometry_score": 0.5, "com_margin_mm": 20,
                                                         "supported_by": ["upper_left"]})
        rotated.update(pick_object="incoming", features={"geometry_score": 0.6, "com_margin_mm": 9,
                                                         "supported_by": ["upper_left", "lower_left"]})
        self.assertEqual(layer.intact_deck(state, 160, aligned), ["lower_left", "right"])
        self.assertEqual(layer.intact_deck(state, 160, rotated), ["right"])
        self.assertEqual(layer.layer_choice(state, {"C01": aligned, "C02": rotated}, "C02"), ("C01", True))

    def test_near_tie_uses_decimal_boundary_and_keeps_exact_policy_ties(self):
        criteria = {
            "C01": {"features": {"geometry_score": 0.7, "com_margin_mm": 7, "supported_by": ["A", "B"]}},
            "C02": {"features": {"geometry_score": 0.7, "com_margin_mm": 7, "supported_by": ["A"]}},
            "C03": {"features": {"geometry_score": 0.9, "com_margin_mm": 20, "supported_by": ["A"]}},
        }
        self.assertEqual(layer.near_tie_choice(criteria, "C01", {"C01": 0.07, "C02": 0.06, "C03": 0.05}),
                         ("C02", ["C01", "C02"]))
        criteria["C01"]["features"] = criteria["C02"]["features"]
        self.assertEqual(layer.near_tie_choice(criteria, "C01", {"C01": 0.07, "C02": 0.06, "C03": 0.05})[0],
                         "C01")
        with self.assertRaisesRegex(ValueError, "candidate pool"):
            layer.near_tie_choice(criteria, "C01", {"C01": 1})

    def test_stop_loss_rejects_new_refusal_and_single_band_signal(self):
        qualified = {"orders": 4, "win": 1, "loss": 0, "net_placed": 1}
        total = qualified | {"orders": 12, "win": 3, "new_monitor_stops": 0, "technical_stops": 0}
        summary = {policy: {"all": dict(total), **{f"{lo}–{hi}": dict(qualified) for lo, hi in audit.BANDS}}
                   for policy in layer.POLICIES}
        self.assertTrue(audit.qualifies(summary))
        one = summary[layer.POLICIES[0]]
        one["31–40"]["win"] = 0
        self.assertFalse(audit.qualifies(summary))
        one["31–40"]["win"] = 1
        one["all"]["new_monitor_stops"] = 1
        self.assertFalse(audit.qualifies(summary))


if __name__ == "__main__":
    unittest.main()

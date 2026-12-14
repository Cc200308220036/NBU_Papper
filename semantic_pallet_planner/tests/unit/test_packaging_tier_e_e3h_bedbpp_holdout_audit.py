"""Offline regression tests for the E3h holdout split and replay boundary."""
from pathlib import Path
import unittest
from unittest.mock import patch

from semantic_pallet_planner.jev_select import packaging_tier_e_e3h_bedbpp_holdout_audit as h

REPO = Path(__file__).resolve().parents[3]


def synthetic_components():
    components = {}
    for low, _ in h.BANDS:
        for index in range(7):
            key = f"fixture-{low}-{index}"
            components[key] = h.Component(key, (key,), (key,), "UNKNOWN_EXPOSURE", low)
    for i in range(126):
        key = f"historical-{i}"
        exposure = "TRAIN_DEV_OR_REAL_RUN" if i < 64 else "HISTORICAL_TEST"
        components[key] = h.Component(key, (key,), (key,), exposure, h.BANDS[i % 3][0])
    return components


class HoldoutTests(unittest.TestCase):
    def test_hash_split_is_fixed_and_excludes_all_126_components(self):
        components = synthetic_components()
        a, b, historical, _ = h.split_components(components)
        self.assertEqual((len(a), len(b), len(historical)), (6, 12, 126))
        self.assertEqual((a, b), h.split_components(dict(reversed(list(components.items()))))[:2])
        formal = [row.component_id for row in a]
        dev = [row.component_id for row in b]
        self.assertFalse(set(formal) & set(dev))
        self.assertFalse((set(formal) | set(dev)) & historical)
        for lo, hi in h.BANDS:
            self.assertEqual(sum(lo <= row.item_count <= hi for row in a), 2)
            self.assertEqual(sum(lo <= row.item_count <= hi for row in b), 4)
        for corrupted in ([formal[0], *dev], [next(iter(historical)), *dev]):
            with self.assertRaisesRegex(ValueError, "isolation"):
                h.assert_isolation(formal, corrupted, historical)

    def test_formal_and_old_components_are_blocked_before_any_runtime_task(self):
        manifests = {
            h.FORMAL: {"orders": [{"component_id": "formal"}]},
            h.DEVELOPMENT: {"orders": [{"component_id": "dev"}],
                            "recorded_exposure_and_test_component_ids": ["previous"]},
        }
        with h.step.offline() as guard, patch.object(h.episode, "run_episode") as episode:
            with patch.object(h, "development_task") as task:
                for candidate in ("formal", "previous", "unknown"):
                    with self.assertRaisesRegex(ValueError, "Replay forbidden"):
                        h.authorize_development(candidate, manifests)
                h.authorize_development("dev", manifests)
                manifests[h.DEVELOPMENT]["orders"] = [{"component_id": "formal"}]
                with patch.object(h.memory, "build_default_tier_e_library", return_value={"cards": []}), \
                        patch.object(h, "load_normalizer"), \
                        patch.object(h.diag, "read_json", return_value={"weight_class_thresholds_kg": {}}):
                    components = {"previous": h.Component("previous", ("previous",), (), "HISTORICAL_TEST", 15)}
                    with self.assertRaisesRegex(ValueError, "Component isolation"):
                        h.replay_development(REPO, manifests, {}, components, {}, {})
                episode.assert_not_called()
                task.assert_not_called()
        self.assertEqual(guard, {"credential_reads": 0, "network_attempts": 0})

    def test_static_audit_preserves_failed_geometry_without_dropping_order(self):
        container = {"length_mm": 12, "width_mm": 10, "max_height_mm": 8, "max_payload_kg": 10}
        entries = [{"length/mm": 10, "width/mm": 12, "height/mm": 9, "weight/kg": 11}]
        checks = h.static_screen(entries, container)
        self.assertEqual(checks["static_screen_status"], "STATIC_SCREEN_FAILED")
        self.assertEqual(checks["item_dimension_failure_ordinals"], [1])
        self.assertFalse(checks["payload_within_container"])
        self.assertEqual(checks["feasibility_status"], "UNKNOWN")

    def test_saved_archive_validates_and_freezes_without_runtime_or_candidate_use(self):
        if not all((REPO / rel).is_file() for rel in h.INPUT_SHA):
            self.skipTest("Historical BED-BPP audit or raw corpus is unavailable.")
        with h.step.offline() as guard, patch.object(h.episode, "run_episode") as episode:
            with patch.object(h, "development_task") as task:
                manifests, *_ = h.prepare(REPO)
                formal = manifests[h.FORMAL]
                dev = manifests[h.DEVELOPMENT]
                self.assertEqual((len(formal["orders"]), len(dev["orders"])), (6, 12))
                self.assertEqual(formal["future_budget"]["formal_slots_executed"], 0)
                self.assertEqual(formal["future_budget"]["conservative_send_upper_bound"],
                                 4 * sum(row["items"] for row in formal["orders"]))
                self.assertTrue(all(row["historical_exposure_status"] == "UNKNOWN_EXPOSURE"
                                    for row in formal["orders"] + dev["orders"]))
                episode.assert_not_called()
                task.assert_not_called()
        self.assertEqual(guard, {"credential_reads": 0, "network_attempts": 0})


if __name__ == "__main__":
    unittest.main()

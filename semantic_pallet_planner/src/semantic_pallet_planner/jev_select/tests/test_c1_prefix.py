"""Startup checks use archived C1 bytes without dispatching an episode."""
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from semantic_pallet_planner.jev_select import candidates, episode, packaging_archive_prefix as archive
from semantic_pallet_planner.jev_select import packaging_c1_prefix as c1
from semantic_pallet_planner.jev_select import packaging_pair_driver as driver
from semantic_pallet_planner.jev_select.contracts import JevSelectError, canonical, validate_schema
from semantic_pallet_planner.jev_select.packaging_versions import JM_C1_PREFIX_IMPORT, JM_D1_PROTOCOLS, JM_PAIR_DRIVER_PROTOCOLS
from semantic_pallet_planner.jev_select.stability import exact_adapter, monitor

ROOT = Path(__file__).resolve().parents[5]


class C1PrefixTests(TestCase):
    @classmethod
    def setUpClass(cls):
        with (patch.object(episode, "run_episode", side_effect=AssertionError("episode dispatched")),
              patch.object(candidates.CandidateProvider, "build", side_effect=AssertionError("candidate rebuilt")),
              patch.object(monitor, "monitor_selected_action", side_effect=AssertionError("new monitor called")),
              patch.object(exact_adapter, "solve_network", side_effect=AssertionError("stability solved"))):
            cls.material = c1.import_prefix(ROOT, "offline_startup_test")

    def test_both_starts_round_trip_with_same_prefix_and_distinct_actions(self):
        material = archive.strict_load(canonical(self.material))
        checked = c1.validate_import(ROOT, material)
        a, b = [checked["starts"][role] for role in ("A", "B")]
        self.assertNotEqual(a["job_id"], b["job_id"])
        self.assertEqual(a["state"], b["state"])
        self.assertEqual([c["item_id"] for c in checked["inherited_commits"]], ["item_02", "item_04", "item_03"])
        self.assertEqual(len({c["monitor_result_digest"] for c in checked["inherited_commits"]}), 3)
        self.assertEqual(checked["real_calls_authorized"], 0)
        for cp, label, identifier in ((a, "C11", "E2_0b65efff8174d708"), (b, "C25", "E2_6802a5efc30f83eb")):
            event = cp["pending_event"]
            self.assertEqual((cp["cursor"], cp["state"]["placed_count"], cp["phase"]), (6, 3, "SELECTED"))
            self.assertEqual(cp["events"], [])
            self.assertEqual(len(event["bundle"]["selectable_candidates"]), 48)
            self.assertEqual(event["selection"]["selected_display_id"], label)
            self.assertEqual(event["selection"]["selected_candidate_id"], identifier)
            self.assertEqual(event["selection"]["model_call_count"], 0)
            self.assertEqual(event["proposed_action"]["candidate_id"], identifier)
            self.assertIsNone(event["monitor"])
            self.assertIsNone(event["action"])

    def test_resealed_cursor_actions_and_inherited_commits_are_rejected(self):
        for mutation in ("cursor", "action", "monitor"):
            with self.subTest(mutation=mutation):
                material = deepcopy(self.material)
                a = material["starts"]["A"]
                if mutation == "cursor":
                    a["cursor"] = 4
                elif mutation == "action":
                    a["pending_event"]["selection"]["selected_candidate_id"] = "E2_6802a5efc30f83eb"
                else:
                    material["inherited_commits"][0]["monitor_result_digest"] = "0" * 64
                archive.seal(a)
                archive.seal(material)
                with self.assertRaisesRegex(JevSelectError, "c1_prefix_startup_material_changed"):
                    c1.validate_import(ROOT, material)

    def test_unregistered_runtime_and_historical_cursor_guard(self):
        for schema in ("jm_v13_start", "jm_v13_execution", "checkpoint_v13"):
            with self.subTest(schema=schema), self.assertRaises(JevSelectError):
                validate_schema(schema, self.material)
        self.assertNotIn(JM_C1_PREFIX_IMPORT, JM_D1_PROTOCOLS | JM_PAIR_DRIVER_PROTOCOLS)
        minimum = {"material": {"retained": {"arrival_cursor": 6}}}
        with self.assertRaisesRegex(JevSelectError, "pair_prefix_cursor"):
            driver.initial_checkpoint(minimum)

    def test_pinned_original_missing_or_changed(self):
        registered = archive.strict_load(c1.REGISTRATION.read_bytes())
        reference = next(iter(registered["files"]))
        with TemporaryDirectory() as directory:
            root = Path(directory)
            with self.assertRaisesRegex(JevSelectError, "c1_prefix_missing_original"):
                c1.import_prefix(root, "missing_archive")
            present = root / reference
            present.parent.mkdir(parents=True)
            present.write_text("{}\n")
            with self.assertRaisesRegex(JevSelectError, "c1_prefix_original_bytes_changed"):
                c1.import_prefix(root, "changed_archive")

"""Zero-network tests for E3l posterior projection."""
from copy import deepcopy
from pathlib import Path
import unittest
from unittest.mock import patch

from semantic_pallet_planner.jev_select import packaging_tier_e_e3l_posterior_projection as exp

REPO = Path(__file__).resolve().parents[3]


def row(box, *, dominated=False, z=0, geometry=.5, wall=0):
    features = {"geometry_score": geometry, "min_wall_clearance_mm": wall}
    if z == 0:
        features["is_floor_fit_dominated"] = dominated
    return {"pick_object": box, "pose": {"z_base_mm": z}, "features": features}


class ProjectionTests(unittest.TestCase):
    def setUp(self):
        self.criteria = {
            "C01": row("B1", dominated=True),
            "C02": row("B1", z=100),
            "C03": row("B3"),
            "C04": row("B2"),
            "C05": row("B1"),
        }
        self.specs = {"B1": (580, 390, 160, 9.16, 27), "B2": (580, 390, 160, 9.16, 27),
                      "B3": (580, 390, 90, 9.16, 27)}
        self.probabilities = dict(zip(self.criteria, (.30, .25, .20, .15, .10)))

    def call(self, method, *, original="C01", gate=True):
        return exp.project(self.criteria, self.specs, self.probabilities, original, gate, method)

    def test_naive_can_escape_to_upper_and_scopes_preserve_floor(self):
        before = deepcopy(self.criteria)
        expected = (("M4-NaiveMask", "C02"), ("any_floor", "C03"),
                    ("same_physical_spec", "C04"), ("same_object_id", "C05"))
        for method, label in expected:
            with self.subTest(method=method):
                self.assertEqual(self.call(method), (label, "PROJECTED"))
        self.assertEqual(self.criteria, before)

    def test_passthrough_on_gate_miss_and_non_dominated_floor_or_upper(self):
        self.assertEqual(self.call("any_floor", gate=False), ("C01", "GATE_MISS"))
        self.assertEqual(self.call("same_object_id", original="C05"), ("C05", "M0_NOT_DOMINATED_FLOOR"))
        self.assertEqual(self.call("same_object_id", original="C02"), ("C02", "M0_NOT_DOMINATED_FLOOR"))
        self.criteria["C05"]["features"]["is_floor_fit_dominated"] = True
        self.assertEqual(self.call("same_object_id"), ("C01", "NO_ADMISSIBLE_REPLACEMENT"))

    def test_ties_geometry_then_wall_then_stable_label(self):
        self.probabilities.update(C03=.15, C04=.15, C05=.15)
        self.criteria["C04"]["features"]["geometry_score"] = .7
        self.criteria["C04"]["features"]["min_wall_clearance_mm"] = 50
        self.assertEqual(self.call("any_floor")[0], "C04")
        self.criteria["C05"]["features"]["geometry_score"] = .7
        self.assertEqual(self.call("any_floor")[0], "C05")
        self.criteria["C04"]["features"]["min_wall_clearance_mm"] = 0
        self.assertEqual(self.call("any_floor")[0], "C04")

    def test_physical_spec_includes_package_top_load(self):
        ref = {"object_id": "B1", "dimensions_mm": {"height": 160, "length": 580, "width": 390},
               "mass_kg": 9.16, "max_top_load_kg": 27}
        self.assertEqual(exp.physical_spec(ref), exp.physical_spec(ref | {"object_id": "B2"}))
        self.assertNotEqual(exp.physical_spec(ref), exp.physical_spec(ref | {"max_top_load_kg": 26}))


class ArchiveTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        paths = [REPO / archive / "raw" / f"{exp.design.raw_slot(archive, stem, 1, exp.M0)}.request.json"
                 for archive, _, stem, _ in exp.design.STATES.values()]
        paths.extend(REPO / path for path in (exp.pool.POOL2, exp.holdout.RAW, exp.ablation.LIVE / "config.json"))
        if not all(path.is_file() for path in paths):
            raise unittest.SkipTest("Frozen experiment archives unavailable")
        original_open = Path.open

        def guarded_open(path, *args, **kwargs):
            if path.name == "pool1_tier_p_holdout.json":
                raise AssertionError("Formal manifest cannot be opened")
            return original_open(path, *args, **kwargs)

        with exp.step.offline() as guard, patch.object(Path, "open", guarded_open), patch.object(
                exp.pool, "load_target_order", wraps=exp.pool.load_target_order) as raw_loader:
            cls.targets = exp.load_targets(REPO)
            cls.slots = exp.single_steps(cls.targets)
            cls.loaded_ids = [call.args[1]["component_id"] for call in raw_loader.call_args_list]
        cls.guard = dict(guard)

    def test_archive_denominators_twins_and_projection_monitors(self):
        self.assertEqual(self.loaded_ids, list(exp.pool.TARGETS))
        self.assertEqual(self.guard, {"credential_reads": 0, "network_attempts": 0})
        self.assertEqual(len(self.slots), 24)
        self.assertEqual(sum(row["actions"][exp.V2]["status"] == "OBSERVED" for row in self.slots), 6)
        self.assertEqual(exp.twin_evidence(self.targets["00100555/D0002"])["boxes"], ["B005", "B004"])
        for row in self.slots:
            for arm in exp.SCOPES:
                action = row["actions"][arm]
                self.assertFalse(action["floor_to_upper"])
                self.assertIn(action["v2"]["status"], {"STABLE", "UNSTABLE", "UNASSESSABLE"})
                if row["state"] == "00100150/D0003":
                    self.assertEqual(action["reason"], "GATE_MISS")
                    self.assertFalse(action["changed"])

    def test_branch_first_action_bound_and_all_selected_steps_monitored(self):
        with exp.step.offline() as guard:
            run = exp.replay_suffix(self.targets[exp.BASELINE], "C02", "local_geometry")
        self.assertEqual(run["trajectory"][0]["label"], "C02")
        self.assertGreaterEqual(run["placed_items"], 2)
        self.assertTrue(all(row["monitor_status"] for row in run["trajectory"] if row["label"]))
        self.assertEqual(guard, {"credential_reads": 0, "network_attempts": 0})


if __name__ == "__main__":
    unittest.main()

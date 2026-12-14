"""Unittest equivalents of the figure-1 equilibrium and monitoring checks."""
import math
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from semantic_pallet_planner.jev_select import episode, execution, stability
from semantic_pallet_planner.jev_select.candidates import CandidateProvider
from semantic_pallet_planner.jev_select.config import generator_config
from semantic_pallet_planner.jev_select.contracts import CandidateBundle, digest
from semantic_pallet_planner.jev_select.stability import balance_adapter
from semantic_pallet_planner.jev_select.tier_e import LocalBaselineSelector, pool1_isolation_guard
from semantic_pallet_planner.jev_select.tier_p.batch import dry_order, materialize, source_tags
from semantic_pallet_planner.jev_select.tier_p.runner import configuration, run_slot
from semantic_pallet_planner.domain import internal_item, restore_placed
from semantic_pallet_planner.planner.constraints import evaluate_pose

from semantic_pallet_planner.tests.unit.test_tier_p_runner import Interrupted, fixture_task, item


C = (1000, 800, 1000)


def box(name, size, mass, position):
    return stability.BoxInput(name, size, mass, position, 0)


def pillars(points):
    return tuple(box(f"p{index}", (40, 40, 100), 1, (*point, 0)) for index, point in enumerate(points))


def replace_with_constructed_ancestor_action(self, state, observation, generator, *, config):
    """Choose a physical singleton whose ancestor cut is known to be infeasible."""
    bundle = ORIGINAL_BUILD(self, state, observation, generator, config=config).data
    pending = {entry["item"]["item_id"]: entry["item"] for entry in state["pending_items"]}
    poses = {"base": (-70, -100, 0), "shelf": (-70, -100, 100), "top": (70, -50, 200), "later": (-300, -300, 0)}
    name = next(key for key in poses if key in pending)
    obj = internal_item(pending[name])
    x, y, z = poses[name]
    cfg = generator_config()
    cfg["container"] = state["container"]
    raw, error = evaluate_pose(obj, restore_placed(state["placed_items"]), x, y, z, *obj["dimensions"][:2], 0, cfg)
    if error:
        raise AssertionError(error)
    pool = [raw["visible"]]
    bundle.update(physical_candidates=pool, physical_digest=digest(pool), selectable_candidates=[],
                  selectable_digest=digest([]), selectable_pool="unfiltered")
    return CandidateBundle.from_dict(bundle)


ORIGINAL_BUILD = CandidateProvider.build


class TierPStabilityCompatibilityTests(unittest.TestCase):
    def assert_equilibrium(self, state, candidate, result):
        self.assertEqual(result.status, "STABLE")
        forces = result.diagnostics["reactions"]
        for obj in (*state.placed, candidate):
            outgoing = [row for row in forces if row["upper"] == obj.item_id]
            incoming = [row for row in forces if row["lower"] == obj.item_id]
            self.assertTrue(all(math.isfinite(row["mass_kg"]) and row["mass_kg"] >= 0 for row in outgoing))
            self.assertAlmostEqual(math.fsum(row["mass_kg"] for row in outgoing),
                                   obj.mass_kg + math.fsum(row["mass_kg"] for row in incoming), places=8)
            for dimension in (0, 1):
                center = obj.bottom_center_mm[dimension] + C[dimension] / 2
                top = math.fsum(row["mass_kg"] * row["point_mm"][dimension] for row in outgoing)
                bottom = math.fsum(row["mass_kg"] * row["point_mm"][dimension] for row in incoming)
                self.assertAlmostEqual(top, bottom + obj.mass_kg * center, delta=1e-6)

    def test_multisupport_equilibrium_and_contact_boundary(self):
        for name, points, target, expected in (
            ("three", ((-100, -80), (100, -80), (0, 100)), box("bridge", (260, 240, 100), 3, (0, 0, 100)), "STABLE"),
            ("asymmetric", ((-120, -60), (100, -60), (0, 100)), box("bridge", (300, 260, 100), 7, (10, 10, 100)), "STABLE"),
            ("six", ((-120, -60), (0, -60), (120, -60), (-120, 60), (0, 60), (120, 60)),
             box("bridge", (340, 260, 100), 11, (10, 5, 100)), "STABLE"),
            ("retained-edge", ((-100, 0), (0, 0), (100, 0)), box("bridge", (300, 80, 100), 3, (0, 18, 100)), "UNASSESSABLE"),
        ):
            with self.subTest(name=name), pool1_isolation_guard(allow_raw=False):
                state = stability.PlacedState(C, pillars(points))
                result = balance_adapter.assess_candidate(state, target)
                self.assertEqual(result.status, expected)
                if expected == "STABLE":
                    self.assert_equilibrium(state, target, result)

    def test_monitored_checkpoint_is_persisted_before_original_commit(self):
        task = fixture_task(item("a"))
        saved, calls = [], []
        commit = execution.commit_physical

        def checked(*args, **kwargs):
            checkpoint = saved[-1]
            self.assertEqual(checkpoint["phase"], "MONITORED")
            self.assertEqual(checkpoint["pending_event"]["monitor"]["status"], "STABLE")
            calls.append(args[0]["placed_count"])
            return commit(*args, **kwargs)

        with pool1_isolation_guard(allow_raw=False), patch.object(execution, "commit_physical", checked):
            episode.run_episode(task, LocalBaselineSelector("local_first"), configuration(task, digest("fixture")),
                                job_id="P", method="jev_no_memory", on_checkpoint=saved.append)
        self.assertEqual(calls, [0])

    def test_interrupted_real_ancestor_rejection_restores_without_new_assessment(self):
        task = fixture_task(item("base", (140, 200, 100), capacity=200), item("shelf", (200, 200, 100), capacity=200),
                            item("top", (60, 100, 100), mass=100), item("later"))
        saved = []

        def cut(name, checkpoint):
            if name == "after_monitored_checkpoint" and checkpoint["pending_event"]["monitor"]["status"] == "UNSTABLE":
                saved.append(checkpoint)
                raise Interrupted()

        with pool1_isolation_guard(allow_raw=False), patch.object(CandidateProvider, "build", replace_with_constructed_ancestor_action):
            config = configuration(task, digest("fixture"))
            args = (task, LocalBaselineSelector("local_first"), config)
            fixed = {"job_id": "P", "method": "jev_no_memory"}
            with self.assertRaises(Interrupted):
                episode.run_episode(*args, **fixed, hook=cut)
            with patch.object(balance_adapter, "assess_candidate", side_effect=AssertionError("reassessed saved stop")):
                run = episode.run_episode(*args, **fixed, resume=saved[0])
        self.assertEqual(run["checkpoint"]["reason"], "PREDICTED_STATIC_INSTABILITY")
        self.assertEqual(run["final_state"]["placed_count"], 2)
        self.assertIsNone(run["events"][-1]["action"])
        self.assertEqual(run["events"][-1]["before"], run["events"][-1]["after"])

    def test_development_unassessable_stop_preserves_action_and_buffer(self):
        repo = Path(__file__).resolve().parents[3]
        with TemporaryDirectory() as scratch, pool1_isolation_guard(allow_raw=True):
            manifest, entry, allowed = dry_order(repo, "00100555")
            task = materialize(repo, entry, allowed, formal=False)
            config = configuration(task, digest(manifest))
            checkpoints = []
            run = episode.run_episode(task, LocalBaselineSelector("local_first"), config,
                                      job_id=task["task_id"], method="jev_no_memory", on_checkpoint=checkpoints.append)
        terminal = run["events"][-1]
        self.assertEqual(run["checkpoint"]["reason"], "STABILITY_UNASSESSABLE")
        self.assertEqual(terminal["monitor"]["status"], "UNASSESSABLE")
        self.assertEqual(terminal["before"], terminal["after"])
        self.assertIsNone(terminal["action"])

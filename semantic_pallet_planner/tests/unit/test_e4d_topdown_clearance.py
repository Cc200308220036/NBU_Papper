"""Top-down geometry, public ranking and isolated monitor checks for E4d."""
from copy import deepcopy
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from semantic_pallet_planner.tests.unit.test_e4b_decoupled_critic import PublicOnly, projection_inputs
from semantic_pallet_planner.jev_select import episode
from semantic_pallet_planner.jev_select.config import generator_config_for

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts" / "tier_e"
sys.path.insert(0, str(SCRIPTS))
try:
    import e4b_data
    import e4b_run
    import e4d_policy
    from e4d_policy import ONE, TWO, Policy, TOL, obstructs, probe_box
finally:
    sys.path.pop(0)


def fixture_criterion(x=0, z=0):
    return {
        "pick_object": "A",
        "pose": {"x_mm": x, "y_mm": 0, "z_base_mm": z, "yaw_deg": 0},
        "oriented_size_mm": [10, 10, 10],
        "load_changes": [],
        "features": {"support_ratio": 1.0, "com_margin_mm": 5.0},
    }


class E4DChecks(unittest.TestCase):
    def test_overhead_area_and_height_tolerances(self):
        root = (0, 50, 0, 50, 10, 60)
        self.assertTrue(obstructs(root, (0, 50, 0, 50, 90, 120)))
        self.assertFalse(obstructs(root, (0, 50, 0, 50, 0, 10)))
        self.assertFalse(obstructs(root, (50, 100, 0, 50, 90, 120)))
        self.assertFalse(obstructs(root, (0, 50, 0, 50, 0, 10 + TOL / 2)))
        self.assertFalse(obstructs(root, (50 - TOL / 1000, 100, 0, 50, 90, 120)))
        self.assertTrue(obstructs(root, (49.99, 100, 0, 50, 90, 120)))

    def test_both_arms_prioritize_clear_over_arbitrary_score_and_preserve_pool(self):
        placed = (0, 10, -5, 5, 80, 90)
        rows = {"C02": fixture_criterion(x=30), "C01": fixture_criterion(x=5)}
        weights = {"C01": 1000.0, "C02": -1000.0}
        original = deepcopy(rows)
        critic = SimpleNamespace(space=SimpleNamespace(boxes=(placed,)),
                                 value=lambda c: weights["C01" if c["pose"]["x_mm"] == 5 else "C02"])
        for arm in (ONE, TWO):
            with self.subTest(arm=arm), patch.object(e4d_policy, "SupportCritic", return_value=critic), \
                    patch.object(e4d_policy, "root_case", return_value={"container": {}}), \
                    patch.object(e4d_policy, "shadow_case", return_value={}), \
                    patch.object(e4d_policy, "evaluate_root", side_effect=lambda state, shadow, root, score, earlier, config: (score, {})):
                policy = Policy(arm, {})
                self.assertEqual(policy.choose({}, rows), "C02")
                self.assertEqual(policy.audit["root_pool"], 2)
                self.assertEqual(policy.audit["occluded_roots"], 1)
                self.assertFalse(policy.audit["selected_occluded"])
                self.assertEqual(rows, original)
                self.assertEqual(list(rows), ["C02", "C01"])
                self.assertEqual(policy.choose({}, {"C01": rows["C01"]}), "C01")
                self.assertTrue(policy.audit["selected_occluded"])

    def test_shadow_probes_only_credit_clear_successors(self):
        c1 = fixture_criterion(x=5)
        c2 = fixture_criterion(x=30)
        space = SimpleNamespace(boxes=((0, 10, -5, 5, 80, 90),))
        obj = {"item_id": "A", "dimensions_mm": {"length": 10, "width": 10, "height": 10}}
        with patch.object(e4d_policy, "internal_item", return_value=obj), \
                patch.object(e4d_policy, "proposals", return_value=[(), ()]), \
                patch.object(e4d_policy, "evaluate_pose", side_effect=[({"visible": c1}, None), ({"visible": c2}, None)]), \
                patch.object(e4d_policy, "check_candidate", return_value=[]) as check:
            kept, attempts, occluded = probe_box({}, [], space, obj, (), {})
        self.assertEqual((attempts, occluded), (2, 1))
        self.assertEqual(kept, [{"visible": c2}])
        check.assert_called_once_with({}, {}, c2)

    def test_policy_import_and_execution_are_stability_free(self):
        code = """
import sys
from importlib.abc import MetaPathFinder
class Deny(MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if ".stability" in fullname or fullname.endswith(".e2.candidates"):
            raise AssertionError(fullname)
sys.meta_path.insert(0, Deny())
from e4d_policy import Policy,TWO
from semantic_pallet_planner.jev_select.config import generator_config
obj = {"object_id":"A","dimensions_mm":{"length":100,"width":100,"height":100},
       "mass_kg":10,"max_top_load_kg":50,"stackable":True}
state = {"placed_objects":[],"available_objects":[obj,obj | {"object_id":"B"}],
         "container":{"length_mm":500,"width_mm":400,"max_height_mm":400,"max_payload_kg":1000}}
rows = {"C01":{"pick_object":"A","pose":{"x_mm":0,"y_mm":0,"z_base_mm":0,"yaw_deg":0},
               "oriented_size_mm":[100,100,100],"load_changes":[],"features":{"support_ratio":1,"com_margin_mm":50}}}
policy = Policy(TWO, generator_config())
assert policy.choose(state, rows) == "C01"
assert policy.audit["probes"]["C01"]["feasible_by_box"]["B"] > 0
assert not any(".stability" in key for key in sys.modules)
"""
        result = subprocess.run([sys.executable, "-c", code], cwd=SCRIPTS,
                                env={"PATH": "/usr/bin:/bin", "PYTHONDONTWRITEBYTECODE": "1",
                                     "PYTHONPATH": str(SCRIPTS.parents[1] / "src")},
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_future_isolation_and_determinism(self):
        task, config, state = projection_inputs()
        changed = deepcopy(task)
        changed["items"][-1]["mass_kg"] = 51
        changed["items"][-1]["dimensions_mm"]["height"] = 393
        contexts = [episode.decision_inputs(state, t, config, "E4D", "E4D_D0000")[3] for t in (task, changed)]
        self.assertEqual(contexts[0].data["model_state"], contexts[1].data["model_state"])
        self.assertEqual(contexts[0].data["criteria"], contexts[1].data["criteria"])
        for arm in (ONE, TWO):
            with self.subTest(arm=arm), patch.object(e4b_run.selector, "result", side_effect=lambda ctx, **kw: kw["label"]):
                policy = Policy(arm, generator_config_for(config))
                wrapped = e4b_run.PublicSelector(policy)
                labels = [wrapped.select(SimpleNamespace(data=PublicOnly(ctx.data)), decision_id=f"D{i}")
                          for i, ctx in enumerate(contexts)]
                self.assertEqual(*labels)
                data = contexts[0].data
                criteria = dict(reversed(list(data["criteria"].items())))
                self.assertEqual(policy.choose(data["model_state"], criteria), labels[0])
                if arm == TWO:
                    self.assertEqual(len(policy.audit["strata"]), 3)
                    self.assertTrue(all(n <= 2 for n in policy.audit["strata"].values()))
                    self.assertTrue(all(p["attempts"] <= 36 for p in policy.audit["probes"].values()))

    def test_single_independent_monitor_call_on_final_selection(self):
        from semantic_pallet_planner.jev_select.stability import balance_adapter, monitor

        task, config, _ = projection_inputs()
        choice = e4b_run.PublicSelector(Policy(TWO, generator_config_for(config)))
        with patch.object(balance_adapter, "assess_candidate", wraps=balance_adapter.assess_candidate) as assessed, \
                patch.object(monitor, "monitor_selected_action", wraps=monitor.monitor_selected_action) as checked:
            run = episode.run_episode(task, choice, config, job_id="E4D", method=config["selector"])
        selected = [event for event in run["events"] if event.get("selection")]
        self.assertGreater(len(choice.choices), 0)
        self.assertEqual(len(selected), assessed.call_count)
        self.assertEqual(len(selected), checked.call_count)
        for call in checked.call_args_list:
            _, candidate, event, _ = call.args
            self.assertEqual(candidate["candidate_id"], event["selection"]["selected_candidate_id"])

    def test_formal_paths_and_unlisted_key_are_blocked_before_read(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            with e4b_data.PoolBoundary(root).protect() as guard, \
                    patch.object(e4b_data, "decode_authorized_bedbpp_order") as decode:
                with self.assertRaisesRegex(PermissionError, "holdout"):
                    (root / "tier_p_12_manifest.json").open()
                with self.assertRaisesRegex(PermissionError, "holdout"):
                    list((root / "SYNTHETIC_P1_HOLDOUT").iterdir())
                with self.assertRaisesRegex(PermissionError, "authorized"):
                    guard.raw.open()
                with self.assertRaisesRegex(RuntimeError, "outside sealed"):
                    guard.decode("synthetic_other", {"allowed": {"representative_raw_key": "allowed"}})
                decode.assert_not_called()
            self.assertEqual(guard.blocked, 3)
            self.assertEqual(guard.opens, 0)
            self.assertFalse(guard.decoded)


if __name__ == "__main__":
    unittest.main()

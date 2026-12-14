"""Public-score direction, archived wire audit and isolation regression checks."""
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
from semantic_pallet_planner.jev_select.contracts import digest
from semantic_pallet_planner.jev_select.stability.monitor import load_monitor_config
from semantic_pallet_planner.jev_select.tier_e import (
    POOL2_MANIFEST_REL, build_bedbpp_packaging_task, load_pool_manifest, pool1_isolation_guard, read_git_head,
)

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts" / "tier_e"
sys.path.insert(0, str(SCRIPTS))
try:
    import e4b_data
    import e4b_run
    from e4c_audit import SIZE_STOP, audit_targets, byte_audit, replay_target
    from e4c_policy import ONE, TWO, Policy, support_value
finally:
    # The two-step scorer and audit modules are already loaded.
    sys.path.pop(0)


def criterion(ratio, margin, z=90):
    return {
        "oriented_size_mm": [100, 200, 90], "features": {"support_ratio": ratio, "com_margin_mm": margin},
        "pose": {"z_base_mm": z},
    }


class E4CChecks(unittest.TestCase):
    def test_monotone_public_support_and_floor_reference(self):
        edge = support_value(criterion(0.72, 1))
        self.assertLess(edge, 0)
        self.assertGreater(support_value(criterion(0.96, 1)), edge)
        self.assertGreater(support_value(criterion(0.72, 15)), edge)
        self.assertGreater(support_value(criterion(0.96, 15)), 0)
        self.assertEqual(support_value(criterion(1, 50, z=0)), 0)

    def test_projection_unaffected_by_future_and_ordered_deterministically(self):
        task, config, state = projection_inputs()
        changed = deepcopy(task)
        changed["items"][-1]["mass_kg"] = 55
        changed["items"][-1]["dimensions_mm"]["height"] = 333
        contexts = [episode.decision_inputs(state, t, config, "E4C", "E4C_D0000")[3] for t in (task, changed)]
        self.assertEqual(contexts[0].data["model_state"], contexts[1].data["model_state"])
        self.assertEqual(contexts[0].data["criteria"], contexts[1].data["criteria"])
        for arm in (ONE, TWO):
            with self.subTest(arm=arm), patch.object(e4b_run.selector, "result", side_effect=lambda ctx, **kw: kw["label"]):
                policy = Policy(arm, generator_config_for(config))
                wrapped = e4b_run.PublicSelector(policy)
                choices = [wrapped.select(SimpleNamespace(data=PublicOnly(ctx.data)), decision_id=f"D{i}")
                           for i, ctx in enumerate(contexts)]
                self.assertEqual(*choices)
                data = contexts[0].data
                actual = policy.choose(data["model_state"], dict(reversed(list(data["criteria"].items()))))
                self.assertEqual(actual, choices[0])
                if arm == TWO:
                    self.assertEqual(len(policy.audit["strata"]), 3)
                    self.assertTrue(all(n <= 2 for n in policy.audit["strata"].values()))
                    self.assertTrue(all(p["attempts"] <= 36 for p in policy.audit["probes"].values()))

    def test_policy_import_and_probes_are_pct_free(self):
        script = """
import sys
from importlib.abc import MetaPathFinder
class Deny(MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if ".stability" in fullname or fullname.endswith(".e2.candidates"):
            raise AssertionError(fullname)
sys.meta_path.insert(0, Deny())
from e4c_policy import Policy,TWO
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
        result = subprocess.run([sys.executable, "-c", script], cwd=SCRIPTS,
                                env={"PATH": "/usr/bin:/bin", "PYTHONDONTWRITEBYTECODE": "1",
                                     "PYTHONPATH": str(SCRIPTS.parents[1] / "src")},
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_monitor_once_per_final_selection(self):
        from semantic_pallet_planner.jev_select.stability import balance_adapter, monitor

        task, config, _ = projection_inputs()
        choice = e4b_run.PublicSelector(Policy(TWO, generator_config_for(config)))
        with patch.object(balance_adapter, "assess_candidate", wraps=balance_adapter.assess_candidate) as assessed, \
                patch.object(monitor, "monitor_selected_action", wraps=monitor.monitor_selected_action) as selected_monitor:
            run = episode.run_episode(task, choice, config, job_id="E4C", method=config["selector"])
        selected = [e for e in run["events"] if e.get("selection")]
        self.assertGreater(len(choice.choices), 0)
        self.assertEqual(len(selected), assessed.call_count)
        self.assertEqual(len(selected), selected_monitor.call_count)
        for call in selected_monitor.call_args_list:
            _, candidate, event, _ = call.args
            self.assertEqual(candidate["candidate_id"], event["selection"]["selected_candidate_id"])

    def test_formal_inputs_are_blocked_before_open(self):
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

    def test_00103924_step_17_raw_and_compact_bytes(self):
        repo = SCRIPTS.parents[2]
        cid = "00103924"
        with e4b_data.PoolBoundary(repo).protect() as boundary, pool1_isolation_guard() as guard:
            _, frozen = e4b_data.baseline_archive(repo, read_git_head(repo))
            saved = next(r for r in audit_targets(repo, frozen) if r["stop"] == SIZE_STOP)
            manifest, entries = load_pool_manifest(repo, POOL2_MANIFEST_REL, expected_sha256=e4b_data.POOL_SHA)
            task = build_bedbpp_packaging_task(repo, entries[cid], boundary.decode(cid, entries))
            task_sha = digest(task)
            self.assertEqual(task_sha, frozen["task_digests"][cid])
            config = load_monitor_config(data_identity=digest(manifest), task_digest=task_sha, enabled=True)
            terminal = replay_target(task, config, saved)
            audit = byte_audit(saved, terminal, task, config)
            self.assertEqual(config["max_request_bytes"], 96_000)
            self.assertEqual(audit["step"], 17)
            self.assertEqual((audit["raw_bytes"], audit["load_changes_bytes"], audit["compact_bytes"]),
                             (105_217, 72_993, 49_572))
            self.assertGreater(audit["raw_bytes"], 96_000)
            self.assertLess(audit["compact_bytes"], 96_000)
            self.assertAlmostEqual(audit["load_changes_fraction"],
                                   audit["load_changes_bytes"] / audit["raw_bytes"])
            self.assertEqual(audit, byte_audit(saved, terminal, task, config))
            self.assertNotEqual(audit["raw_digest"], audit["compact_digest"])
            self.assertEqual(boundary.opens, 1)
            self.assertEqual(boundary.decoded, [cid])
            self.assertFalse(any(guard.values()))
            self.assertEqual(boundary.blocked, 0)
            print(f"00103924 raw={audit['raw_bytes']} load_changes={audit['load_changes_bytes']} compact={audit['compact_bytes']}")


if __name__ == "__main__":
    unittest.main()

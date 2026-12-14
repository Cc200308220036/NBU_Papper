"""Exercise the production selector and the E4e offline audit contract."""
from collections.abc import Mapping
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import ast
import subprocess
import sys
import unittest

from semantic_pallet_planner.jev_select import episode
from semantic_pallet_planner.jev_select.config import generator_config_for
from semantic_pallet_planner.jev_select.tier_e import M5Policy, pool1_isolation_guard
from semantic_pallet_planner.jev_select.tier_e.m5_policy import ONE, TWO
from semantic_pallet_planner.o4.buffer.buffer_state import initial, receive

PLANNER = Path(__file__).resolve().parents[2]
SCRIPTS = PLANNER / "scripts" / "tier_e"
sys.path.insert(0, str(SCRIPTS))
try:
    from e4e_branch import PriorPolicy
    from e4e_data import PoolBoundary, inputs, reference
    from e4e_replay import measure_body, policy_adapter
    from e4e_run import replay_order
finally:
    sys.path.pop(0)


class PublicOnly(Mapping):
    def __init__(self, data):
        self.data = {key: data[key] for key in ("model_state", "criteria")}

    def __getitem__(self, key):
        if key not in self.data:
            raise AssertionError(f"Nonpublic selector input: {key}")
        return self.data[key]

    def __iter__(self):
        raise AssertionError("Selector enumerated the context envelope")

    def __len__(self):
        raise AssertionError("Selector inspected the context envelope")


class FrozenM5Checks(unittest.TestCase):
    def test_pool2_all_24_trajectories_match_e4d_archive(self):
        repo = PLANNER.parent
        seen = set()
        with PoolBoundary(repo).protect() as boundary, pool1_isolation_guard() as guard:
            frozen, archive = reference(repo)
            for cid, task, config in inputs(repo, boundary, frozen):
                with self.subTest(cid=cid):
                    rows, _ = replay_order(cid, task, config, archive, measure=False)
                    self.assertEqual({row["arm"] for row in rows if row["archive_equal"]}, {ONE, TWO})
                    seen.add(cid)
                if len(boundary.decoded) == 1:
                    self.assert_future_invariance(task, config)
            self.assertEqual(seen, set(frozen["task_digests"]))
            self.assertEqual(boundary.opens, 12)
            self.assertEqual(boundary.blocked, 0)
            self.assertFalse(any(guard.values()))

    def assert_future_invariance(self, task, config):
        state = initial(task["container"], task["buffer_capacity"])
        for item in task["items"][:task["buffer_capacity"]]:
            state = receive(state, item, task["attributes"][item["item_id"]])
        changed = deepcopy(task)
        changed["items"][-1]["mass_kg"] *= 4
        changed["items"][-1]["dimensions_mm"]["height"] += 93
        contexts = [episode.decision_inputs(state, candidate, config, "E4E", "E4E_D0000")[3]
                    for candidate in (task, changed)]
        first, second = [PublicOnly(context.data) for context in contexts]
        self.assertEqual(first.data, second.data)
        for arm in (ONE, TWO):
            policy = M5Policy(arm, generator_config_for(config))
            choose = policy_adapter(policy).choose
            label, audit = choose(SimpleNamespace(data=first), "D0")
            self.assertEqual(choose(SimpleNamespace(data=second), "D0"), (label, audit))
            if arm == TWO:
                self.assertTrue(all(n <= 2 for n in audit["strata"].values()))
                self.assertTrue(all(probe["attempts"] <= 36 for probe in audit["probes"].values()))

    def test_policy_import_and_selection_do_not_load_stability(self):
        code = """
import sys
from importlib.abc import MetaPathFinder

class DenyMonitor(MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if ".stability" in fullname:
            raise AssertionError(fullname)

sys.meta_path.insert(0, DenyMonitor())
from semantic_pallet_planner.jev_select.config import generator_config
from semantic_pallet_planner.jev_select.tier_e.m5_policy import M5Policy, TWO
box = {"object_id": "A", "dimensions_mm": {"length": 100, "width": 100, "height": 100},
       "mass_kg": 10, "max_top_load_kg": 50, "stackable": True}
state = {"placed_objects": [], "available_objects": [box, box | {"object_id": "B"}],
         "container": {"length_mm": 500, "width_mm": 400, "max_height_mm": 400, "max_payload_kg": 1000}}
criteria = {"C01": {"pick_object": "A", "pose": {"x_mm": 0, "y_mm": 0, "z_base_mm": 0, "yaw_deg": 0},
                   "oriented_size_mm": [100, 100, 100], "load_changes": [],
                   "features": {"support_ratio": 1, "com_margin_mm": 50}}}
policy = M5Policy(TWO, generator_config())
assert policy.choose(state, criteria) == "C01"
assert policy.audit["probes"]["C01"]["feasible_by_box"]["B"] > 0
assert not any(".stability" in name for name in sys.modules)
"""
        check = subprocess.run([sys.executable, "-c", code], cwd=PLANNER,
                               env={"PATH": "/usr/bin:/bin", "PYTHONDONTWRITEBYTECODE": "1",
                                    "PYTHONPATH": str(PLANNER / "src")}, capture_output=True, text=True)
        self.assertEqual(check.returncode, 0, check.stderr)

    def test_prior_top_two_missing_fallback_and_clearance_fallback(self):
        labels = ["C03", "C01", "C02", "C04", "C05", "C06"]
        criteria = {label: {"pick_object": "A" if i <= 2 else "B"} for i, label in enumerate(labels)}
        prior = PriorPolicy({}, {"C01": 0.2, "C02": 0.2, "C03": 0.1, "C05": 0.4, "C06": 0.1})
        occluded = dict.fromkeys(labels, False)
        self.assertEqual(prior.root_groups(labels, criteria, occluded), {"A": ["C01", "C02"], "B": ["C04", "C05"]})
        self.assertEqual(prior.fallbacks, {"B": "MISSING_PRIOR"})
        occluded.update(C01=True, C02=True)
        self.assertEqual(prior.root_groups(labels, criteria, occluded)["A"], ["C03", "C01"])
        self.assertEqual(prior.fallbacks["A"], "PRESERVE_CLEAR_ROOT")

    def test_guard_rejects_synthetic_formal_paths_and_unauthorized_raw(self):
        with TemporaryDirectory() as directory, PoolBoundary(Path(directory)).protect() as boundary:
            with self.assertRaisesRegex(PermissionError, "holdout"):
                (Path(directory) / "tier_p_12_manifest_synthetic.json").read_text()
            with self.assertRaisesRegex(PermissionError, "authorized"):
                boundary.raw.open()
            with self.assertRaisesRegex(RuntimeError, "Unexpected Pool-2 key"):
                boundary.decode("unlisted", {})
            self.assertEqual(boundary.blocked, 2)
            self.assertEqual(boundary.opens, 0)

    def test_empty_wire_body_is_unmeasured(self):
        self.assertEqual(measure_body(None), {"raw_bytes": None, "compact_bytes": None, "joint_estimate": None})

    def test_new_sources_respect_size_and_import_boundaries(self):
        production = PLANNER / "src/semantic_pallet_planner/jev_select/tier_e"
        for path in (*production.glob("m5_*.py"), *SCRIPTS.glob("e4e_*.py"), Path(__file__)):
            with self.subTest(path=path.name):
                source = path.read_text(encoding="utf-8")
                self.assertLessEqual(len(source.splitlines()), 400)
                for node in ast.walk(ast.parse(source)):
                    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        self.assertLessEqual(node.end_lineno - node.lineno + 1, 80, node.name)
                    if isinstance(node, (ast.Import, ast.ImportFrom)):
                        module = ast.unparse(node)
                        self.assertNotRegex(module, r"\be(?:3[a-z]?|4[a-d])_\w+")
                        if path.parent == production:
                            self.assertNotIn("stability", module)
                            self.assertNotIn("unittest.mock", module)

"""Directional, bounded-search and experiment isolation checks for E4b."""
from collections.abc import Mapping
from copy import deepcopy
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts" / "tier_e"
sys.path.insert(0, str(SCRIPTS))
try:
    import e4b_data
    import e4b_run
    from e4b_lookahead import POSES_PER_BOX, VALID_PER_BOX
    from e4b_policy import Critic, LOAD, LOOK, SPACE, Policy, stratified_roots
    from e4b_report import paired_p
    from e4b_space import Space, area, maximal_empty
finally:
    sys.path.pop(0)

from semantic_pallet_planner.jev_select import episode
from semantic_pallet_planner.jev_select.config import generator_config_for
from semantic_pallet_planner.jev_select.contracts import digest
from semantic_pallet_planner.jev_select.packaging_runtime import DATA_VERSION, INSTRUCTION
from semantic_pallet_planner.jev_select.stability.monitor import load_monitor_config
from semantic_pallet_planner.o4.buffer.buffer_state import initial, receive


def fixture():
    items = [
        {"item_id": name, "mass_kg": mass,
         "dimensions_mm": {"length": 100, "width": 100, "height": 100},
         "stackable": stackable, "top_load_limit_kg_synthetic": capacity,
         "fragile": False, "weight_class": "medium", "product_category": "general"}
        for name, mass, stackable, capacity in (
            ("a", 10, True, 45), ("b", 9, True, 5), ("c", 11, False, 45), ("future", 15, True, 45)
        )
    ]
    attributes = {
        obj["item_id"]: {"object_id": obj["item_id"], "physical_top_load_limit_kg": obj["top_load_limit_kg_synthetic"],
                         "cargo_category": "general", "packaging": {"reinforced": False},
                         "labels": {"no_top_load": not obj["stackable"], "max_top_load_kg": obj["top_load_limit_kg_synthetic"]}}
        for obj in items
    }
    return {
        "version": DATA_VERSION, "task_id": "E4B_CONSTRUCTED", "mode": "controlled_packaging",
        "layer": "CONSTRUCTED_MECHANISM", "feasibility_status": "UNKNOWN",
        "regions": [], "reference_policy": {"version": DATA_VERSION, "rules": []},
        "instruction_text": INSTRUCTION,
        "container": {"container_id": "fixture", "coordinate_frame": "container_bottom_center",
                      "length_mm": 500, "width_mm": 400, "max_height_mm": 400, "max_payload_kg": 1000},
        "items": items, "attributes": attributes,
    }


def runtime(task):
    return load_monitor_config(data_identity=digest("E4B_CONSTRUCTED"),
                               task_digest=digest(task), enabled=True)


def projection_inputs():
    task = fixture()
    cfg = runtime(task)
    state = initial(task["container"], 3)
    for obj in task["items"][:3]:
        state = receive(state, obj, task["attributes"][obj["item_id"]])
    return task, cfg, state


def public_box(key, capacity, stackable=True):
    return {"object_id": key, "mass_kg": 10, "stackable": stackable, "max_top_load_kg": capacity,
            "dimensions_mm": {"length": 100, "width": 100, "height": 100}}


def criterion(key, z, *, x=0, y=0, changes=()):
    return {"pick_object": key, "pose": {"x_mm": x, "y_mm": y, "z_base_mm": z, "yaw_deg": 0},
            "oriented_size_mm": [100, 100, 100], "load_changes": list(changes),
            "features": {"geometry_score": 0.5}}


class PublicOnly(Mapping):
    def __init__(self, data):
        self.public = {key: data[key] for key in ("criteria", "model_state")}

    def __getitem__(self, key):
        if key not in self.public:
            raise AssertionError(f"Read outside public policy fields: {key}")
        return self.public[key]

    def __iter__(self):
        raise AssertionError("Enumerated the private context envelope")

    def __len__(self):
        raise AssertionError("Inspected the private context envelope")


class E4BChecks(unittest.TestCase):
    def test_load_direction_and_capacity_pressure(self):
        state = {"available_objects": [public_box("A", 50), public_box("B", 3),
                                       public_box("C", 50, False)]}
        normal = {"max_top_load_kg": 50, "before_top_load_kg": 4, "increment_top_load_kg": 9,
                  "remaining_top_load_kg": 37}
        pressured = normal | {"before_top_load_kg": 40, "remaining_top_load_kg": 1}
        rows = {"A": criterion("A", 0), "B": criterion("B", 0), "C": criterion("C", 0),
                "top": criterion("B", 100, changes=[normal]),
                "high": criterion("B", 100, changes=[pressured])}
        critic = Critic(state, rows, use_space=False)
        self.assertEqual(critic.load_value(rows["top"]), 0)
        self.assertLess(critic.load_value(rows["high"]), 0)
        for label in ("B", "C"):
            self.assertLess(critic.load_value(rows[label]), 0)
        isolated = Critic(state, {"B": rows["B"]}, use_space=False)
        self.assertLess(critic.load_value(rows["B"]), isolated.load_value(rows["B"]))

    def test_maximum_empty_rectangle_and_wall_placement(self):
        self.assertEqual(max(map(area, maximal_empty((0, 10, 0, 10), [(4, 6, 0, 10)]))), 40)
        container = {"length_mm": 500, "width_mm": 400, "max_height_mm": 400}
        space = Space(container, [])
        edge = (-250, -150, -200, -100, 0, 100)
        center = (-50, 50, -50, 50, 0, 100)
        self.assertGreater(space.retained(edge)[0], space.retained(center)[0])
        self.assertGreater(space.contacts(edge)[0], space.contacts(center)[0])

    def test_stratified_roots_include_every_eligible_box(self):
        criteria = {f"{box}{i}": criterion(box, 0, x=i) for box in "ABC" for i in range(16)}
        scores = {name: 100 if name.startswith("A") else 0 for name in criteria}
        groups = stratified_roots(criteria, scores)
        self.assertEqual(set(groups), set("ABC"))
        self.assertEqual([len(labels) for labels in groups.values()], [2, 2, 2])

    def test_no_future_leakage_and_bounded_determinism(self):
        task, cfg, state = projection_inputs()
        altered = deepcopy(task)
        altered["items"][-1]["mass_kg"] = 345
        altered["items"][-1]["dimensions_mm"]["height"] = 390
        contexts = [episode.decision_inputs(state, work, cfg, "E4B", "E4B_D0000")[3]
                    for work in (task, altered)]
        self.assertEqual(contexts[0].data["model_state"], contexts[1].data["model_state"])
        self.assertEqual(contexts[0].data["criteria"], contexts[1].data["criteria"])
        for arm in (LOAD, SPACE, LOOK):
            with self.subTest(arm=arm), patch.object(e4b_run.selector, "result", side_effect=lambda ctx, **kw: kw["label"]):
                policy = Policy(arm, generator_config_for(cfg))
                wrapped = e4b_run.PublicSelector(policy)
                labels = [wrapped.select(SimpleNamespace(data=PublicOnly(ctx.data)), decision_id=f"D{i}")
                          for i, ctx in enumerate(contexts)]
                self.assertEqual(*labels)
                data = contexts[0].data
                self.assertEqual(labels[0], policy.choose(data["model_state"], dict(reversed(list(data["criteria"].items())))))
                if arm == LOOK:
                    self.assertEqual(len(policy.audit["strata"]), 3)
                    for info in policy.audit["probes"].values():
                        self.assertLessEqual(info["attempts"], 2 * POSES_PER_BOX)
                        self.assertTrue(all(1 <= count <= VALID_PER_BOX for count in info["feasible_by_box"].values()))

    def test_policy_import_and_evaluation_are_pct_free(self):
        code = """
from importlib.abc import MetaPathFinder
import sys
class Deny(MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if ".stability" in fullname or fullname.endswith(".e2.candidates"):
            raise AssertionError(fullname)
sys.meta_path.insert(0, Deny())
from e4b_policy import Policy, LOOK
from semantic_pallet_planner.jev_select.config import generator_config
box = {"object_id": "A", "dimensions_mm": {"length": 100, "width": 100, "height": 100},
       "mass_kg": 10, "max_top_load_kg": 50, "stackable": True}
state = {"placed_objects": [], "available_objects": [box, box | {"object_id": "B"}],
         "container": {"length_mm": 500, "width_mm": 400, "max_height_mm": 400, "max_payload_kg": 1000}}
criteria = {"C01": {"pick_object": "A", "pose": {"x_mm": 0, "y_mm": 0, "z_base_mm": 0, "yaw_deg": 0},
                   "oriented_size_mm": [100, 100, 100], "load_changes": []}}
policy = Policy(LOOK, generator_config())
assert policy.choose(state, criteria) == "C01"
assert policy.audit["probes"]["C01"]["feasible_by_box"]["B"] > 0
assert not any(".stability" in key for key in sys.modules)
"""
        result = subprocess.run([sys.executable, "-c", code], cwd=SCRIPTS,
                                env={"PATH": "/usr/bin:/bin", "PYTHONDONTWRITEBYTECODE": "1",
                                     "PYTHONPATH": str(SCRIPTS.parents[1] / "src")},
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_monitor_checks_only_final_selection_once(self):
        from semantic_pallet_planner.jev_select.stability import balance_adapter, monitor
        task, cfg, _ = projection_inputs()
        choice = e4b_run.PublicSelector(Policy(LOOK, generator_config_for(cfg)))
        with patch.object(balance_adapter, "assess_candidate", wraps=balance_adapter.assess_candidate) as assess, \
                patch.object(monitor, "monitor_selected_action", wraps=monitor.monitor_selected_action) as monitor_real:
            run = episode.run_episode(task, choice, cfg, job_id="E4B", method=cfg["selector"])
        selected = [event for event in run["events"] if event.get("selection")]
        self.assertGreater(len(choice.choices), 0)
        self.assertEqual(len(selected), assess.call_count)
        self.assertEqual(len(selected), monitor_real.call_count)
        for call in monitor_real.call_args_list:
            _, candidate, event, _ = call.args
            self.assertEqual(candidate["candidate_id"], event["selection"]["selected_candidate_id"])

    def test_holdout_and_unlisted_record_blocked_before_decode(self):
        with TemporaryDirectory() as temporary:
            repo = Path(temporary)
            with e4b_data.PoolBoundary(repo).protect() as guard, \
                    patch.object(e4b_data, "decode_authorized_bedbpp_order") as decode:
                with self.assertRaisesRegex(PermissionError, "holdout"):
                    (repo / "tier_p_12_manifest.json").open()
                with self.assertRaisesRegex(PermissionError, "holdout"):
                    list((repo / "SYNTHETIC_P1_HOLDOUT").iterdir())
                with self.assertRaisesRegex(PermissionError, "authorized"):
                    guard.raw.open()
                with self.assertRaisesRegex(RuntimeError, "outside sealed"):
                    guard.decode("synthetic_formal", {"allowed": {"representative_raw_key": "allowed"}})
                decode.assert_not_called()
            self.assertEqual(guard.blocked, 3)
            self.assertEqual(guard.opens, 0)
            self.assertEqual(guard.decoded, [])

    def test_paired_sign_flip_exact_small_cases(self):
        self.assertEqual(paired_p([0, 0]), 1.0)
        self.assertEqual(paired_p([1, 2, 0]), 0.25)
        self.assertEqual(paired_p([2, -2]), 0.75)


if __name__ == "__main__":
    unittest.main()

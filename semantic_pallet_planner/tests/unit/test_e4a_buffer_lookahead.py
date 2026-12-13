"""Zero-call regression checks for the E4a experiment."""
from collections.abc import Mapping
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts" / "tier_e"
sys.path.insert(0, str(SCRIPTS))
try:
    import e4a_run
    from e4a_diagnostics import fragmentation
    from e4a_policy import project, public_candidate, public_case, rank_roots, successors
finally:
    sys.path.pop(0)

from semantic_pallet_planner.evaluation.geometry_oracle import check_candidate
from semantic_pallet_planner.jev_select import episode
from semantic_pallet_planner.jev_select.config import generator_config_for
from semantic_pallet_planner.jev_select.contracts import digest
from semantic_pallet_planner.jev_select.packaging_runtime import DATA_VERSION, INSTRUCTION, layout_facts
from semantic_pallet_planner.jev_select.stability.monitor import load_monitor_config
from semantic_pallet_planner.o4.buffer.buffer_state import initial, place, receive
from semantic_pallet_planner.o4.extensions.e2.candidates import generate


class PublicFieldsOnly(Mapping):
    def __init__(self, data):
        self.public = {key: data[key] for key in ("model_state", "criteria")}

    def __getitem__(self, key):
        if key not in self.public:
            raise AssertionError(f"Choice policy read private key {key}")
        return self.public[key]

    def __iter__(self):
        raise AssertionError("Choice policy enumerated the private envelope")

    def __len__(self):
        raise AssertionError("Choice policy inspected the private envelope")


def fixture():
    items = [
        {"item_id": name, "mass_kg": mass,
         "dimensions_mm": {"length": 100, "width": 100, "height": 100},
         "stackable": stackable, "top_load_limit_kg_synthetic": 45,
         "fragile": False, "weight_class": "medium", "product_category": "general"}
        for name, mass, stackable in (("a", 10, True), ("b", 9, True), ("c", 11, False), ("future", 15, True))
    ]
    attributes = {
        obj["item_id"]: {"object_id": obj["item_id"], "physical_top_load_limit_kg": 45,
                         "cargo_category": "general", "packaging": {"reinforced": False},
                         "labels": {"no_top_load": not obj["stackable"], "max_top_load_kg": 45}}
        for obj in items
    }
    return {
        "version": DATA_VERSION, "task_id": "E4A_CONSTRUCTED", "mode": "controlled_packaging",
        "layer": "CONSTRUCTED_MECHANISM", "feasibility_status": "UNKNOWN",
        "regions": [], "reference_policy": {"version": DATA_VERSION, "rules": []},
        "instruction_text": INSTRUCTION,
        "container": {"container_id": "fixture", "coordinate_frame": "container_bottom_center",
                      "length_mm": 500, "width_mm": 400, "max_height_mm": 400, "max_payload_kg": 1000},
        "items": items, "attributes": attributes,
    }


def runtime(task):
    return load_monitor_config(data_identity=digest("E4A_CONSTRUCTED"),
                               task_digest=digest(task), enabled=True)


def state_with(task, names):
    state = initial(task["container"], 3)
    for obj in task["items"]:
        if obj["item_id"] in names:
            state = receive(state, obj, task["attributes"][obj["item_id"]])
    return state


class E4ABoundaries(unittest.TestCase):
    def test_choice_only_sees_public_fields_and_ignores_hidden_arrival(self):
        task = fixture()
        altered = deepcopy(task)
        altered["items"][-1]["mass_kg"] = 431
        altered["items"][-1]["dimensions_mm"]["height"] = 399
        cfg = runtime(task)
        state = state_with(task, {"a", "b", "c"})
        ctxs = [episode.decision_inputs(state, variant, cfg, "E4A", "E4A_D0000")[3]
                for variant in (task, altered)]
        self.assertEqual(ctxs[0].data["model_state"], ctxs[1].data["model_state"])
        self.assertEqual(ctxs[0].data["criteria"], ctxs[1].data["criteria"])
        self.assertEqual(len(ctxs[0].data["model_state"]["available_objects"]), 3)
        gen = generator_config_for(cfg)
        for arm in (e4a_run.LOAD, e4a_run.GEOM, e4a_run.BOTH):
            with self.subTest(arm=arm), patch.object(e4a_run.selector, "result", side_effect=lambda ctx, **kw: kw["label"]):
                choice = e4a_run.TimedChoice(policy=e4a_run.make_policy(arm, gen, 6))
                labels = [
                    choice.select(SimpleNamespace(data=PublicFieldsOnly(ctx.data)), decision_id=f"D{i}")
                    for i, ctx in enumerate(ctxs)
                ]
                self.assertEqual(*labels)

    def test_policy_import_and_shadow_do_not_load_pct(self):
        code = """
import sys
from importlib.abc import MetaPathFinder
class Deny(MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if ".stability" in fullname:
            raise AssertionError("Policy attempted a stability-module import")
sys.meta_path.insert(0, Deny())
from e4a_policy import PublicPolicy
from semantic_pallet_planner.jev_select.config import generator_config
box = {"object_id": "B001", "dimensions_mm": {"length":100,"width":100,"height":100},
       "mass_kg": 10, "max_top_load_kg": 45, "stackable": True}
state = {"placed_objects": [], "available_objects": [box, box | {"object_id": "B002"}],
         "container": {"length_mm":500,"width_mm":400,"max_height_mm":400,"max_payload_kg":1000}}
criteria = {"C01": {"pick_object":"B001","pose":{"x_mm":0,"y_mm":0,"z_base_mm":0,"yaw_deg":0},
                   "oriented_size_mm":[100,100,100], "features":{"geometry_score":0.8}}}
assert PublicPolicy(generator_config(), depth=2, load_aware=True, top_k=6).choose(state, criteria) == "C01"
assert not any(".stability" in key for key in sys.modules)
"""
        completed = subprocess.run([sys.executable, "-c", code], cwd=SCRIPTS,
                                   env={"PATH": "/usr/bin:/bin", "PYTHONDONTWRITEBYTECODE": "1",
                                        "PYTHONPATH": str(SCRIPTS.parents[1] / "src")},
                                   capture_output=True, text=True)
        self.assertEqual(completed.returncode, 0, completed.stderr)

    def test_monitor_enters_once_per_final_action(self):
        from semantic_pallet_planner.jev_select.stability import balance_adapter
        from semantic_pallet_planner.jev_select.stability import monitor

        task = fixture()
        config = runtime(task)
        policy = e4a_run.make_policy(e4a_run.BOTH, generator_config_for(config), 6)
        choice = e4a_run.TimedChoice(policy=policy)
        with patch.object(balance_adapter, "assess_candidate", wraps=balance_adapter.assess_candidate) as assess, \
                patch.object(monitor, "monitor_selected_action", wraps=monitor.monitor_selected_action) as entered:
            run = episode.run_episode(task, choice, config, job_id="E4A", method=config["selector"])
        selected = [e for e in run["events"] if e.get("selection")]
        self.assertGreater(len(choice.samples), 0)
        self.assertEqual(len(selected), entered.call_count)
        self.assertEqual(len(selected), assess.call_count)
        for call in entered.call_args_list:
            _, candidate, event, _ = call.args
            self.assertEqual(event["selection"]["selected_candidate_id"], candidate["candidate_id"])

    def test_formal_paths_and_unauthorized_raw_are_blocked_before_open(self):
        with TemporaryDirectory() as temporary:
            base = Path(temporary)
            guard = e4a_run.DataBoundary(base)
            with guard.protect(), patch.object(e4a_run, "decode_authorized_bedbpp_order") as reader:
                with self.assertRaisesRegex(PermissionError, "holdout"):
                    (base / "tier_p_12_manifest.json").open()
                with self.assertRaisesRegex(PermissionError, "holdout"):
                    list((base / "EXP_TIER_P_EXAMPLE_P1_HOLDOUT12_PREFLIGHT").iterdir())
                with self.assertRaisesRegex(PermissionError, "authorized"):
                    guard.raw.open()
                with self.assertRaisesRegex(RuntimeError, "outside sealed"):
                    guard.decode("SYNTHETIC_FORMAL", {"SYNTHETIC_DEV": {"representative_raw_key": "SYNTHETIC_DEV"}})
                reader.assert_not_called()
            self.assertEqual(guard.blocked, 3)
            self.assertEqual(guard.raw_opens, 0)
            self.assertFalse(guard.decoded)

    def test_shadow_matches_live_backend_and_load_propagation(self):
        task = fixture()
        cfg = runtime(task)
        generator = generator_config_for(cfg)
        state = state_with(task, {"a", "b", "c"})
        _, _, bundle, ctx = episode.decision_inputs(state, task, cfg, "E4A", "E4A_D0000")
        projected = public_case(ctx.data["model_state"])
        criteria = ctx.data["criteria"]
        policy = e4a_run.make_policy(e4a_run.BOTH, generator, 6)
        label = policy.choose(ctx.data["model_state"], criteria)
        self.assertEqual(label, policy.choose(ctx.data["model_state"], dict(reversed(list(criteria.items())))))
        self.assertIn(label, rank_roots(criteria)[:6])
        root_id = ctx.data["display_mapping"][label]["candidate_id"]
        root = next(c for c in bundle.data["selectable_candidates"] if c["candidate_id"] == root_id)
        real_after = place(state, root)
        shadow = project(projected, public_candidate(criteria[label]))
        direct_shadow = successors(shadow, generator)
        aliases = {o["object_id"]: p["item"]["item_id"] for o, p in
                   zip(ctx.data["model_state"]["available_objects"], state["pending_items"])}
        key = lambda c: (tuple(c["pose"].values()), tuple(c["oriented_size_mm"]))
        for alias, candidates in direct_shadow.items():
            actual, _ = generate(real_after, aliases[alias], [], generator)
            self.assertEqual([key(c) for c in candidates], [key(c) for c in actual])
            for candidate in candidates:
                self.assertEqual(check_candidate(shadow, shadow, candidate), [])
                leaf = project(shadow, candidate)
                loads, _, _ = layout_facts(leaf["placed_items"])
                for box in leaf["placed_items"]:
                    self.assertAlmostEqual(loads[box["item_id"]], box["supported_load_kg"])
        self.assertEqual(len(projected["placed_items"]), 0)
        self.assertEqual(len(projected["available_items"]), 3)

    def test_disjoint_coplanar_faces_are_fragmented(self):
        def box(x, y):
            return {"pose": {"x_mm": x, "y_mm": y, "z_base_mm": 0}, "oriented_size_mm": [100, 100, 100]}
        case = {"container": {"max_height_mm": 600}, "placed_items": [box(0, 0), box(100, 0), box(200, 100)]}
        facts = fragmentation(case, 100)
        self.assertEqual(facts["coplanar_patch_count"], 2)
        self.assertEqual(facts["largest_coplanar_patch_mm2"], 20_000)
        self.assertEqual(facts["coplanar_fragmentation_mm2"], 10_000)


if __name__ == "__main__":
    unittest.main()

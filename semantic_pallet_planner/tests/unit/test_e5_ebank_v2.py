"""Offline E5a contract tests."""
import ast
from pathlib import Path
from types import SimpleNamespace
import unittest

from semantic_pallet_planner.jev_select.ebank import (
    EBankCalibratedSelector, FAMILIES, calibrate, public_binding, retrieve,
)
from semantic_pallet_planner.jev_select.ebank.atoms import OPERATORS, PublicAtoms
from semantic_pallet_planner.jev_select.ebank.pool_train import allocate, metadata_guard

ROOT = Path.cwd()


class EBankContract(unittest.TestCase):
    def setUp(self):
        pose = {"z_base_mm": 0, "x_mm": 0, "y_mm": 0, "yaw_deg": 0}
        self.criteria = {"C01": {"pick_object": "first", "pose": pose},
                         "C02": {"pick_object": "second", "pose": pose}}
        self.probs = {"C01": 0.1, "C02": 0.9}
        self.card = {"card_id": "test", "family_id": FAMILIES[0], "predicate_layer": {
            "operator_id": OPERATORS[FAMILIES[0]], "confidence": 1.0, "base_weight": 0.45}}

    def test_sealed_allocation(self):
        with metadata_guard() as counts:
            train, dev = allocate(ROOT)
        self.assertEqual(len(dev["orders"]), 12)
        self.assertEqual(len(train["orders"]), 30)
        self.assertEqual([v["component_count"] for v in train["allocation_proof"].values()], [126, 12, 12, 30])
        self.assertFalse(any(counts.values()))

    def test_formal_and_raw_guard(self):
        with metadata_guard():
            for path in ("tier_p_12_manifest.json", "pool1_tier_p_holdout.json", "raw/bed_bpp/bed-bpp_v1.json"):
                with self.assertRaises(PermissionError):
                    Path(path).open("rb")

    def test_empty_and_invalid(self):
        self.assertEqual(retrieve([], None, None), [])
        label, audit = calibrate(self.criteria, "C02", self.probs, None, [])
        self.assertEqual(label, "C02")
        self.assertTrue(audit["preserved"])
        for p in ({"C02": 1.0}, {"C01": -0.1, "C02": 1.1}, {"C01": 0.1, "C02": float("nan")},
                  {"C01": 0.1, "C02": 0.8}):
            with self.assertRaisesRegex(ValueError, "invalid_response"):
                calibrate(self.criteria, "C02", p, None, [])

    def test_projection_and_all_occluded_fallback(self):
        for occluded, expected in (({"C01": False, "C02": True}, "C01"),
                                   ({"C01": True, "C02": True}, "C02")):
            atoms = SimpleNamespace(occluded=occluded)
            label, audit = calibrate(self.criteria, "C02", self.probs, atoms, [(self.card, 1.0)])
            self.assertEqual(label, expected)
            self.assertEqual(audit["all_occluded_fallback"], all(occluded.values()))
            self.assertAlmostEqual(sum(audit["posterior"].values()), 1.0)
            if expected == "C01":
                self.assertEqual(audit["posterior"]["C02"], 0.0)

    def test_selector_rejects_invalid_prior_and_binding(self):
        context = SimpleNamespace(data={
            "version": "jev_decision_context_v5", "model_state": {}, "criteria": self.criteria,
            "display_mapping": {}, "local_binding": {}, "request_body": {"model": "local"},
        })
        valid_binding = public_binding(context)
        for probabilities, binding in (({"C02": 1}, valid_binding), (self.probs, "unbound")):
            policy = EBankCalibratedSelector([], {}, "dev", lambda *_: ("C02", probabilities, binding))
            result = policy.select(context, decision_id="test").data
            self.assertEqual(result["status"], "invalid_response")
            self.assertIsNone(result["selected_candidate_id"])

    def test_public_atoms_ignore_future(self):
        obj = {"object_id": "first", "dimensions_mm": {"length": 2, "width": 2, "height": 2},
               "mass_kg": 1, "stackable": True, "max_top_load_kg": 1}
        state = {"available_objects": [obj], "placed_objects": [],
                 "container": {"length_mm": 10, "width_mm": 10, "max_height_mm": 10}}
        criterion = self.criteria["C01"] | {"oriented_size_mm": [2, 2, 2], "load_changes": [],
                                            "features": {"support_ratio": 1}}
        criteria = {"C01": criterion}
        original = PublicAtoms(state, criteria, {})
        contaminated = PublicAtoms(state | {"future_items": ["FORBIDDEN"]}, criteria, {})
        self.assertEqual(original.vector(), contaminated.vector())
        self.assertEqual(original.conditions(), contaminated.conditions())

    def test_retrieval_excludes_source_and_caps_each_family(self):
        atoms = SimpleNamespace(count=0, footprint=0, conditions=lambda: {"mixed_clearance"}, vector=lambda: [0] * 16)
        rule = {"placed_count_range": [0, 5], "placed_footprint_range": [0, 1],
                "required_public_conditions": ["mixed_clearance"], "centroid_vector": [0] * 16,
                "min_similarity": 0.78}
        accepted = self.card | {"status": "ACTIVE", "card_id": "B", "trigger_signature": rule,
                                "evidence_ledger": {"source_groups": ["train-second"]}}
        excluded = accepted | {"card_id": "A", "evidence_ledger": {"source_groups": ["train-first"]}}
        lower = accepted | {"card_id": "C"}
        observed = retrieve([lower, excluded, accepted], atoms, "train-first")
        self.assertEqual([(card["card_id"], score) for card, score in observed], [("B", 1)])

    def test_production_boundaries(self):
        directory = ROOT / "semantic_pallet_planner/src/semantic_pallet_planner/jev_select/ebank"
        for path in directory.glob("*.py"):
            text = path.read_text()
            self.assertLessEqual(len(text.splitlines()), 400)
            for node in ast.walk(ast.parse(text)):
                if isinstance(node, ast.FunctionDef):
                    self.assertLessEqual(node.end_lineno - node.lineno + 1, 80)
                if isinstance(node, (ast.Import, ast.ImportFrom)):
                    self.assertNotRegex(ast.unparse(node), r"stability|mock\.patch|\be[34][a-z]_")
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                    self.assertNotIn(node.func.id, {"eval", "exec"})


class EBankCalibrationV2Contract(unittest.TestCase):
    def test_legal_conditioning_and_smoothing(self):
        from semantic_pallet_planner.jev_select.ebank.calibration_v2 import conditional_prior

        self.assertEqual(conditional_prior({"a": 0, "b": 0, "c": 1}, ["a", "b"]), {"a": 0.5, "b": 0.5})
        conditional = conditional_prior({"a": 0.01, "b": 0.09, "c": 0.9}, ["a", "b"])
        self.assertAlmostEqual(conditional["a"], .12)
        self.assertAlmostEqual(sum(conditional.values()), 1)

    def test_v2_safety_bypasses_similarity_and_keeps_source_boundary(self):
        from semantic_pallet_planner.jev_select.ebank.atoms import CONDITIONS

        family = FAMILIES[0]
        atoms = SimpleNamespace(count=40, footprint=.5, conditions=lambda: {CONDITIONS[family]})
        card = {"status": "ACTIVE", "card_id": "safety", "family_id": family,
                "intervention_mode": "PROJECT_CLEAR", "evidence_ledger": {"source_groups": ["train"]},
                "trigger_signature": {"placed_count_range": [0, 40], "placed_footprint_range": [0, 1],
                                      "cluster_scope": "CLEARANCE_ALL_STAGES", "min_similarity": 1,
                                      "required_public_conditions": [CONDITIONS[family]]}}
        self.assertEqual(retrieve([card], atoms, "dev"), [(card, 1.0)])
        self.assertEqual(retrieve([card], atoms, "train"), [])
        atoms.conditions = lambda: set()
        self.assertEqual(retrieve([card], atoms, "dev"), [])

    def test_v2_fallback_keeps_all_counters_and_rejects_weak_cluster(self):
        from semantic_pallet_planner.jev_select.ebank.bank_v2 import build_bank

        family = FAMILIES[2]
        rows = []
        for i, band in enumerate(([14, 20], [31, 40])):
            rows.append({"root": f"root{i}", "cid": str(i), "band": band, "families": [family],
                         "placed": 13, "vector": [0] * 16, "switch_type": "SAME_BOX_REPOSE",
                         "pairs": {"a": {"delta": 2, "sign": "positive"},
                                   "b": {"delta": -1, "sign": "negative"}}})
        bank = build_bank(rows, {"0", "1"})
        card, = bank["cards"]
        self.assertEqual(card["trigger_signature"]["cluster_scope"], "CROSS_BAND_FALLBACK")
        self.assertEqual(card["predicate_layer"]["confidence"], 2 / 6)
        self.assertEqual(len(card["counterexamples"]), 2)
        rows[0]["pairs"]["b"]["delta"] = -4
        self.assertEqual(build_bank(rows, {"0", "1"})["cards"], [])


class EBankCalibrationV3Contract(unittest.TestCase):
    def test_scale_and_cap_are_applied_to_separate_terms(self):
        from semantic_pallet_planner.jev_select.ebank.calibration_v3 import score_choice

        criteria = {"A": {}, "B": {}}
        # Supply pose keys because selection evaluates deterministic tie keys for every label.
        for criterion in criteria.values():
            criterion.update(pick_object="one", pose=dict(x_mm=0, y_mm=0, z_base_mm=0, yaw_deg=0))
        label, scores, correction = score_choice(criteria, "A", {"A": -1, "B": -3},
                                                 {"A": -2, "B": 2}, 10)
        self.assertEqual(label, "B")
        self.assertEqual(correction, {"A": -2.5, "B": 2.5})
        self.assertEqual(scores, {"A": -3.0, "B": 1.0})

    def test_v3_empty_archive_preserves_native_and_probability_validation(self):
        from semantic_pallet_planner.jev_select.ebank.calibration_v3 import VERSION

        case = EBankContract()
        case.setUp()
        context = SimpleNamespace(data={"criteria": case.criteria, "model_state": {"placed_objects": []}})
        for gamma in (None, 0, float("nan"), -1):
            with self.assertRaisesRegex(ValueError, "frozen gamma"):
                EBankCalibratedSelector([], {}, "dev", None, version=VERSION, gamma=gamma)
        v3 = EBankCalibratedSelector([], {}, "dev", None, archived=True, version=VERSION, gamma=2)
        native, audit = v3.choose(context, "C02", case.probs)
        self.assertEqual(native, "C02")
        self.assertEqual(audit["confidence"], .9)
        self.assertEqual(audit["raw_experience"], {"C01": 0, "C02": 0})
        self.assertAlmostEqual(sum(audit["posterior"].values()), 1)
        with self.assertRaisesRegex(ValueError, "invalid_response"):
            v3.choose(context, "C02", {"C01": .1, "C02": .5})


class EBankCalibrationV4Contract(unittest.TestCase):
    def test_joint_scale_invariance_and_constant_experience(self):
        from math import exp, isfinite
        from semantic_pallet_planner.jev_select.ebank.calibration_v4 import log_experience, score_terms

        p = {"a": .2, "b": .5, "c": .3}
        raw = {"a": -.2, "b": .06, "c": .21}
        base, *_ = score_terms(p, raw, .03)
        for scale in (1e-200, 1e-3, 15, 1e200):
            scaled, *_ = score_terms(p, {k: v * scale for k, v in raw.items()}, .03 * scale)
            for label in base:
                self.assertAlmostEqual(scaled[label], base[label])
        for value in (0, 3, -1000):
            uniform = log_experience(dict.fromkeys(p, value), .03)
            self.assertTrue(all(abs(exp(v) - 1 / 3) < 1e-15 for v in uniform.values()))
        large = log_experience({"a": -1.7e308, "b": 1.7e308}, 1.7e308)
        self.assertTrue(all(map(isfinite, large.values())))
        self.assertAlmostEqual(sum(map(exp, large.values())), 1)

    def test_native_confidence_before_projection_and_clamps(self):
        from math import exp
        from semantic_pallet_planner.jev_select.ebank.calibration_v4 import score_terms

        for p, expected in ((dict.fromkeys(range(10), .1), .15),
                            (dict(enumerate((.2, .14, .16, .17, .18, .15))), .2),
                            ({0: .6, 1: .3, 2: .1}, .6), ({0: .9, 1: .09, 2: .01}, .65)):
            _, log_prior, _, weight = score_terms(p, {1: 0, 2: 0}, .1)
            self.assertEqual(weight, expected)
            self.assertAlmostEqual(exp(log_prior[1]), .9 * p[1] / (p[1] + p[2]) + .05)
        _, log_prior, _, weight = score_terms({0: 1, 1: 0, 2: 0}, {1: 0, 2: 0}, .1)
        self.assertEqual(weight, .65)
        self.assertEqual({k: exp(v) for k, v in log_prior.items()}, {1: .5, 2: .5})

    def test_projection_and_all_blocked_fallback(self):
        from unittest.mock import patch
        from semantic_pallet_planner.jev_select.ebank.calibration_v4 import VERSION
        from semantic_pallet_planner.jev_select.ebank.atoms import CONDITIONS

        case = EBankContract()
        case.setUp()
        family = FAMILIES[0]
        card = case.card | {"status": "ACTIVE", "intervention_mode": "PROJECT_CLEAR",
                            "evidence_ledger": {"source_groups": ["train"]},
                            "trigger_signature": {"placed_count_range": [0, 40], "placed_footprint_range": [0, 1],
                                                  "cluster_scope": "CLEARANCE_ALL_STAGES", "min_similarity": 1,
                                                  "required_public_conditions": [CONDITIONS[family]]}}
        context = SimpleNamespace(data={"criteria": case.criteria, "model_state": {"placed_objects": []}})
        policy = EBankCalibratedSelector([card], {}, "dev", None, version=VERSION, tau=.1)
        for first_blocked in (False, True):
            atoms = SimpleNamespace(count=0, footprint=0, occluded={"C01": first_blocked, "C02": True},
                                    conditions=lambda: set() if first_blocked else {CONDITIONS[family]})
            with patch("semantic_pallet_planner.jev_select.ebank.calibration_v3.PublicAtoms", return_value=atoms):
                chosen, audit = policy.choose(context, "C02", case.probs)
            self.assertEqual(audit["all_occluded_fallback"], first_blocked)
            self.assertEqual(chosen, "C02" if first_blocked else "C01")
            self.assertEqual(audit["projected"], [] if first_blocked else ["C02"])
            if not first_blocked:
                self.assertEqual(audit["log_p_exp"], {"C01": 0})
                self.assertEqual(audit["posterior"]["C02"], 0)

    def test_no_hit_passthrough_and_tau_registration(self):
        from semantic_pallet_planner.jev_select.ebank.calibration_v4 import VERSION

        case = EBankContract()
        case.setUp()
        context = SimpleNamespace(data={"criteria": case.criteria, "model_state": {"placed_objects": []}})
        for tau in (None, 0, -1, float("inf"), float("nan"), True):
            with self.assertRaisesRegex(ValueError, "frozen tau"):
                EBankCalibratedSelector([], {}, "dev", None, version=VERSION, tau=tau)
        with self.assertRaisesRegex(ValueError, "only for v4"):
            EBankCalibratedSelector([], {}, "dev", None, tau=.1)
        policy = EBankCalibratedSelector([], {}, "dev", None, version=VERSION, tau=.1)
        chosen, audit = policy.choose(context, "C02", {"C01": .5, "C02": .5})
        self.assertEqual(chosen, "C02")
        self.assertEqual(audit["hits"], [])
        self.assertEqual(audit["projected"], [])
        self.assertTrue(audit["preserved"])
        with self.assertRaisesRegex(ValueError, "invalid_response"):
            policy.choose(context, "C02", {"C01": .6, "C02": .4})

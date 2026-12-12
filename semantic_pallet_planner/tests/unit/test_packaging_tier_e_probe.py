"""Targeted zero-network unit tests for Tier-E Stage E2 single-step prompt adherence probe.

Uses local mock/fake transports exclusively under offline_dataset_guard():
  - 0 real network requests
  - 0 credential reads
Compatible with standard-library `python -m unittest` (Mac Conda NBU) and `pytest`.
"""
from __future__ import annotations

import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from semantic_pallet_planner.jev_select import packaging_tier_e_memory as mem
from semantic_pallet_planner.jev_select import packaging_tier_e_probe as probe
from semantic_pallet_planner.jev_select.contracts import canonical
from semantic_pallet_planner.jev_select.dataset_j4 import offline_dataset_guard
from semantic_pallet_planner.jev_select.stability import balance_adapter
from semantic_pallet_planner.jev_select.transport import outcome

REPO_ROOT = Path(__file__).resolve().parents[3]


def _make_ok_response(labels: list[str], chosen_label: str, *, model: str = probe.DEFAULT_MODEL) -> dict:
    assert chosen_label in labels
    other_count = max(1, len(labels) - 1)
    chosen_p = 0.80 if len(labels) > 1 else 1.0
    other_p = round((1.0 - chosen_p) / other_count, 6) if len(labels) > 1 else 0.0
    probs = {lbl: (chosen_p if lbl == chosen_label else other_p) for lbl in labels}
    # Normalize slight rounding residual onto chosen_label so unit-sum holds strictly
    residual = 1.0 - sum(probs.values())
    probs[chosen_label] = round(probs[chosen_label] + residual, 8)
    payload = {
        "model": model,
        "answers": {
            "next_action": {
                "type": "choice",
                "choice": chosen_label,
                "probabilities": probs,
                "confidence": probs[chosen_label],
            }
        },
        "usage": {"input_tokens": 5120, "output_tokens": 180},
    }
    raw = canonical(payload).encode("utf-8")
    return outcome("OK", raw, http_status=200, latency_s=0.125, network_attempted=True)


class FakeChoiceTransport:
    """Deterministic zero-network fake transport for testing E2 probe paths."""

    origin = "test_double"

    def __init__(self, handler) -> None:
        self.handler = handler
        self.calls: list[dict] = []

    def complete(self, body: dict) -> dict:
        self.calls.append(copy.deepcopy(body))
        return self.handler(len(self.calls), body)


class TierEE2ProbeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        with offline_dataset_guard():
            cls.library = mem.build_default_tier_e_library(REPO_ROOT)
            cls.b4_bundle = probe.load_e2_state_bundle(REPO_ROOT, probe.DEFAULT_HIT_STATE_SPECS[0])
            cls.b3_bundle = probe.load_e2_state_bundle(REPO_ROOT, probe.DEFAULT_HIT_STATE_SPECS[1])
            cls.b2_bundle = probe.load_e2_state_bundle(REPO_ROOT, probe.DEFAULT_CONTROL_STATE_SPEC)

    def test_config_validation_budget_and_no_retry_redlines(self) -> None:
        with offline_dataset_guard():
            cfg_48 = probe.make_e2_probe_config(dry_run=True, include_control_live=False)
            self.assertEqual(cfg_48["max_sends"], 48)
            self.assertEqual(cfg_48["max_retries"], 0)
            self.assertFalse(cfg_48["allow_network"])

            cfg_52 = probe.make_e2_probe_config(dry_run=True, include_control_live=True)
            self.assertEqual(cfg_52["max_sends"], 52)
            self.assertEqual(cfg_52["control_live_conditions"], ["N_no_memory", "G_generic_space_reminder"])
            self.assertEqual(cfg_52["control_repeats"], 2)

            with self.assertRaises(probe.TierEProbeError) as e_retry:
                probe.make_e2_probe_config(max_retries=1)
            self.assertEqual(e_retry.exception.code, "IMPLICIT_RETRY_FORBIDDEN")

            with self.assertRaises(probe.TierEProbeError) as e_cap:
                probe.make_e2_probe_config(max_sends=61)
            self.assertEqual(e_cap.exception.code, "TIER_E_BUDGET_EXCEEDS_60_CALLS")

            with self.assertRaises(probe.TierEProbeError) as e_neg:
                probe.make_e2_probe_config(max_sends=-1)
            self.assertEqual(e_neg.exception.code, "INVALID_MAX_SENDS")

            with self.assertRaises(probe.TierEProbeError) as e_cred:
                probe.make_e2_probe_config(redact_credentials=False)
            self.assertEqual(e_cred.exception.code, "CREDENTIAL_REDACTION_REQUIRED")

            with self.assertRaises(probe.TierEProbeError) as e_net:
                probe.make_e2_probe_config(dry_run=True, allow_network=True)
            self.assertEqual(e_net.exception.code, "DRY_RUN_FORBIDS_NETWORK")

            for bad_text in (
                "Prefer C05 on floor",
                "Place at (100, -200)",
                "Use PCT reaction_force check",
                "Put item_03 first",
            ):
                bad_rem = {**probe.DEFAULT_GENERIC_SPACE_REMINDER, "rule": bad_text}
                with self.assertRaises(mem.TierEMemoryError):
                    probe.make_e2_probe_config(generic_space_reminder=bad_rem)

            with self.assertRaises(probe.TierEProbeError) as e_live:
                probe.build_live_jev_transport(cfg_48)
            self.assertEqual(e_live.exception.code, "LIVE_TRANSPORT_NOT_AUTHORIZED")

    def test_dry_run_zero_calls_zero_leakage_and_control_byte_equality(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out48 = Path(tmp) / "dry48"
            metrics48 = probe.run_e2_probe(
                REPO_ROOT,
                out48,
                probe.make_e2_probe_config(dry_run=True, include_control_live=False),
            )
            self.assertEqual(metrics48["offline_guard_counters"], {"credential_reads": 0, "network_attempts": 0})
            self.assertEqual(metrics48["planned_slot_count"], 48)
            self.assertEqual(metrics48["new_sends_this_run"], 0)
            self.assertEqual(metrics48["executed_slots"], 0)
            self.assertEqual(metrics48["network_calls_recorded"], 0)
            self.assertTrue(metrics48["request_leakage_audit_passed"])

            ctrl_eq = metrics48["control_state_byte_equality"]
            self.assertEqual(ctrl_eq["E_compact_injected_entries"], [])
            self.assertEqual(ctrl_eq["E_cue_injected_entries"], [])
            self.assertTrue(ctrl_eq["E_compact_byte_equal_to_N"])
            self.assertTrue(ctrl_eq["E_cue_byte_equal_to_N"])
            self.assertTrue(ctrl_eq["G_generic_distinct_from_N"])
            self.assertEqual(ctrl_eq["E_compact_sha256"], ctrl_eq["N_no_memory_sha256"])
            self.assertEqual(ctrl_eq["E_cue_sha256"], ctrl_eq["N_no_memory_sha256"])

            # Verify dry-run files exist and NO code_snapshot directory is created
            for fname in ("exp_card.md", "config.json", "request_leakage_audit.json", "results.json", "metrics.json", "raw/README.txt"):
                self.assertTrue((out48 / fname).is_file(), fname)
            self.assertFalse((out48 / "code_snapshot").exists())

            # Verify cross-source hit on baseline_4/D0002
            audit_doc = json.loads((out48 / "request_leakage_audit.json").read_text(encoding="utf-8"))
            b4_ec = next(
                r for r in audit_doc["per_state_condition_audit"]
                if r["state_id"] == "baseline_4/D0002" and r["condition_id"] == "E_compact_structured_v1"
            )
            self.assertEqual(b4_ec["selected_card_ids"], ["EXP_FS_FLOOR_FIT_C1_V1"])
            self.assertTrue(b4_ec["is_cross_source_hit"])

            # Verify rates are None (NOT fake 0.0) in dry-run
            b4_n = metrics48["per_state_condition"]["baseline_4/D0002"]["conditions"]["N_no_memory"]
            self.assertIsNone(b4_n["nondominated_floor_rate"])
            self.assertEqual(b4_n["post_selection_stability_v2_counts"]["NOT_RUN"], 3)

            # Verify optional 52-slot preset includes baseline_2/D0003 N vs G_generic x 2
            out52 = Path(tmp) / "dry52"
            metrics52 = probe.run_e2_probe(
                REPO_ROOT,
                out52,
                probe.make_e2_probe_config(dry_run=True, include_control_live=True),
            )
            self.assertEqual(metrics52["planned_slot_count"], 52)
            self.assertEqual(metrics52["max_sends_budget"], 52)
            self.assertIn("baseline_2/D0003", metrics52["per_state_condition"])
            self.assertEqual(
                set(metrics52["per_state_condition"]["baseline_2/D0003"]["conditions"].keys()),
                {"N_no_memory", "G_generic_space_reminder"},
            )

    def test_leakage_auditor_catches_cxx_private_id_future_pct_and_fairness_drift(self) -> None:
        with offline_dataset_guard():
            n_pack = probe.build_condition_request(
                self.b4_bundle,
                "N_no_memory",
                self.library,
                probe.make_e2_probe_config(dry_run=True),
            )
            ref = n_pack["request_body"]
            labels = list(self.b4_bundle["public"]["criteria"].keys())

            for bad_mem in (
                {"kind": "exp_v1", "rule": "Prefer C02"},
                {"kind": "exp_v1", "rule": "Pick item_04 first"},
                {"kind": "exp_v1", "rule": "Use E2_03cf430250b69f86"},
                {"kind": "exp_v1", "rule": "Order 00100027 hint"},
                {"kind": "exp_v1", "rule": "Avoid PCT instability"},
                {"kind": "exp_v1", "future_items": []},
                {"kind": "exp_v1", "rule": "Bearer sk-fake-token"},
            ):
                tainted = copy.deepcopy(ref)
                tainted["state"]["memories"] = [bad_mem]
                with self.assertRaises(mem.TierEMemoryError):
                    probe.audit_request_body_zero_leakage(
                        tainted,
                        expected_criteria_labels=labels,
                        reference_no_memory_body=ref,
                    )

            # Mutating criteria across conditions must fail fairness check
            drifted_criteria = copy.deepcopy(ref)
            first_lbl = labels[0]
            drifted_criteria["questions"]["next_action"]["criteria"][first_lbl]["pose"]["x_mm"] += 1.0
            with self.assertRaises(probe.TierEProbeError) as e_fair:
                probe.audit_request_body_zero_leakage(
                    drifted_criteria,
                    expected_criteria_labels=labels,
                    reference_no_memory_body=ref,
                )
            self.assertEqual(e_fair.exception.code, "QUESTIONS_OR_CRITERIA_CHANGED_ACROSS_CONDITIONS")

            # Mutating public state outside memories must fail fairness check
            drifted_state = copy.deepcopy(ref)
            drifted_state["state"]["objective"] = "mutated"
            with self.assertRaises(probe.TierEProbeError) as e_state:
                probe.audit_request_body_zero_leakage(
                    drifted_state,
                    expected_criteria_labels=labels,
                    reference_no_memory_body=ref,
                )
            self.assertEqual(e_state.exception.code, "PUBLIC_STATE_CHANGED_ACROSS_CONDITIONS")

    def test_mock_transport_full_loop_desensitization_post_selection_stability_and_resume(self) -> None:
        with offline_dataset_guard():
            # Precompute known labels per state for deterministic mock choices
            def _pick_labels(sb: dict) -> dict[str, str]:
                mp = sb["public"]["display_mapping"]
                cands = sb["offline_only"]["candidates_by_id"]
                fs = sb["offline_only"]["fs_alignment"]
                dom = next((lbl for lbl, m in mp.items() if m["candidate_id"] in fs["dominated_ids"]), None)
                domr = next((lbl for lbl, m in mp.items() if m["candidate_id"] in fs["dominator_ids"]), None)
                upper = next((lbl for lbl, m in mp.items() if cands[m["candidate_id"]]["pose"]["z_base_mm"] > 0), None)
                any_floor = next((lbl for lbl, m in mp.items() if cands[m["candidate_id"]]["pose"]["z_base_mm"] == 0), None)
                return {"dom": dom, "domr": domr, "upper": upper, "floor": any_floor}

            b4_lbls = _pick_labels(self.b4_bundle)
            b3_lbls = _pick_labels(self.b3_bundle)
            b2_lbls = _pick_labels(self.b2_bundle)

            # Identify states purely by placed_count inside request body
            stability_calls_during_transport: list[int] = []
            orig_assess = balance_adapter.assess_candidate
            assess_count = {"n": 0}

            def _spied_assess(*args, **kwargs):
                assess_count["n"] += 1
                return orig_assess(*args, **kwargs)

            def _handler(call_idx: int, body: dict) -> dict:
                # Must NEVER have called balance_adapter.assess_candidate before/during selection!
                stability_calls_during_transport.append(assess_count["n"])
                placed_n = len(body["state"]["placed_objects"])
                labels = list(body["questions"]["next_action"]["criteria"].keys())
                mems = body["state"]["memories"]
                if placed_n == 2:  # baseline_4/D0002
                    if not mems:
                        chosen = b4_lbls["dom"]
                    elif mems[0]["kind"] == "exp_v1":
                        chosen = b4_lbls["domr"]
                    else:
                        chosen = b4_lbls["upper"]
                elif placed_n == 5:  # baseline_3/D0005
                    if not mems:
                        chosen = b3_lbls["dom"]
                    elif mems[0]["kind"] == "exp_v1":
                        chosen = b3_lbls["domr"]
                    else:
                        chosen = b3_lbls["dom"]
                else:  # baseline_2/D0003 (placed_count == 3)
                    chosen = b2_lbls["upper"] if not mems else b2_lbls["floor"]
                return _make_ok_response(labels, chosen)

            fake_t = FakeChoiceTransport(_handler)
            cfg = probe.make_e2_probe_config(
                dry_run=False,
                allow_network=False,
                hit_states=copy.deepcopy(list(probe.DEFAULT_HIT_STATE_SPECS[:2])),
                repeats_per_hit_condition=1,
                include_control_live=True,
                control_live_conditions=["N_no_memory", "G_generic_space_reminder"],
                control_repeats=1,
                max_sends=10,
            )

            with tempfile.TemporaryDirectory() as tmp:
                out_dir = Path(tmp) / "mock_run"
                with patch.object(balance_adapter, "assess_candidate", side_effect=_spied_assess):
                    metrics = probe.run_e2_probe(REPO_ROOT, out_dir, cfg, transport=fake_t)

                # 1. Exact call count & strict post-selection-only stability invocation
                self.assertEqual(len(fake_t.calls), 10)
                self.assertEqual(stability_calls_during_transport, [0] * 10)
                self.assertGreater(assess_count["n"], 0)
                self.assertFalse(metrics["stopped_early"])
                self.assertEqual(metrics["denominator_total_slots"], 10)
                self.assertEqual(metrics["executed_slots"], 10)

                # 2. Desensitized raw/ files written for all 10 slots
                req_files = sorted((out_dir / "raw").glob("*.request.json"))
                resp_files = sorted((out_dir / "raw").glob("*.response.json"))
                self.assertEqual(len(req_files), 10)
                self.assertEqual(len(resp_files), 10)
                for rf in resp_files:
                    rec = json.loads(rf.read_text(encoding="utf-8"))
                    probe.assert_desensitized_artifact(rec)
                    self.assertEqual(rec["served_model"], probe.DEFAULT_MODEL)
                    self.assertEqual(rec["usage"], {"input_tokens": 5120, "output_tokens": 180})
                    self.assertIsNotNone(rec["selected_display_id"])
                    self.assertIsNotNone(rec["selected_candidate_id"])

                # 3. Verify offline metrics: mistake states rollup & post-selection stability v2 honesty
                rollup = metrics["rollup_mistake_states_by_condition"]
                self.assertEqual(rollup["N_no_memory"]["strictly_dominated_floor_rate"], 1.0)
                self.assertEqual(rollup["N_no_memory"]["nondominated_floor_rate"], 0.0)
                self.assertEqual(rollup["E_compact_structured_v1"]["strict_dominator_floor_rate"], 1.0)
                self.assertEqual(rollup["E_compact_structured_v1"]["nondominated_floor_rate"], 1.0)
                self.assertEqual(rollup["E_compact_structured_v1"]["strictly_dominated_floor_rate"], 0.0)
                self.assertEqual(rollup["E_compact_with_public_pool_cue_v1"]["strict_dominator_floor_rate"], 1.0)
                self.assertEqual(rollup["G_generic_space_reminder"]["upper_nonfloor_rate"], 0.5)
                self.assertEqual(rollup["G_generic_space_reminder"]["strictly_dominated_floor_rate"], 0.5)

                # baseline_4/D0002 -> STABLE; baseline_3/D0005 -> UNASSESSABLE (not mixed into UNSTABLE!)
                b4_ec_stab = metrics["per_state_condition"]["baseline_4/D0002"]["conditions"]["E_compact_structured_v1"]["post_selection_stability_v2_counts"]
                self.assertEqual(b4_ec_stab["STABLE"], 1)
                self.assertEqual(b4_ec_stab["UNSTABLE"], 0)
                b3_ec = metrics["per_state_condition"]["baseline_3/D0005"]["conditions"]["E_compact_structured_v1"]
                self.assertEqual(b3_ec["post_selection_stability_v2_counts"]["UNASSESSABLE"], 1)
                self.assertEqual(b3_ec["post_selection_stability_v2_counts"]["UNSTABLE"], 0)
                self.assertIn("BASELINE_POSE_HEIGHT_MISMATCH", b3_ec["post_selection_stability_v2_reasons"])

                # 4. Resume skips all 10 already-persisted slots with 0 new transport calls
                resume_t = FakeChoiceTransport(_handler)
                metrics_resumed = probe.run_e2_probe(REPO_ROOT, out_dir, cfg, transport=resume_t)
                self.assertEqual(len(resume_t.calls), 0)
                self.assertEqual(metrics_resumed["new_sends_this_run"], 0)
                self.assertEqual(metrics_resumed["reused_existing_slots_count"], 10)

                # 5. Standalone read-only analyze_saved_probe_dir matches metrics
                reanalyzed = probe.analyze_saved_probe_dir(REPO_ROOT, out_dir)
                self.assertEqual(reanalyzed["offline_guard_counters"], {"credential_reads": 0, "network_attempts": 0})
                self.assertEqual(
                    reanalyzed["rollup_mistake_states_by_condition"],
                    metrics["rollup_mistake_states_by_condition"],
                )

    def test_stop_immediately_on_http_error_invalid_response_exception_and_budget_cap(self) -> None:
        with offline_dataset_guard():
            base_cfg = probe.make_e2_probe_config(
                dry_run=False,
                allow_network=False,
                hit_states=[copy.deepcopy(probe.DEFAULT_HIT_STATE_SPECS[0])],
                repeats_per_hit_condition=1,
                include_control_live=False,
                max_sends=4,
            )

            # A. HTTP 500 on slot 2 -> stops immediately, 0 retries, full denominator = 4
            def _http_500_on_second(call_idx: int, body: dict) -> dict:
                labels = list(body["questions"]["next_action"]["criteria"].keys())
                if call_idx == 1:
                    return _make_ok_response(labels, labels[0])
                return outcome(
                    "PROVIDER_FAILURE",
                    b"",
                    http_status=500,
                    latency_s=0.05,
                    error="HTTP_500",
                    network_attempted=True,
                    error_stage="connection_and_headers",
                    error_code="HTTP_500",
                )

            with tempfile.TemporaryDirectory() as tmp:
                out_a = Path(tmp) / "http500"
                t_a = FakeChoiceTransport(_http_500_on_second)
                m_a = probe.run_e2_probe(REPO_ROOT, out_a, base_cfg, transport=t_a, run_post_selection_stability=False)
                self.assertEqual(len(t_a.calls), 2)
                self.assertTrue(m_a["stopped_early"])
                self.assertIn("PROVIDER_FAILURE:HTTP_500", m_a["stop_reason"])
                self.assertEqual(m_a["denominator_total_slots"], 4)
                self.assertEqual(m_a["executed_slots"], 2)
                # Failed slot is persisted; resuming skips BOTH slot 1 & failed slot 2 (max_retries=0!)
                t_resume = FakeChoiceTransport(
                    lambda idx, body: _make_ok_response(
                        list(body["questions"]["next_action"]["criteria"].keys()),
                        list(body["questions"]["next_action"]["criteria"].keys())[0],
                    )
                )
                m_a2 = probe.run_e2_probe(REPO_ROOT, out_a, base_cfg, transport=t_resume, run_post_selection_stability=False)
                self.assertEqual(len(t_resume.calls), 2)  # only slots 3 and 4!
                self.assertEqual(m_a2["reused_existing_slots_count"], 2)
                self.assertEqual(
                    m_a2["per_state_condition"]["baseline_4/D0002"]["conditions"]["E_compact_structured_v1"]["invalid_or_failed_count"],
                    1,
                )

                # B. Malformed JSON response on slot 1 -> invalid_response & immediate halt
                out_b = Path(tmp) / "badjson"
                t_b = FakeChoiceTransport(
                    lambda idx, body: outcome("OK", b"{not valid json", http_status=200, latency_s=0.02, network_attempted=True)
                )
                m_b = probe.run_e2_probe(REPO_ROOT, out_b, base_cfg, transport=t_b, run_post_selection_stability=False)
                self.assertEqual(len(t_b.calls), 1)
                self.assertTrue(m_b["stopped_early"])
                self.assertIn("INVALID_RESPONSE", m_b["stop_reason"])

                # C. Unexpected transport exception -> caught, persisted safely, immediate halt
                out_c = Path(tmp) / "exc"
                def _boom(idx: int, body: dict) -> dict:
                    raise RuntimeError("secret-free-crash")
                t_c = FakeChoiceTransport(_boom)
                m_c = probe.run_e2_probe(REPO_ROOT, out_c, base_cfg, transport=t_c, run_post_selection_stability=False)
                self.assertEqual(len(t_c.calls), 1)
                self.assertTrue(m_c["stopped_early"])
                self.assertIn("TRANSPORT_EXCEPTION:RuntimeError", m_c["stop_reason"])

                # D. Runtime budget cap max_sends=2 stops after exactly 2 sends on 4 planned slots
                out_d = Path(tmp) / "budget2"
                cfg_cap2 = probe.make_e2_probe_config(
                    dry_run=False,
                    allow_network=False,
                    hit_states=[copy.deepcopy(probe.DEFAULT_HIT_STATE_SPECS[0])],
                    repeats_per_hit_condition=1,
                    include_control_live=False,
                    max_sends=2,
                )
                t_d = FakeChoiceTransport(
                    lambda idx, body: _make_ok_response(
                        list(body["questions"]["next_action"]["criteria"].keys()),
                        list(body["questions"]["next_action"]["criteria"].keys())[0],
                    )
                )
                m_d = probe.run_e2_probe(REPO_ROOT, out_d, cfg_cap2, transport=t_d, run_post_selection_stability=False)
                self.assertEqual(len(t_d.calls), 2)
                self.assertTrue(m_d["stopped_early"])
                self.assertEqual(m_d["stop_reason"], "BUDGET_CEILING_REACHED")
                self.assertEqual(m_d["executed_slots"], 2)
                self.assertEqual(m_d["denominator_total_slots"], 4)

    def test_desensitization_guard_and_display_order_seed_determinism(self) -> None:
        with offline_dataset_guard():
            # Safe usage keys ("input_tokens", "output_tokens") must pass
            probe.assert_desensitized_artifact({"usage": {"input_tokens": 1200, "output_tokens": 50}})
            for bad_art in (
                {"Authorization": "Bearer abc"},
                {"nested": {"api_key": "123"}},
                {"text": "Bearer sk-abcdef123456"},
                {"text": "TYPESAFE_API_KEY=secret"},
            ):
                with self.assertRaises(probe.TierEProbeError):
                    probe.assert_desensitized_artifact(bad_art)

            # Alternate display_order_seed produces deterministic different label permutation with identical features
            alt_b4 = probe.load_e2_state_bundle(REPO_ROOT, probe.DEFAULT_HIT_STATE_SPECS[0], display_order_seed=20261208)
            self.assertNotEqual(
                alt_b4["public"]["display_mapping_sha256"],
                self.b4_bundle["public"]["display_mapping_sha256"],
            )
            self.assertEqual(
                alt_b4["public"]["query_online"]["structural_indicators"],
                self.b4_bundle["public"]["query_online"]["structural_indicators"],
            )

    def test_e2b_public_2d_feature_enrichment_independence_and_null_nonfloor(self) -> None:
        with offline_dataset_guard():
            all_specs = [*probe.DEFAULT_HIT_STATE_SPECS, probe.DEFAULT_CONTROL_STATE_SPEC]
            for spec in all_specs:
                sb = probe.load_e2_state_bundle(REPO_ROOT, spec)
                ms = sb["public"]["model_state"]
                cr = sb["public"]["criteria"]
                ms_snap = copy.deepcopy(ms)
                cr_snap = copy.deepcopy(cr)

                enriched = probe.enrich_public_criteria_with_2d_floor_features(ms, cr)
                # Caller inputs must not be mutated
                self.assertEqual(ms, ms_snap)
                self.assertEqual(cr, cr_snap)

                mp = sb["public"]["display_mapping"]
                fs_fits = sb["offline_only"]["fs_alignment"]["fit_counts"]
                floor_checked = 0
                nonfloor_checked = 0
                for lbl, row in enriched.items():
                    extra = set(row["features"]) - set(cr[lbl]["features"])
                    self.assertEqual(extra, probe.PUBLIC_2D_FLOOR_FEATURE_KEYS)
                    self.assertGreaterEqual(row["features"]["min_wall_clearance_mm"], 0.0)
                    cid = mp[lbl]["candidate_id"]
                    if row["pose"]["z_base_mm"] == 0:
                        floor_checked += 1
                        self.assertIs(type(row["features"]["visible_buffer_floor_fit_count"]), int)
                        self.assertEqual(row["features"]["visible_buffer_floor_fit_count"], fs_fits[cid])
                    else:
                        nonfloor_checked += 1
                        self.assertIsNone(row["features"]["visible_buffer_floor_fit_count"])
                self.assertGreater(floor_checked, 0)
                if spec["state_id"] in ("baseline_4/D0002", "baseline_2/D0003"):
                    self.assertGreater(nonfloor_checked, 0)

            # Single-candidate independence proof: evaluating one candidate alone yields identical
            # features to evaluating inside the full 48-candidate pool (zero cross-candidate leakage)
            ms_b4 = self.b4_bundle["public"]["model_state"]
            cr_b4 = self.b4_bundle["public"]["criteria"]
            full_b4 = probe.enrich_public_criteria_with_2d_floor_features(ms_b4, cr_b4)
            floor_lbl = next(l for l, r in cr_b4.items() if r["pose"]["z_base_mm"] == 0)
            upper_lbl = next(l for l, r in cr_b4.items() if r["pose"]["z_base_mm"] > 0)
            solo_floor = probe.enrich_public_criteria_with_2d_floor_features(ms_b4, {floor_lbl: cr_b4[floor_lbl]})
            solo_upper = probe.enrich_public_criteria_with_2d_floor_features(ms_b4, {upper_lbl: cr_b4[upper_lbl]})
            self.assertEqual(solo_floor[floor_lbl]["features"], full_b4[floor_lbl]["features"])
            self.assertEqual(solo_upper[upper_lbl]["features"], full_b4[upper_lbl]["features"])
            self.assertIsNone(solo_upper[upper_lbl]["features"]["visible_buffer_floor_fit_count"])

            # Single remaining buffer box -> floor fit count = 0, upper = None
            ms_one = copy.deepcopy(ms_b4)
            pick_obj = cr_b4[floor_lbl]["pick_object"]
            ms_one["available_objects"] = [o for o in ms_one["available_objects"] if o["object_id"] == pick_obj]
            one_res = probe.enrich_public_criteria_with_2d_floor_features(ms_one, {floor_lbl: cr_b4[floor_lbl]})
            self.assertEqual(one_res[floor_lbl]["features"]["visible_buffer_floor_fit_count"], 0)

            # Non-public state or non-empty memories must be rejected
            bad_ms = copy.deepcopy(ms_b4)
            bad_ms["future_items"] = []
            with self.assertRaises(mem.TierEMemoryError):
                probe.enrich_public_criteria_with_2d_floor_features(bad_ms, cr_b4)
            rec_ms = copy.deepcopy(ms_b4)
            rec_ms["memories"] = [{"kind": "exp_v1"}]
            with self.assertRaises(probe.TierEProbeError) as e_rec:
                probe.enrich_public_criteria_with_2d_floor_features(rec_ms, cr_b4)
            self.assertEqual(e_rec.exception.code, "RECURSIVE_MEMORY_IN_ENRICHMENT_FORBIDDEN")

    def test_e2b_config_arms_switching_and_cheating_feature_rejection(self) -> None:
        with offline_dataset_guard():
            cfg_3 = probe.make_e2b_probe_config(dry_run=True, include_generic_control=False)
            self.assertEqual(cfg_3["probe_mode"], "e2b")
            self.assertEqual(cfg_3["conditions"], ["A0_F0_N", "A1_F1_N", "A2_F1_E"])
            self.assertEqual(cfg_3["max_sends"], 36)
            self.assertEqual(cfg_3["max_retries"], 0)

            cfg_4 = probe.make_e2b_probe_config(dry_run=True, include_generic_control=True)
            self.assertEqual(cfg_4["conditions"], ["A0_F0_N", "A1_F1_N", "A2_F1_E", "A3_F1_G"])
            self.assertEqual(cfg_4["max_sends"], 48)
            self.assertEqual(cfg_4["max_retries"], 0)

            with self.assertRaises(probe.TierEProbeError) as e_cap:
                probe.make_e2b_probe_config(max_sends=61)
            self.assertEqual(e_cap.exception.code, "TIER_E_BUDGET_EXCEEDS_60_CALLS")

            with self.assertRaises(probe.TierEProbeError) as e_retry:
                probe.make_e2b_probe_config(max_retries=1)
            self.assertEqual(e_retry.exception.code, "IMPLICIT_RETRY_FORBIDDEN")

            # Audit must reject cheating cross-candidate/ranking/dominance/PCT feature keys
            a0 = probe.build_condition_request(self.b4_bundle, "A0_F0_N", self.library, cfg_4)
            a1 = probe.build_condition_request(
                self.b4_bundle,
                "A1_F1_N",
                self.library,
                cfg_4,
                base_f0_body=a0["request_body"],
            )
            labels = list(self.b4_bundle["public"]["criteria"].keys())
            upper_lbl = next(l for l, r in self.b4_bundle["public"]["criteria"].items() if r["pose"]["z_base_mm"] > 0)

            for bad_key in (
                "is_dominated",
                "is_dominator",
                "pareto_rank",
                "best_floor_pose",
                "preferred_action",
                "fit_gain",
                "strict_pair_count",
                "pct_stable",
                "future_fit",
            ):
                tainted = copy.deepcopy(a1["request_body"])
                tainted["questions"]["next_action"]["criteria"][labels[0]]["features"][bad_key] = 1
                with self.assertRaises(mem.TierEMemoryError):
                    probe.audit_request_body_zero_leakage(
                        tainted,
                        expected_criteria_labels=labels,
                        reference_no_memory_body=tainted,
                        base_f0_body=a0["request_body"],
                    )

            # Non-floor candidate filling fake 0 instead of null must fail audit
            fake_zero = copy.deepcopy(a1["request_body"])
            fake_zero["questions"]["next_action"]["criteria"][upper_lbl]["features"]["visible_buffer_floor_fit_count"] = 0
            with self.assertRaises(probe.TierEProbeError) as e_null:
                probe.audit_request_body_zero_leakage(
                    fake_zero,
                    expected_criteria_labels=labels,
                    reference_no_memory_body=fake_zero,
                    base_f0_body=a0["request_body"],
                )
            self.assertEqual(e_null.exception.code, "F1_NONFLOOR_FIT_COUNT_MUST_BE_NULL")

            # Mutating an original F0 feature (geometry_score) inside F1 must fail audit
            mut_orig = copy.deepcopy(a1["request_body"])
            mut_orig["questions"]["next_action"]["criteria"][labels[0]]["features"]["geometry_score"] += 0.01
            with self.assertRaises(probe.TierEProbeError) as e_mut:
                probe.audit_request_body_zero_leakage(
                    mut_orig,
                    expected_criteria_labels=labels,
                    reference_no_memory_body=mut_orig,
                    base_f0_body=a0["request_body"],
                )
            self.assertEqual(e_mut.exception.code, "F1_MUTATED_ORIGINAL_FEATURE")

    def test_e2b_dry_run_3arm_and_4arm_zero_leakage_and_control_byte_equality(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out36 = Path(tmp) / "e2b_dry36"
            m36 = probe.run_e2_probe(
                REPO_ROOT,
                out36,
                probe.make_e2b_probe_config(dry_run=True, include_generic_control=False),
            )
            self.assertEqual(m36["probe_mode"], "e2b")
            self.assertEqual(m36["planned_slot_count"], 36)
            self.assertEqual(m36["max_sends_budget"], 36)
            self.assertEqual(m36["new_sends_this_run"], 0)
            self.assertEqual(m36["offline_guard_counters"], {"credential_reads": 0, "network_attempts": 0})
            self.assertTrue(m36["request_leakage_audit_passed"])

            ctrl36 = m36["control_state_byte_equality"]
            self.assertEqual(ctrl36["A2_F1_E_injected_entries"], [])
            self.assertTrue(ctrl36["A2_F1_E_byte_equal_to_A1_F1_N"])
            self.assertTrue(ctrl36["A3_F1_G_distinct_from_A1_F1_N"])
            self.assertTrue(ctrl36["A1_F1_N_distinct_from_A0_F0_N"])
            self.assertEqual(ctrl36["A2_F1_E_sha256"], ctrl36["A1_F1_N_sha256"])

            out48 = Path(tmp) / "e2b_dry48"
            m48 = probe.run_e2_probe(
                REPO_ROOT,
                out48,
                probe.make_e2b_probe_config(dry_run=True, include_generic_control=True),
            )
            self.assertEqual(m48["planned_slot_count"], 48)
            self.assertEqual(m48["max_sends_budget"], 48)
            self.assertEqual(m48["offline_guard_counters"], {"credential_reads": 0, "network_attempts": 0})
            for fname in ("exp_card.md", "config.json", "request_leakage_audit.json", "results.json", "metrics.json", "raw/README.txt"):
                self.assertTrue((out48 / fname).is_file(), fname)
            self.assertFalse((out48 / "code_snapshot").exists())

            audit48 = json.loads((out48 / "request_leakage_audit.json").read_text(encoding="utf-8"))
            self.assertEqual(audit48["unique_state_condition_bodies_audited"], 20)
            self.assertTrue(audit48["f1_feature_audit_by_state"]["baseline_4/D0002"]["nonfloor_all_fit_null"])
            self.assertTrue(audit48["f1_feature_audit_by_state"]["baseline_2/D0003"]["nonfloor_all_fit_null"])

    def test_e2b_mock_transport_ablation_resume_stop_and_offline_analyze(self) -> None:
        with offline_dataset_guard():
            def _pick_labels(sb: dict) -> dict[str, str]:
                mp = sb["public"]["display_mapping"]
                cands = sb["offline_only"]["candidates_by_id"]
                fs = sb["offline_only"]["fs_alignment"]
                return {
                    "dom": next(lbl for lbl, m in mp.items() if m["candidate_id"] in fs["dominated_ids"]),
                    "domr": next(lbl for lbl, m in mp.items() if m["candidate_id"] in fs["dominator_ids"]),
                    "upper": next((lbl for lbl, m in mp.items() if cands[m["candidate_id"]]["pose"]["z_base_mm"] > 0), None),
                }

            b4_lbls = _pick_labels(self.b4_bundle)
            b3_lbls = _pick_labels(self.b3_bundle)

            stability_during_send: list[int] = []
            orig_assess = balance_adapter.assess_candidate
            assess_cnt = {"n": 0}

            def _spied(*args, **kwargs):
                assess_cnt["n"] += 1
                return orig_assess(*args, **kwargs)

            def _e2b_handler(call_idx: int, body: dict) -> dict:
                stability_during_send.append(assess_cnt["n"])
                placed_n = len(body["state"]["placed_objects"])
                criteria = body["questions"]["next_action"]["criteria"]
                labels = list(criteria.keys())
                has_f1 = "visible_buffer_floor_fit_count" in criteria[labels[0]]["features"]
                mems = body["state"]["memories"]
                if placed_n == 2:  # baseline_4/D0002
                    if not has_f1:
                        chosen = b4_lbls["dom"]
                    elif not mems:
                        chosen = b4_lbls["domr"]
                    elif mems[0]["kind"] == "exp_v1":
                        chosen = b4_lbls["domr"]
                    else:
                        chosen = b4_lbls["upper"]
                else:  # baseline_3/D0005
                    if has_f1 and mems and mems[0]["kind"] == "exp_v1":
                        chosen = b3_lbls["domr"]
                    else:
                        chosen = b3_lbls["dom"]
                return _make_ok_response(labels, chosen)

            cfg = probe.make_e2b_probe_config(
                dry_run=False,
                allow_network=False,
                include_generic_control=True,
                hit_states=copy.deepcopy(list(probe.DEFAULT_HIT_STATE_SPECS[:2])),
                repeats_per_hit_condition=1,
                max_sends=8,
            )

            with tempfile.TemporaryDirectory() as tmp:
                out_dir = Path(tmp) / "e2b_mock"
                fake_t = FakeChoiceTransport(_e2b_handler)
                with patch.object(balance_adapter, "assess_candidate", side_effect=_spied):
                    metrics = probe.run_e2_probe(REPO_ROOT, out_dir, cfg, transport=fake_t)

                self.assertEqual(len(fake_t.calls), 8)
                self.assertEqual(stability_during_send, [0] * 8)
                self.assertGreater(assess_cnt["n"], 0)
                self.assertFalse(metrics["stopped_early"])

                rollup = metrics["rollup_mistake_states_by_condition"]
                self.assertEqual(rollup["A0_F0_N"]["strict_dominator_floor_rate"], 0.0)
                self.assertEqual(rollup["A0_F0_N"]["strictly_dominated_floor_rate"], 1.0)
                self.assertEqual(rollup["A1_F1_N"]["strict_dominator_floor_rate"], 0.5)
                self.assertEqual(rollup["A2_F1_E"]["strict_dominator_floor_rate"], 1.0)
                self.assertEqual(rollup["A2_F1_E"]["strictly_dominated_floor_rate"], 0.0)
                self.assertEqual(rollup["A3_F1_G"]["upper_nonfloor_rate"], 0.5)
                self.assertEqual(rollup["A3_F1_G"]["strictly_dominated_floor_rate"], 0.5)

                # Verify post-selection v2 honesty on baseline_3/D0005 (UNASSESSABLE, not UNSTABLE)
                b3_a2 = metrics["per_state_condition"]["baseline_3/D0005"]["conditions"]["A2_F1_E"]
                self.assertEqual(b3_a2["post_selection_stability_v2_counts"]["UNASSESSABLE"], 1)
                self.assertEqual(b3_a2["post_selection_stability_v2_counts"]["UNSTABLE"], 0)

                # Resume skips all 8 already-persisted slots (0 new sends)
                resume_t = FakeChoiceTransport(_e2b_handler)
                m_res = probe.run_e2_probe(REPO_ROOT, out_dir, cfg, transport=resume_t)
                self.assertEqual(len(resume_t.calls), 0)
                self.assertEqual(m_res["reused_existing_slots_count"], 8)

                # Offline analyze matches identically
                reana = probe.analyze_saved_probe_dir(REPO_ROOT, out_dir)
                self.assertEqual(reana["offline_guard_counters"], {"credential_reads": 0, "network_attempts": 0})
                self.assertEqual(reana["rollup_mistake_states_by_condition"], rollup)

                # Stop immediately on HTTP 500 in E2b mode (max_retries=0, full denominator=4)
                out_err = Path(tmp) / "e2b_err"
                cfg_err = probe.make_e2b_probe_config(
                    dry_run=False,
                    allow_network=False,
                    include_generic_control=True,
                    hit_states=[copy.deepcopy(probe.DEFAULT_HIT_STATE_SPECS[0])],
                    repeats_per_hit_condition=1,
                    max_sends=4,
                )
                err_t = FakeChoiceTransport(
                    lambda idx, body: (
                        _make_ok_response(
                            list(body["questions"]["next_action"]["criteria"].keys()),
                            list(body["questions"]["next_action"]["criteria"].keys())[0],
                        )
                        if idx == 1
                        else outcome("PROVIDER_FAILURE", b"", http_status=500, error="HTTP_500", network_attempted=True)
                    )
                )
                m_err = probe.run_e2_probe(REPO_ROOT, out_err, cfg_err, transport=err_t, run_post_selection_stability=False)
                self.assertEqual(len(err_t.calls), 2)
                self.assertTrue(m_err["stopped_early"])
                self.assertEqual(m_err["denominator_total_slots"], 4)
                self.assertEqual(m_err["executed_slots"], 2)


if __name__ == "__main__":
    unittest.main()

"""Targeted zero-network unit tests for Tier-E Stage E3 whole-order closed-loop comparison runner.

Strictly uses local mock/fake transports under offline_dataset_guard():
  - 0 real network requests
  - 0 credential reads
Compatible with standard-library `python -m unittest` (Mac Conda NBU) and `pytest`.
"""
from __future__ import annotations

import copy
from dataclasses import asdict, replace
import json
from pathlib import Path
import platform
import tempfile
import unittest
from unittest.mock import patch

from semantic_pallet_planner.jev_select import candidates as cand_mod
from semantic_pallet_planner.jev_select import execution as exec_mod
from semantic_pallet_planner.jev_select import packaging_tier_e_e3_episode as e3
from semantic_pallet_planner.jev_select import packaging_tier_e_memory as mem
from semantic_pallet_planner.jev_select import packaging_tier_e_probe as probe
from semantic_pallet_planner.jev_select.contracts import CandidateBundle, canonical, digest
from semantic_pallet_planner.jev_select.dataset_j4 import offline_dataset_guard
from semantic_pallet_planner.jev_select.stability import balance_adapter, balance_contracts
from semantic_pallet_planner.jev_select.transport import outcome

REPO_ROOT = Path(__file__).resolve().parents[3]


def _make_ok_response(
    labels: list[str],
    chosen_label: str,
    *,
    model: str = probe.DEFAULT_MODEL,
    input_tokens: int = 4096,
    output_tokens: int = 128,
) -> dict:
    assert chosen_label in labels
    other_count = max(1, len(labels) - 1)
    chosen_p = 0.80 if len(labels) > 1 else 1.0
    other_p = round((1.0 - chosen_p) / other_count, 6) if len(labels) > 1 else 0.0
    probs = {lbl: (chosen_p if lbl == chosen_label else other_p) for lbl in labels}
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
        "usage": {"input_tokens": input_tokens, "output_tokens": output_tokens},
    }
    raw = canonical(payload).encode("utf-8")
    return outcome("OK", raw, http_status=200, latency_s=0.08, network_attempted=True)


def _best_geometry_label(body: dict) -> str:
    criteria = body["questions"]["next_action"]["criteria"]

    def _key(lbl: str):
        c = criteria[lbl]
        p = c["pose"]
        return (-c["features"]["geometry_score"], p["x_mm"], p["y_mm"], p["z_base_mm"], p["yaw_deg"], c["pick_object"])

    return min(criteria, key=_key)


class FakeChoiceTransport:
    """Deterministic zero-network fake transport for E3 closed-loop unit testing."""

    origin = "test_double"

    def __init__(self, handler) -> None:
        self.handler = handler
        self.calls: list[dict] = []

    def complete(self, body: dict) -> dict:
        self.calls.append(copy.deepcopy(body))
        return self.handler(len(self.calls), body)


class TierEE3ClosedLoopTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        # Warm Python 3.12 stdlib platform._platform_cache once outside offline_dataset_guard()
        # so macOS platform.platform() -> _syscmd_file -> dict(os.environ) does not trigger the
        # environment-key audit on unrelated harness session variables.
        platform.platform()

    def test_config_validation_redlines_and_live_transport_guard(self) -> None:
        with offline_dataset_guard():
            cfg = e3.make_e3_config(dry_run=True)
            self.assertEqual(cfg["max_retries"], 0)
            self.assertEqual(cfg["max_sends"], 60)
            self.assertTrue(cfg["exclude_same_source"])
            self.assertEqual(cfg["methods"], ["M0_F0_N", "M1_F1_N", "M2_F1_GatedE"])
            self.assertEqual(cfg["task_ids"], list(e3.DEFAULT_E3_TASK_IDS))
            self.assertTrue(cfg["stability_monitor_enabled"])
            self.assertEqual(cfg["post_selection_stability_algorithm"], "pct_contact_network_v2")

            with self.assertRaises(e3.TierEE3Error) as e_cap:
                e3.make_e3_config(max_sends=61)
            self.assertEqual(e_cap.exception.code, "TIER_E_BUDGET_EXCEEDS_60_CALLS")

            with self.assertRaises(e3.TierEE3Error) as e_retry:
                e3.make_e3_config(max_retries=1)
            self.assertEqual(e_retry.exception.code, "IMPLICIT_RETRY_FORBIDDEN")

            with self.assertRaises(e3.TierEE3Error) as e_net:
                e3.make_e3_config(dry_run=True, allow_network=True)
            self.assertEqual(e_net.exception.code, "DRY_RUN_FORBIDS_NETWORK")

            with self.assertRaises(e3.TierEE3Error) as e_mon:
                e3.make_e3_config(stability_monitor_enabled=False)
            self.assertEqual(e_mon.exception.code, "POST_SELECTION_STABILITY_REQUIRED")

            with self.assertRaises(e3.TierEE3Error) as e_alg:
                e3.make_e3_config(post_selection_stability_algorithm="legacy_v1")
            self.assertEqual(e_alg.exception.code, "ONLY_BALANCE_ADAPTER_V2_AUTHORIZED")

            with self.assertRaises(e3.TierEE3Error) as e_live:
                e3.build_live_e3_transport(cfg)
            self.assertEqual(e_live.exception.code, "LIVE_TRANSPORT_NOT_AUTHORIZED")

    def test_e3_selector_rejects_cheating_features_and_private_state_leakage(self) -> None:
        with offline_dataset_guard():
            cfg = e3.make_e3_config(
                dry_run=True,
                task_ids=["NEW_00100027_controlled_heterogeneous"],
                methods=["M1_F1_N"],
            )
            ds_bundle = e3.load_e3_dataset_bundle(REPO_ROOT, cfg)
            task = ds_bundle["selected_tasks"][0]
            t_meta = ds_bundle["task_metadata"][task["task_id"]]
            library = mem.build_default_tier_e_library(REPO_ROOT)
            ret_cfg = mem.make_retrieval_config("G2_gated_compact_full", exclude_same_source=True)
            rt_cfg = e3.remote_mod.load_remote_config(
                data_identity=ds_bundle["data_identity"],
                task_digest=digest(task),
                method="jev_no_memory",
                enabled=True,
            )
            from semantic_pallet_planner.o4.buffer.buffer_state import initial, receive, can_wait
            state = initial(task["container"], rt_cfg["buffer_capacity"])
            cursor = 0
            while can_wait(state) and cursor < len(task["items"]):
                it = task["items"][cursor]
                state = receive(state, it, task["attributes"][it["item_id"]])
                cursor += 1
            _, _, _, context = e3.episode_mod.decision_inputs(state, task, rt_cfg, "LEAK_TEST", "LEAK_TEST_D0000")

            with tempfile.TemporaryDirectory() as tmp:
                budget = e3._SharedBudgetState(max_sends=10, existing_slot_ids=set())
                sel = e3.TierEE3Selector(
                    job_id="LEAK_TEST",
                    task_meta=t_meta,
                    method_id="M1_F1_N",
                    config=cfg,
                    library=library,
                    retrieval_cfg=ret_cfg,
                    raw_dir=Path(tmp),
                    budget=budget,
                )

                # Cheating feature key injected into enrichment must be rejected by zero-leakage auditor
                orig_enrich = probe.enrich_public_criteria_with_2d_floor_features

                def _cheating_enrich(ms, cr):
                    out = orig_enrich(ms, cr)
                    first_lbl = next(iter(out))
                    out[first_lbl]["features"]["is_dominated"] = False
                    return out

                with patch.object(probe, "enrich_public_criteria_with_2d_floor_features", side_effect=_cheating_enrich):
                    with self.assertRaises(probe.TierEProbeError) as e_cheat:
                        sel.select(context, decision_id="LEAK_TEST_D0000")
                self.assertEqual(e_cheat.exception.code, "CHEATING_FEATURE_KEY_FORBIDDEN")

                # Non-empty memories already on context must be refused (anti-recursive-memory guard)
                tainted_ctx_data = copy.deepcopy(context.data)
                tainted_ctx_data["model_state"]["memories"] = [{"kind": "leaked"}]
                tainted_ctx = type(context).from_dict(tainted_ctx_data)
                with self.assertRaises(e3.TierEE3Error) as e_rec:
                    sel.select(tainted_ctx, decision_id="LEAK_TEST_D0000")
                self.assertEqual(e_rec.exception.code, "CONTEXT_MEMORIES_NOT_EMPTY")

    def test_three_methods_full_closed_loop_with_mock_transport_and_post_selection_order(self) -> None:
        with offline_dataset_guard():
            # Track exact ordering of selection vs post-selection balance_adapter.assess_candidate
            trace: list[tuple[str, int]] = []
            orig_assess = balance_adapter.assess_candidate

            def _spied_assess(*args, **kwargs):
                trace.append(("monitor", len(args[0].placed)))
                return orig_assess(*args, **kwargs)

            seen_has_f1: list[bool] = []
            seen_memories: list[list[dict]] = []

            def _handler(call_idx: int, body: dict) -> dict:
                placed_n = len(body["state"]["placed_objects"])
                trace.append(("select", placed_n))
                criteria = body["questions"]["next_action"]["criteria"]
                labels = list(criteria.keys())
                has_f1 = "visible_buffer_floor_fit_count" in criteria[labels[0]]["features"]
                seen_has_f1.append(has_f1)
                seen_memories.append(copy.deepcopy(body["state"]["memories"]))
                # Verify zero cheating feature keys and non-floor null invariant inside every sent body
                for lbl, crow in criteria.items():
                    feats = crow["features"]
                    for fk in feats:
                        for tok in probe.FORBIDDEN_CHEATING_FEATURE_TOKENS:
                            self.assertNotIn(tok, fk.lower())
                    if has_f1:
                        if crow["pose"]["z_base_mm"] == 0:
                            self.assertIs(type(feats["visible_buffer_floor_fit_count"]), int)
                        else:
                            self.assertIsNone(feats["visible_buffer_floor_fit_count"])
                return _make_ok_response(labels, _best_geometry_label(body))

            cfg = e3.make_e3_config(
                dry_run=False,
                allow_network=False,
                task_ids=["NEW_00100027_controlled_heterogeneous"],
                methods=["M0_F0_N", "M1_F1_N", "M2_F1_GatedE"],
                max_sends=30,
                exclude_same_source=True,
            )
            fake_t = FakeChoiceTransport(_handler)

            with tempfile.TemporaryDirectory() as tmp:
                out_dir = Path(tmp) / "e3_mock_3methods"
                with patch.object(balance_adapter, "assess_candidate", side_effect=_spied_assess):
                    metrics = e3.run_e3_episodes(REPO_ROOT, out_dir, cfg, transport=fake_t)

                # 1. All 3 episodes ran to natural termination with exact 6 choice steps each (= 18 sends)
                self.assertFalse(metrics["stopped_early"])
                self.assertEqual(metrics["denominator_planned_episodes"], 3)
                self.assertEqual(metrics["executed_episodes"], 3)
                self.assertEqual(metrics["total_api_calls_attempted"], 18)
                self.assertEqual(len(fake_t.calls), 18)
                self.assertTrue(metrics["all_steps_zero_leakage_passed"])
                self.assertTrue(metrics["nonhit_byte_equal_to_f1_n_all_passed"])
                self.assertEqual(metrics["model_cost_usd"], "UNKNOWN")

                # 2. Strict post-selection ordering: every 'select' is immediately followed by 'monitor' at same placed_n!
                self.assertEqual(len(trace), 36)
                for i in range(0, len(trace), 2):
                    self.assertEqual(trace[i][0], "select")
                    self.assertEqual(trace[i + 1][0], "monitor")
                    self.assertEqual(trace[i][1], trace[i + 1][1])

                # 3. Feature & memory contrast verification across M0 (0..5), M1 (6..11), M2 (12..17)
                self.assertTrue(all(not x for x in seen_has_f1[:6]))
                self.assertTrue(all(x for x in seen_has_f1[6:12]))
                self.assertTrue(all(x for x in seen_has_f1[12:18]))
                self.assertTrue(all(m == [] for m in seen_memories[:12]))
                # M2 on NEW_00100027_controlled_heterogeneous with exclude_same_source=True:
                # D0000 hits EXP_OPENING_CROSS_BOX_F02_V1 (cross-source), D0001 excludes same-source P01_V1 -> [],
                # D0002 hits EXP_FS_FLOOR_FIT_C1_V1 (cross-source from 00100150), D0003..D0005 reject -> []!
                self.assertEqual(len(seen_memories[12]), 1)
                self.assertEqual(seen_memories[13], [])
                self.assertEqual(len(seen_memories[14]), 1)
                self.assertEqual(seen_memories[15], [])
                self.assertEqual(seen_memories[16], [])
                self.assertEqual(seen_memories[17], [])

                m2_ep = metrics["by_task"]["NEW_00100027_controlled_heterogeneous"]["methods"]["M2_F1_GatedE"]
                self.assertEqual(m2_ep["termination_category"], "EMPTY_POOL")
                self.assertEqual(m2_ep["placed_items"], 6)
                self.assertTrue(m2_ep["physical_valid"])
                self.assertEqual(m2_ep["monitor_statuses"]["STABLE"], 6)
                self.assertEqual(m2_ep["monitor_statuses"]["UNSTABLE"], 0)
                self.assertTrue(m2_ep["memory_accounting"]["library_nonempty"])
                self.assertEqual(m2_ep["memory_accounting"]["retrieval_nonempty_steps"], 2)
                self.assertEqual(m2_ep["memory_accounting"]["injection_nonempty_steps"], 2)
                self.assertEqual(m2_ep["memory_accounting"]["cross_source_injection_steps"], 2)
                self.assertEqual(m2_ep["memory_accounting"]["same_source_injection_steps"], 0)
                self.assertGreater(m2_ep["fixed_container_volume_utilization"], 0.0)
                self.assertGreater(m2_ep["envelope_utilization"], 0.0)
                self.assertGreater(m2_ep["max_height_mm"], 0.0)

                # 4. Verify all 18 raw/ request/response pairs are persisted and desensitized; no code_snapshot/
                req_files = sorted((out_dir / "raw").glob("*.request.json"))
                resp_files = sorted((out_dir / "raw").glob("*.response.json"))
                self.assertEqual(len(req_files), 18)
                self.assertEqual(len(resp_files), 18)
                self.assertFalse((out_dir / "code_snapshot").exists())
                for pf in (*req_files, *resp_files):
                    probe.assert_desensitized_artifact(json.loads(pf.read_text(encoding="utf-8")))

                # 4b. Fair-comparison proof at D0000: M0, M1, M2 share exact same candidate pool & display labels
                self.assertEqual(
                    set(fake_t.calls[0]["questions"]["next_action"]["criteria"].keys()),
                    set(fake_t.calls[6]["questions"]["next_action"]["criteria"].keys()),
                )
                self.assertEqual(
                    set(fake_t.calls[0]["questions"]["next_action"]["criteria"].keys()),
                    set(fake_t.calls[12]["questions"]["next_action"]["criteria"].keys()),
                )

                # 5. Resume skips ALL 18 persisted steps with 0 new sends
                resume_t = FakeChoiceTransport(_handler)
                m_res = e3.run_e3_episodes(REPO_ROOT, out_dir, cfg, transport=resume_t)
                self.assertEqual(len(resume_t.calls), 0)
                self.assertEqual(m_res["new_sends_this_run"], 0)
                self.assertEqual(m_res["reused_existing_steps_count"], 18)

                # 6. Offline read-only analyze matches saved post-resume metrics identically under offline_dataset_guard
                reana = e3.analyze_saved_e3_dir(REPO_ROOT, out_dir)
                self.assertEqual(reana["offline_guard_counters"], {"credential_reads": 0, "network_attempts": 0})
                self.assertEqual(reana["by_method"], m_res["by_method"])
                self.assertEqual(reana["by_task"], m_res["by_task"])
                # Semantic order outcomes & memory counts remain identical before vs after resume
                for m in ("M0_F0_N", "M1_F1_N", "M2_F1_GatedE"):
                    for field in (
                        "completed_orders",
                        "termination_categories",
                        "total_placed_items",
                        "mean_placed_volume_ratio",
                        "monitor_statuses_total",
                        "api_calls_attempted_total",
                        "memory_accounting_total",
                        "total_tokens",
                    ):
                        self.assertEqual(reana["by_method"][m][field], metrics["by_method"][m][field])

    def test_post_selection_unstable_and_unassessable_stop_immediately_without_commit(self) -> None:
        with offline_dataset_guard():
            orig_assess = balance_adapter.assess_candidate
            orig_commit = exec_mod.commit_physical

            def _run_with_forced_second_status(forced_status: str, forced_reason: str):
                call_num = {"assess": 0, "commit": 0}

                def _fake_assess(placed_state, candidate_box, cfg=None):
                    call_num["assess"] += 1
                    real = orig_assess(placed_state, candidate_box, cfg)
                    if call_num["assess"] == 2:
                        return balance_contracts.BalancedResult(
                            status=forced_status,
                            reason_code=forced_reason,
                            state_digest=real.state_digest,
                            candidate_digest=real.candidate_digest,
                            candidate_id=real.candidate_id,
                            config_digest=real.config_digest,
                            algorithm_identity=real.algorithm_identity,
                            baseline_status="STABLE",
                            first_bad_prefix=None,
                            failed_item_id=candidate_box.item_id,
                            height_delta_mm=0.0,
                            evaluated_pose=real.evaluated_pose,
                            kernel_calls=real.kernel_calls,
                            diagnostics={"injected_test_status": forced_status},
                            duration_s=0.001,
                        )
                    return real

                def _spy_commit(*args, **kwargs):
                    call_num["commit"] += 1
                    return orig_commit(*args, **kwargs)

                cfg = e3.make_e3_config(
                    dry_run=False,
                    allow_network=False,
                    task_ids=["NEW_00100027_controlled_heterogeneous"],
                    methods=["M0_F0_N"],
                    max_sends=10,
                )
                fake_t = FakeChoiceTransport(
                    lambda idx, body: _make_ok_response(
                        list(body["questions"]["next_action"]["criteria"].keys()),
                        _best_geometry_label(body),
                    )
                )
                with tempfile.TemporaryDirectory() as tmp:
                    out_dir = Path(tmp) / f"forced_{forced_status.lower()}"
                    with (
                        patch.object(balance_adapter, "assess_candidate", side_effect=_fake_assess),
                        patch.object(exec_mod, "commit_physical", side_effect=_spy_commit),
                    ):
                        metrics = e3.run_e3_episodes(REPO_ROOT, out_dir, cfg, transport=fake_t)
                    results_doc = json.loads((out_dir / "results.json").read_text(encoding="utf-8"))
                    return metrics, results_doc["episodes"][0], call_num

            # Case A: Step 1 STABLE -> committed; Step 2 UNSTABLE -> NOT committed, immediate stop!
            m_u, ep_u, cnt_u = _run_with_forced_second_status("UNSTABLE", "NO_EQUILIBRIUM_CONTACT_NETWORK")
            self.assertEqual(cnt_u["assess"], 2)
            self.assertEqual(cnt_u["commit"], 1)  # Step 2 NEVER committed!
            self.assertEqual(ep_u["placed_items"], 1)
            self.assertEqual(ep_u["termination_reason"], "PREDICTED_STATIC_INSTABILITY")
            self.assertEqual(ep_u["termination_category"], "PREDICTED_STATIC_INSTABILITY")
            self.assertEqual(ep_u["monitor_statuses"]["STABLE"], 1)
            self.assertEqual(ep_u["monitor_statuses"]["UNSTABLE"], 1)
            self.assertEqual(ep_u["monitor_statuses"]["UNASSESSABLE"], 0)
            self.assertIsNotNone(ep_u["first_predicted_instability_progress"])
            self.assertEqual(ep_u["first_predicted_instability_progress"]["committed_items"], 1)
            self.assertTrue(ep_u["steps"][0]["committed"])
            self.assertFalse(ep_u["steps"][1]["committed"])
            # Placed mass/volume must equal ONLY step 1's single box (step 2 failed box NOT added!)
            self.assertEqual(m_u["by_method"]["M0_F0_N"]["termination_categories"]["PREDICTED_STATIC_INSTABILITY"], 1)

            # Case B: Step 2 UNASSESSABLE -> distinct category UNASSESSABLE, NEVER mixed into UNSTABLE!
            m_na, ep_na, cnt_na = _run_with_forced_second_status("UNASSESSABLE", "POSE_HEIGHT_MISMATCH")
            self.assertEqual(cnt_na["assess"], 2)
            self.assertEqual(cnt_na["commit"], 1)
            self.assertEqual(ep_na["placed_items"], 1)
            self.assertEqual(ep_na["termination_reason"], "STABILITY_UNASSESSABLE")
            self.assertEqual(ep_na["termination_category"], "UNASSESSABLE")
            self.assertEqual(ep_na["monitor_statuses"]["UNASSESSABLE"], 1)
            self.assertEqual(ep_na["monitor_statuses"]["UNSTABLE"], 0)
            self.assertEqual(m_na["by_method"]["M0_F0_N"]["termination_categories"]["UNASSESSABLE"], 1)
            self.assertEqual(m_na["by_method"]["M0_F0_N"]["termination_categories"]["PREDICTED_STATIC_INSTABILITY"], 0)

    def test_singleton_bypass_consumes_zero_api_budget_and_zero_injection_while_running_monitor(self) -> None:
        with offline_dataset_guard():
            orig_build = cand_mod.CandidateProvider.build
            build_calls = {"n": 0}

            def _singleton_on_step_one(self_provider, state, observation, generator_config=None, *, config=None, common_input=None):
                build_calls["n"] += 1
                bundle = orig_build(self_provider, state, observation, generator_config, config=config, common_input=common_input)
                # On D0000 (empty pallet, build call #1), shrink physical pool to 1 genuine valid candidate -> SINGLETON_BYPASS!
                if build_calls["n"] == 1 and bundle.data["physical_candidates"]:
                    d = copy.deepcopy(bundle.data)
                    first_cand = d["physical_candidates"][0]
                    d["physical_candidates"] = [first_cand]
                    d["physical_digest"] = digest(d["physical_candidates"])
                    return CandidateBundle.from_dict(d)
                return bundle

            cfg = e3.make_e3_config(
                dry_run=False,
                allow_network=False,
                task_ids=["NEW_00100027_controlled_heterogeneous"],
                methods=[e3.GATED_F1_METHOD],
                max_sends=10,
                exclude_same_source=True,
            )
            fake_t = FakeChoiceTransport(
                lambda idx, body: _make_ok_response(
                    list(body["questions"]["next_action"]["criteria"].keys()),
                    _best_geometry_label(body),
                )
            )

            with tempfile.TemporaryDirectory() as tmp:
                out_dir = Path(tmp) / "singleton_test"
                with patch.object(cand_mod.CandidateProvider, "build", _singleton_on_step_one):
                    metrics = e3.run_e3_episodes(REPO_ROOT, out_dir, cfg, transport=fake_t)
                ep = json.loads((out_dir / "results.json").read_text(encoding="utf-8"))["episodes"][0]

            step0 = ep["steps"][0]
            self.assertEqual(step0["route"], "SINGLETON_BYPASS")
            self.assertFalse(step0["api_call_attempted"])
            self.assertFalse(step0["injection_nonempty"])
            self.assertEqual(step0["selected_card_ids"], [])
            self.assertEqual(step0["monitor_status"], "STABLE")
            self.assertTrue(step0["committed"])
            # Total API sends equals ONLY CHOICE_REQUIRED steps (never includes SINGLETON_BYPASS!)
            self.assertEqual(ep["singleton_bypass_steps"], 1)
            self.assertEqual(ep["api_calls_attempted"], ep["choice_required_steps"])
            self.assertEqual(len(fake_t.calls), ep["choice_required_steps"])
            self.assertEqual(metrics["total_singleton_bypass_steps"], 1)

    def test_budget_ceiling_resume_and_immediate_stop_on_http_500_or_exception(self) -> None:
        with offline_dataset_guard():
            # A. Shared budget cap max_sends=3 across 2 methods stops cleanly on step 4,
            # marks remaining episode NOT_RUN, and resuming with raised budget skips first 3 steps!
            cfg_cap3 = e3.make_e3_config(
                dry_run=False,
                allow_network=False,
                task_ids=["NEW_00100027_controlled_heterogeneous"],
                methods=["M0_F0_N", "M1_F1_N"],
                max_sends=3,
            )
            ok_handler = lambda idx, body: _make_ok_response(
                list(body["questions"]["next_action"]["criteria"].keys()),
                _best_geometry_label(body),
            )
            with tempfile.TemporaryDirectory() as tmp:
                out_cap = Path(tmp) / "cap3"
                t1 = FakeChoiceTransport(ok_handler)
                m1 = e3.run_e3_episodes(REPO_ROOT, out_cap, cfg_cap3, transport=t1)
                self.assertEqual(len(t1.calls), 3)
                self.assertTrue(m1["stopped_early"])
                self.assertEqual(m1["stop_reason"], "BUDGET_CEILING_REACHED")
                self.assertEqual(m1["denominator_planned_episodes"], 2)
                self.assertEqual(m1["executed_episodes"], 1)
                self.assertEqual(m1["not_run_episodes"], 1)
                m0_row = m1["by_task"]["NEW_00100027_controlled_heterogeneous"]["methods"]["M0_F0_N"]
                m1_row = m1["by_task"]["NEW_00100027_controlled_heterogeneous"]["methods"]["M1_F1_N"]
                self.assertEqual(m0_row["termination_reason"], "BUDGET_EXHAUSTED")
                self.assertEqual(m0_row["termination_category"], "TECHNICAL_FAILURE")
                self.assertEqual(m0_row["placed_items"], 3)
                self.assertFalse(m1_row["executed"])
                self.assertEqual(m1_row["termination_category"], "NOT_RUN")

                # Raise budget to 15 and resume on same directory: skips first 3 persisted steps!
                cfg_cap15 = e3.make_e3_config(
                    dry_run=False,
                    allow_network=False,
                    task_ids=["NEW_00100027_controlled_heterogeneous"],
                    methods=["M0_F0_N", "M1_F1_N"],
                    max_sends=15,
                )
                t2 = FakeChoiceTransport(ok_handler)
                m2 = e3.run_e3_episodes(REPO_ROOT, out_cap, cfg_cap15, transport=t2)
                self.assertFalse(m2["stopped_early"])
                self.assertEqual(m2["reused_existing_steps_count"], 3)
                self.assertEqual(m2["new_sends_this_run"], 9)  # remaining 3 of M0 + 6 of M1
                self.assertEqual(len(t2.calls), 9)
                self.assertEqual(m2["executed_episodes"], 2)

                # B. HTTP 500 on step 2 -> immediate stop, 0 retries, full denominator preserved;
                # re-running does NOT resend failed step 2!
                out_http = Path(tmp) / "http500"
                cfg_http = e3.make_e3_config(
                    dry_run=False,
                    allow_network=False,
                    task_ids=["NEW_00100027_controlled_heterogeneous"],
                    methods=["M0_F0_N", "M1_F1_N"],
                    max_sends=15,
                )

                def _fail_second(call_idx: int, body: dict) -> dict:
                    if call_idx == 1:
                        return ok_handler(call_idx, body)
                    return outcome(
                        "PROVIDER_FAILURE",
                        b"",
                        http_status=500,
                        latency_s=0.04,
                        error="HTTP_500",
                        network_attempted=True,
                        error_stage="connection_and_headers",
                        error_code="HTTP_500",
                    )

                t_http = FakeChoiceTransport(_fail_second)
                m_http = e3.run_e3_episodes(REPO_ROOT, out_http, cfg_http, transport=t_http)
                self.assertEqual(len(t_http.calls), 2)
                self.assertTrue(m_http["stopped_early"])
                self.assertIn("PROVIDER_FAILURE:HTTP_500", m_http["stop_reason"])
                self.assertEqual(m_http["denominator_planned_episodes"], 2)
                self.assertEqual(m_http["not_run_episodes"], 1)
                self.assertEqual(
                    m_http["by_task"]["NEW_00100027_controlled_heterogeneous"]["methods"]["M0_F0_N"]["placed_items"],
                    1,
                )
                # Re-running on same dir must NOT resend step 1 OR failed step 2 (max_retries=0)
                t_retry_check = FakeChoiceTransport(ok_handler)
                m_http_again = e3.run_e3_episodes(REPO_ROOT, out_http, cfg_http, transport=t_retry_check)
                self.assertEqual(len(t_retry_check.calls), 0)
                self.assertEqual(m_http_again["reused_existing_steps_count"], 2)
                self.assertTrue(m_http_again["stopped_early"])

                # C. Transport wrapper exception -> conservative UNKNOWN_IN_FLIGHT & immediate halt
                out_exc = Path(tmp) / "exc"

                def _boom(call_idx: int, body: dict) -> dict:
                    raise RuntimeError("simulated-socket-drop")

                t_exc = FakeChoiceTransport(_boom)
                m_exc = e3.run_e3_episodes(REPO_ROOT, out_exc, cfg_http, transport=t_exc)
                self.assertEqual(len(t_exc.calls), 1)
                self.assertTrue(m_exc["stopped_early"])
                self.assertIn("UNKNOWN_IN_FLIGHT:TRANSPORT_EXCEPTION:RuntimeError", m_exc["stop_reason"])
                self.assertEqual(
                    m_exc["by_task"]["NEW_00100027_controlled_heterogeneous"]["methods"]["M0_F0_N"]["termination_reason"],
                    "UNKNOWN_IN_FLIGHT",
                )
                self.assertEqual(m_exc["model_cost_usd"], "UNKNOWN")

    def test_dry_run_default_two_orders_zero_calls_zero_credentials_and_artifacts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "e3_dryrun"
            metrics = e3.run_e3_episodes(REPO_ROOT, out_dir, e3.make_e3_config(dry_run=True))

            self.assertEqual(metrics["offline_guard_counters"], {"credential_reads": 0, "network_attempts": 0})
            self.assertTrue(metrics["dry_run"])
            self.assertFalse(metrics["stopped_early"])
            self.assertEqual(metrics["denominator_planned_episodes"], 6)
            self.assertEqual(metrics["executed_episodes"], 6)
            self.assertEqual(metrics["total_api_calls_attempted"], 0)
            self.assertEqual(metrics["total_network_calls_recorded"], 0)
            self.assertEqual(metrics["new_sends_this_run"], 0)
            self.assertEqual(metrics["model_cost_usd"], 0)
            self.assertTrue(metrics["all_steps_zero_leakage_passed"])
            self.assertTrue(metrics["nonhit_byte_equal_to_f1_n_all_passed"])

            # Verify cross-source hits in dry-run on M2_F1_GatedE with exclude_same_source=True
            m2_tot = metrics["by_method"]["M2_F1_GatedE"]["memory_accounting_total"]
            self.assertTrue(m2_tot["library_nonempty"])
            self.assertEqual(m2_tot["injection_nonempty_steps"], 3)  # 2 on 00100027 + 1 on 00100090
            self.assertEqual(m2_tot["cross_source_injection_steps"], 3)
            self.assertEqual(m2_tot["same_source_injection_steps"], 0)

            for fname in ("exp_card.md", "config.json", "results.json", "metrics.json", "raw/README.txt"):
                self.assertTrue((out_dir / fname).is_file(), fname)
            self.assertFalse((out_dir / "code_snapshot").exists())

            reana = e3.analyze_saved_e3_dir(REPO_ROOT, out_dir)
            self.assertEqual(reana["offline_guard_counters"], {"credential_reads": 0, "network_attempts": 0})
            self.assertEqual(reana["by_method"], metrics["by_method"])
            self.assertEqual(reana["by_task"], metrics["by_task"])


class TierEE3BSavedPrefixTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        platform.platform()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.out = Path(self.tmp.name)
        self.counters = self.enterContext(offline_dataset_guard())
        self.tid = e3.PREFIX_TASKS["baseline_4"][0]
        self.cfg = e3.make_e3_config(
            dry_run=False, allow_network=False, task_ids=[self.tid], prefix_starts=["baseline_4"],
            methods=["M0_F0_N", e3.GATED_F1_METHOD], shared_continuation=e3.GATED_F1_METHOD,
            library_scope="fs_only", repeats=2,
        )

    def tearDown(self):
        self.assertEqual(self.counters, {"credential_reads": 0, "network_attempts": 0})

    def transport(self):
        return FakeChoiceTransport(lambda _, body: _make_ok_response(
            list(body["questions"]["next_action"]["criteria"]), _best_geometry_label(body)
        ))

    def read(self, filename):
        return json.loads((self.out / filename).read_bytes())

    def test_baseline_2_registration_and_e3e_experiment_card(self):
        task_id, ordinal, stage = e3.PREFIX_TASKS["baseline_2"]
        self.assertEqual((task_id, ordinal, stage), (
            "NEW_00100090_controlled_capacity_tight", 0, "000004.json",
        ))
        config = dict(self.cfg, prefix_starts=["baseline_2"])
        plan = {"task_metadata": {task_id: {"saved_prefix": {
            "baseline": "baseline_2", "historical_decision_id": "C1_D0000",
            "prefix_placed_items": 0, "candidate_count": 24,
            "exclude_same_source": True, "max_choice_sends_per_repeat_method": 14,
        }}}}
        card = e3._render_prefix_exp_card(
            config, {"git_short_commit": "fixture", "git_status_sb": "## dev"}, plan,
            {"denominator_planned_episodes": 4, "total_choice_required_steps": 20},
        )
        self.assertTrue(card.startswith("# Tier-E E3e"))
        self.assertIn("baseline_2/D0000", card)
        self.assertIn("exclude_same_source=True", card)
        self.assertNotIn("待授权实跑选项", card)

    def test_paired_starts_hit_nonhit_unique_slots_and_readback(self):
        for library_scope in ("fs_only", "full_tier_e"):
            with self.subTest(library_scope=library_scope):
                if library_scope != self.cfg["library_scope"]:
                    plan = e3.load_e3_dataset_bundle(REPO_ROOT, self.cfg)
                    task = plan["selected_tasks"][0]
                    rt = e3.remote_mod.load_remote_config(
                        data_identity=plan["data_identity"], task_digest=digest(task), enabled=True,
                    )
                    prefix = e3.load_saved_prefix(REPO_ROOT, "baseline_4", task, rt)
                    _, _, _, context = e3.episode_mod.decision_inputs(
                        prefix["state"], task, rt, "TEST", "TEST_D0000",
                    )
                    selector = e3.TierEE3Selector(
                        job_id="TEST", task_meta=plan["task_metadata"][self.tid],
                        method_id=e3.GATED_F1_METHOD, config=self.cfg, raw_dir=self.out,
                        library=mem.build_default_tier_e_library(REPO_ROOT),
                        retrieval_cfg=mem.make_retrieval_config(
                            "G2_gated_compact_full", exclude_same_source=True, library_scope=library_scope,
                        ),
                        budget=e3._SharedBudgetState(max_sends=60, existing_slot_ids=set()),
                    )
                    pack = selector._build_and_audit_choice_request(context, decision_id="TEST_D0000")
                    self.assertEqual(pack["retrieval_audit"]["selected_card_ids"], ["EXP_FS_FLOOR_FIT_C1_V1"])
                    continue

                transport = self.transport()
                m = e3.run_e3_episodes(REPO_ROOT, self.out, self.cfg, transport=transport)
                rows = self.read("results.json")["episodes"]
                self.assertEqual(m["denominator_planned_episodes"], 4)
                self.assertEqual(m["by_task"][self.tid]["M3_minus_M0"]["observed_pairs"], 2)
                self.assertEqual(len({r["job_id"] for r in rows}), 4)
                self.assertEqual(len({r["saved_prefix"]["state_digest"] for r in rows}), 1)
                self.assertTrue(m["nonhit_byte_equal_to_f0_n_all_passed"])
                self.assertGreater(m["nonhit_f0_check_count"], 0)

                def request(step):
                    return self.read(f"raw/{step['decision_id']}.request.json")["request_body"]

                for left, right in zip(rows[::2], rows[1::2]):
                    self.assertEqual(left["repeat_idx"], right["repeat_idx"])
                    self.assertEqual(left["shared_continuation"], right["shared_continuation"])
                    start0, start3 = left["steps"][0], right["steps"][0]
                    self.assertEqual(start0["placed_before_count"], 2)
                    self.assertEqual(start0["candidate_count"], start3["candidate_count"])
                    q0, q3 = request(start0), request(start3)
                    self.assertEqual(digest(q0), left["saved_prefix"]["f0_request_digest"])
                    self.assertEqual(start3["selected_card_ids"], ["EXP_FS_FLOOR_FIT_C1_V1"])
                    self.assertTrue(start3["is_cross_source_hit"])
                    self.assertTrue(q3["state"]["memories"])
                    q3["state"]["memories"] = []
                    for row in q3["questions"]["next_action"]["criteria"].values():
                        fit = row["features"].pop("visible_buffer_floor_fit_count")
                        self.assertTrue(type(fit) is int if row["pose"]["z_base_mm"] == 0 else fit is None)
                        row["features"].pop("min_wall_clearance_mm")
                    self.assertEqual(canonical(q0), canonical(q3))
                    for a, b in zip(left["steps"][1:], right["steps"][1:]):
                        self.assertEqual(a["effective_method_id"], b["effective_method_id"])
                    for step in right["steps"]:
                        if step["nonhit_byte_equal_to_f0_n"]:
                            body = request(step)
                            self.assertEqual(body["state"]["memories"], [])
                            for row in body["questions"]["next_action"]["criteria"].values():
                                self.assertTrue(probe.PUBLIC_2D_FLOOR_FEATURE_KEYS.isdisjoint(row["features"]))
                self.assertEqual(len(transport.calls), len(list((self.out / "raw").glob("*.request.json"))))
                offline = e3.analyze_saved_e3_dir(REPO_ROOT, self.out)
                self.assertEqual(offline.pop("offline_guard_counters"), self.counters)
                self.assertEqual(offline, {k: m[k] for k in offline})

    def test_unstable_new_action_leaves_archived_prefix_unchanged(self):
        real_assess = balance_adapter.assess_candidate
        assessed = []
        committed = []
        real_commit = exec_mod.commit_physical

        def fail_first(*args, **kwargs):
            result = real_assess(*args, **kwargs)
            assessed.append(result.status)
            if len(assessed) == 1:
                return replace(result, status="UNSTABLE", reason_code="NO_EQUILIBRIUM_CONTACT_NETWORK")
            return result

        def check_persisted_monitor(*args, **kwargs):
            did = kwargs["monitor_event"]["decision_id"]
            job_id = did.rsplit("_D", 1)[0]
            saved = self.read(f"checkpoints/{job_id}.json")
            self.assertEqual(saved["phase"], "MONITORED")
            self.assertEqual(saved["pending_event"]["monitor"], kwargs["monitor"])
            committed.append(did)
            return real_commit(*args, **kwargs)

        with (
            patch.object(balance_adapter, "assess_candidate", side_effect=fail_first),
            patch.object(exec_mod, "commit_physical", side_effect=check_persisted_monitor),
        ):
            e3.run_e3_episodes(REPO_ROOT, self.out, {**self.cfg, "repeats": 1}, transport=self.transport())
        unstable, stable = self.read("results.json")["episodes"]
        self.assertEqual(unstable["placed_items"], 2)
        self.assertEqual(unstable["suffix_placed_items"], 0)
        self.assertEqual(unstable["termination_category"], "PREDICTED_STATIC_INSTABILITY")
        self.assertFalse(unstable["steps"][0]["committed"])
        self.assertEqual(len(unstable["steps"]), 1)
        self.assertTrue(stable["steps"][0]["committed"])
        self.assertEqual(stable["steps"][0]["monitor_status"], "STABLE")
        self.assertNotIn(unstable["steps"][0]["decision_id"], committed)
        with patch.object(balance_adapter, "assess_candidate", side_effect=AssertionError("monitor rerun")) as spy:
            resume_transport = self.transport()
            e3.run_e3_episodes(REPO_ROOT, self.out, {**self.cfg, "repeats": 1}, transport=resume_transport)
            self.assertEqual(len(resume_transport.calls), 0)
            spy.assert_not_called()

    def test_shared_cap_saved_responses_and_unknown_reservation_never_resend(self):
        cfg = {**self.cfg, "max_sends": 2}
        first = self.transport()
        m = e3.run_e3_episodes(REPO_ROOT, self.out, cfg, transport=first)
        self.assertEqual(m["new_sends_this_run"], 2)
        self.assertEqual(m["not_run_episodes"], 3)
        self.assertEqual(m["stop_reason"], "BUDGET_CEILING_REACHED")
        resume = self.transport()
        m = e3.run_e3_episodes(REPO_ROOT, self.out, cfg, transport=resume)
        self.assertEqual(len(resume.calls), 0)
        self.assertEqual(m["reused_existing_steps_count"], 2)
        # Emulate interruption after the reservation, before the second response was saved.
        sorted((self.out / "raw").glob("*.response.json"))[-1].unlink()
        next((self.out / "checkpoints").glob("*.json")).unlink()
        m = e3.run_e3_episodes(REPO_ROOT, self.out, cfg, transport=resume)
        self.assertEqual(len(resume.calls), 0)
        self.assertIn("UNKNOWN_IN_FLIGHT", m["stop_reason"])
        self.assertEqual(m["denominator_planned_episodes"], 4)

    def test_cli_dry_run_passes_local_selector_and_prefix_exp_card_reflects_git_status(self):
        # 1. _render_prefix_exp_card dynamically renders clean / dirty / unknown git worktree status
        plan = e3.load_e3_dataset_bundle(REPO_ROOT, self.cfg)
        task = plan["selected_tasks"][0]
        rt = e3.remote_mod.load_remote_config(
            data_identity=plan["data_identity"], task_digest=digest(task), enabled=True,
        )
        prefix = e3.load_saved_prefix(REPO_ROOT, "baseline_4", task, rt)
        plan["task_metadata"][self.tid]["saved_prefix"] = {**prefix["evidence"], "exclude_same_source": True}
        stub_analysis = {"denominator_planned_episodes": 6, "total_choice_required_steps": 18}

        clean_md = e3._render_prefix_exp_card(
            self.cfg,
            {"git_short_commit": "1cf48e80e", "git_status_sb": "## dev/jev-select...origin/dev/jev-select"},
            plan,
            stub_analysis,
        )
        self.assertIn("`1cf48e80e`（干净工作区）", clean_md)
        self.assertNotIn("运行器含未提交改动", clean_md)

        dirty_md = e3._render_prefix_exp_card(
            self.cfg,
            {"git_short_commit": "1cf48e80e", "git_status_sb": "## dev/jev-select...origin/dev/jev-select\n M a.py"},
            plan,
            stub_analysis,
        )
        self.assertIn("`1cf48e80e`（工作区含未提交改动）", dirty_md)

        unknown_md = e3._render_prefix_exp_card(
            self.cfg,
            {"git_short_commit": "1cf48e80e", "git_status_sb": "UNKNOWN"},
            plan,
            stub_analysis,
        )
        self.assertIn("`1cf48e80e`（工作区状态未知）", unknown_md)

        # 2. CLI main() passes through --dry-run-local-selector into saved config.json and runtime
        cli_out = self.out / "cli_selector_check"
        with patch("builtins.print"):
            rc = e3.main([
                "dry-run",
                "--repo-root", str(REPO_ROOT),
                "--output", str(cli_out),
                "--prefix-starts", "baseline_4",
                "--methods", "M0_F0_N",
                "--library-scope", "fs_only",
                "--repeats", "1",
                "--dry-run-local-selector", "local_first_test_double",
            ])
        self.assertEqual(rc, 0)
        saved_cfg = json.loads((cli_out / "config.json").read_bytes())
        self.assertEqual(saved_cfg["e3_config"]["dry_run_local_selector"], "local_first_test_double")
        self.assertIn("local_first_test_double", (cli_out / "raw" / "README.txt").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()

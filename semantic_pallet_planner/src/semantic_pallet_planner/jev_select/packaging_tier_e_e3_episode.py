"""Tier-E Stage E3 lightweight whole-order closed-loop comparison runner & offline analyzer.

Strictly reuses the shared public physical/order/monitor machinery without duplicating any
physical solver or episode state machine:
  - Dataset & task adapter: packaging_runtime.load_runtime_dataset
  - Official monitored v6 runtime config: packaging_remote.load_remote_config(..., enabled=True)
  - Public episode loop, candidate generator, display mapping, post-selection balance_adapter (v2),
    and commit_physical: episode.run_episode
  - Pure public single-candidate 2D floor feature enrichment & zero-leakage auditor:
    packaging_tier_e_probe.{enrich_public_criteria_with_2d_floor_features, audit_request_body_zero_leakage}
  - Two-stage gated experience retrieval & public injection:
    packaging_tier_e_memory.{build_default_tier_e_library, query_from_online_public, retrieve_experience,
    inject_into_public_request_state}

Enforces all 4 public redlines (Tier-E fast-iteration mode; no closed Schema proliferation;
no code_snapshot/ copies; max_retries=0; hard budget cap max_sends <= 60; full denominator).
"""
from __future__ import annotations

import argparse
import copy
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import sys
from typing import Any

from . import episode as episode_mod
from . import packaging_remote as remote_mod
from . import packaging_runtime as runtime_mod
from . import packaging_tier_e_memory as mem
from . import packaging_tier_e_probe as probe
from . import selector as selector_mod
from .contracts import DecisionContext, JevSelectError, canonical, digest, validate_schema
from .ledger import exclusive
from .stability.monitor import seal_checkpoint
from .transport import JevTransport

E3_MODULE_VERSION = "jev_tier_e_e3_closed_loop_v1"
TIER_E_HARD_BUDGET_CEILING = probe.TIER_E_HARD_BUDGET_CEILING  # 60

DEFAULT_DATASET_REL = "semantic_pallet_planner/outputs/DATA_JEV_PACKAGING_LOAD_20261102_02"

E3_METHODS_ORDER: tuple[str, ...] = (
    "M0_F0_N",
    "M1_F1_N",
    "M2_F1_GatedE",
)
GATED_F1_METHOD = "M3_GatedF1E"
SUPPORTED_METHODS = (*E3_METHODS_ORDER, GATED_F1_METHOD)
MEMORY_METHODS = ("M2_F1_GatedE", GATED_F1_METHOD)
PREFIX_TASKS = {
    "baseline_4": ("NEW_00100027_source_difficult", 2, "000016.json"),
    "baseline_2": ("NEW_00100090_controlled_capacity_tight", 0, "000004.json"),
    "baseline_3": ("NEW_00100150_controlled_heterogeneous", 5, "000034.json"),
}
PREFIX_PROTOCOL = "jev_tier_e_saved_prefix_v1"

# Default 2-order cross-source-ready development pair (EXPOSED_EXPLORATION, 2 distinct source groups):
#   1) NEW_00100027_controlled_heterogeneous (source 00100027, 19 items, empirical 6-7 choice steps,
#      cross-source hits EXP_FS_FLOOR_FIT_C1_V1 [00100150 -> 00100027] & EXP_OPENING_CROSS_BOX_F02_V1)
#   2) NEW_00100090_controlled_capacity_tight (source 00100090, 14 items [smallest order], empirical
#      6-9 choice steps, 100% cross-source [0 active cards from 00100090], tests both gated
#      non-interference on non-F-S steps and cross-source hits when F-S opportunities arise)
DEFAULT_E3_TASK_IDS: tuple[str, ...] = (
    "NEW_00100027_controlled_heterogeneous",
    "NEW_00100090_controlled_capacity_tight",
)

ALTERNATIVE_E2B_DIRECT_TASK_IDS: tuple[str, ...] = (
    "NEW_00100027_source_difficult",
    "NEW_00100150_controlled_heterogeneous",
)

# Historical & offline local-double reference profiles for budget estimation transparency
TASK_EMPIRICAL_CHOICE_REF: dict[str, dict[str, Any]] = {
    "NEW_00100027_controlled_heterogeneous": {
        "local_geometry_choice_steps": 6,
        "local_first_choice_steps": 7,
        "historical_c1_jev_choice_steps": None,
        "expected_jev_choice_range": [6, 10],
        "cross_source_fs_card": "EXP_FS_FLOOR_FIT_C1_V1 (from 00100150)",
        "notes": "Cross-source F-S hit on EXP_FS_FLOOR_FIT_C1_V1 at D0002 even with exclude_same_source=True.",
    },
    "NEW_00100090_controlled_capacity_tight": {
        "local_geometry_choice_steps": 7,
        "local_first_choice_steps": 6,
        "historical_c1_jev_choice_steps": 9,
        "expected_jev_choice_range": [6, 10],
        "cross_source_fs_card": "EXP_FS_FLOOR_FIT_C1_V1 (from 00100150, trajectory-dependent)",
        "notes": "0 active cards from 00100090 (100% cross-source); smallest item count (14); tests gated non-interference + cross-source hits.",
    },
    "NEW_00100027_source_difficult": {
        "local_geometry_choice_steps": 4,
        "local_first_choice_steps": 7,
        "historical_c1_jev_choice_steps": 5,
        "expected_jev_choice_range": [5, 9],
        "cross_source_fs_card": "EXP_FS_FLOOR_FIT_C1_V1 (from 00100150)",
        "notes": "C1 baseline_4; E2b cross-source 3/3 flip at D0002; 6 non-stackable boxes constrain max packing.",
    },
    "NEW_00100150_controlled_heterogeneous": {
        "local_geometry_choice_steps": 7,
        "local_first_choice_steps": 5,
        "historical_c1_jev_choice_steps": 7,
        "expected_jev_choice_range": [7, 10],
        "cross_source_fs_card": "SAME_SOURCE with EXP_FS_FLOOR_FIT_C1_V1 (from 00100150)",
        "notes": "C1 baseline_3; C1 FirstPair +2 boxes upside and E2b 3/3 flip at D0005 (same-source under exclude_same_source=False).",
    },
}


class TierEE3Error(probe.TierEProbeError):
    """Deterministic refusal for E3 closed-loop config, budget, leakage, or protocol violations."""


def _require(condition: bool, code: str, detail: str | None = None) -> None:
    if not condition:
        raise TierEE3Error(code, detail)


def normalize_termination_category(reason: str | None, *, executed: bool = True) -> str:
    """Map raw episode termination_reason into the standardized E3 full-denominator category."""
    if not executed:
        return "NOT_RUN"
    if reason == "ALL_ITEMS_PLACED":
        return "COMPLETED"
    if reason == "STOP_NO_PHYSICAL_CANDIDATE":
        return "EMPTY_POOL"
    if reason == "PREDICTED_STATIC_INSTABILITY":
        return "PREDICTED_STATIC_INSTABILITY"
    if reason == "STABILITY_UNASSESSABLE":
        return "UNASSESSABLE"
    if reason == "STABILITY_MONITOR_ERROR":
        return "ERROR"
    return "TECHNICAL_FAILURE"


def validate_e3_config(config: dict[str, Any]) -> dict[str, Any]:
    """Validate parameterized Tier-E Stage E3 closed-loop config and enforce Redlines R1-R4."""
    _require(isinstance(config, dict), "INVALID_E3_CONFIG_TYPE")
    cfg = copy.deepcopy(config)
    _require(cfg.get("experiment_tier") in ("tier_e", "tier_p"), "INVALID_EXPERIMENT_TIER")
    _require(cfg.get("max_retries") == 0, "IMPLICIT_RETRY_FORBIDDEN")
    _require(cfg.get("redact_credentials") is True, "CREDENTIAL_REDACTION_REQUIRED")
    _require(cfg.get("stability_monitor_enabled") is True, "POST_SELECTION_STABILITY_REQUIRED")
    _require(
        cfg.get("post_selection_stability_algorithm") == "pct_contact_network_v2",
        "ONLY_BALANCE_ADAPTER_V2_AUTHORIZED",
    )

    max_sends = cfg.get("max_sends")
    _require(type(max_sends) is int and max_sends >= 0, "INVALID_MAX_SENDS")
    if cfg["experiment_tier"] == "tier_e":
        _require(max_sends <= TIER_E_HARD_BUDGET_CEILING, "TIER_E_BUDGET_EXCEEDS_60_CALLS")

    dry_run = cfg.get("dry_run")
    allow_network = cfg.get("allow_network")
    _require(type(dry_run) is bool, "INVALID_DRY_RUN_FLAG")
    _require(type(allow_network) is bool, "INVALID_ALLOW_NETWORK_FLAG")
    if dry_run and allow_network:
        raise TierEE3Error("DRY_RUN_FORBIDS_NETWORK")

    _require(cfg.get("model") == probe.DEFAULT_MODEL, "UNSUPPORTED_E3_MODEL", str(cfg.get("model")))
    _require(
        cfg.get("display_order_seed") == probe.DEFAULT_DISPLAY_ORDER_SEED,
        "UNSUPPORTED_E3_DISPLAY_SEED",
        str(cfg.get("display_order_seed")),
    )

    task_ids = cfg.get("task_ids")
    _require(
        isinstance(task_ids, list)
        and len(task_ids) >= 1
        and all(isinstance(t, str) and bool(t.strip()) for t in task_ids),
        "INVALID_TASK_IDS",
    )
    _require(len(set(task_ids)) == len(task_ids), "DUPLICATE_TASK_IDS")

    methods = cfg.get("methods")
    _require(
        isinstance(methods, list)
        and len(methods) >= 1
        and all(m in SUPPORTED_METHODS for m in methods),
        "INVALID_E3_METHODS",
    )
    _require(len(set(methods)) == len(methods), "DUPLICATE_E3_METHODS")

    _require(type(cfg.get("exclude_same_source")) is bool, "INVALID_EXCLUDE_SAME_SOURCE")
    repeats = cfg.get("repeats", 1)
    prefix_starts = cfg.get("prefix_starts", [])
    _require(type(repeats) is int and repeats >= 1, "INVALID_REPEATS")
    _require(
        isinstance(prefix_starts, list)
        and all(isinstance(p, str) and p in PREFIX_TASKS for p in prefix_starts)
        and len(set(prefix_starts)) == len(prefix_starts),
        "INVALID_SAVED_PREFIX_STARTS",
    )
    if prefix_starts:
        _require(task_ids == [PREFIX_TASKS[p][0] for p in prefix_starts], "PREFIX_TASK_MATRIX_MISMATCH")
        _require(max_sends <= TIER_E_HARD_BUDGET_CEILING, "TIER_E_BUDGET_EXCEEDS_60_CALLS")
        _require(cfg.get("shared_continuation", "M0_F0_N") in ("M0_F0_N", GATED_F1_METHOD),
                 "INVALID_SHARED_CONTINUATION")
        _require("baseline_3" not in prefix_starts or not cfg["exclude_same_source"],
                 "BASELINE_3_REQUIRES_EXPLICIT_SAME_SOURCE_EXPLORATION")
    _require(cfg.get("library_scope") in ("full_tier_e", "fs_only", "opening_only"), "INVALID_LIBRARY_SCOPE")
    _require(cfg.get("retrieval_preset") in mem.PRESET_CONFIGS, "UNKNOWN_RETRIEVAL_PRESET")

    # Validate nested retrieval config (strictly offline, 0 network calls)
    mem.make_retrieval_config(
        cfg["retrieval_preset"],
        exclude_same_source=cfg["exclude_same_source"],
        library_scope=cfg["library_scope"],
    )

    dry_sel = cfg.get("dry_run_local_selector", "local_geometry_test_double")
    _require(dry_sel in runtime_mod.METHODS, "INVALID_DRY_RUN_LOCAL_SELECTOR")

    return cfg


def make_e3_config(
    *,
    dry_run: bool = True,
    allow_network: bool = False,
    task_ids: list[str] | tuple[str, ...] = DEFAULT_E3_TASK_IDS,
    methods: list[str] | tuple[str, ...] = E3_METHODS_ORDER,
    max_sends: int = 60,
    max_retries: int = 0,
    exclude_same_source: bool = True,
    library_scope: str = "full_tier_e",
    retrieval_preset: str = "G2_gated_compact_full",
    dataset_rel: str = DEFAULT_DATASET_REL,
    dry_run_local_selector: str = "local_geometry_test_double",
    redact_credentials: bool = True,
    **overrides: Any,
) -> dict[str, Any]:
    """Construct and validate a parameterized Tier-E Stage E3 closed-loop configuration."""
    cfg: dict[str, Any] = {
        "version": E3_MODULE_VERSION,
        "experiment_tier": "tier_e",
        "experiment_kind": "whole_order_closed_loop_ablation",
        "exposure_disclosure": "EXPOSED_EXPLORATION",
        "dataset_rel": dataset_rel,
        "task_ids": list(task_ids),
        "methods": list(methods),
        "public_feature_profile": "public_2d_floor_v1",
        "added_public_feature_keys": sorted(probe.PUBLIC_2D_FLOOR_FEATURE_KEYS),
        "retrieval_preset": retrieval_preset,
        "exclude_same_source": exclude_same_source,
        "library_scope": library_scope,
        "dry_run": dry_run,
        "allow_network": allow_network,
        "dry_run_local_selector": dry_run_local_selector,
        "model": probe.DEFAULT_MODEL,
        "endpoint": probe.DEFAULT_ENDPOINT,
        "api_key_env": probe.DEFAULT_API_KEY_ENV,
        "timeout_s": probe.DEFAULT_TIMEOUT_S,
        "max_retries": max_retries,
        "max_sends": max_sends,
        "hard_budget_ceiling": TIER_E_HARD_BUDGET_CEILING,
        "redact_credentials": redact_credentials,
        "max_request_bytes": probe.DEFAULT_MAX_REQUEST_BYTES,
        "response_max_bytes": probe.DEFAULT_RESPONSE_MAX_BYTES,
        "probability_tolerance": probe.DEFAULT_PROBABILITY_TOLERANCE,
        "probability_sum_validation": probe.DEFAULT_PROBABILITY_SUM_VALIDATION,
        "display_order_seed": probe.DEFAULT_DISPLAY_ORDER_SEED,
        "buffer_capacity": 3,
        "per_object_top_k": 16,
        "joint_candidates_max": 48,
        "stability_monitor_enabled": True,
        "post_selection_stability_algorithm": "pct_contact_network_v2",
        "stop_condition": (
            "Each episode runs to natural termination (ALL_ITEMS_PLACED / STOP_NO_PHYSICAL_CANDIDATE / "
            "PREDICTED_STATIC_INSTABILITY / STABILITY_UNASSESSABLE / STABILITY_MONITOR_ERROR). "
            "Batch stops immediately on any HTTP/timeout/parse/unknown_send/transport failure or "
            "when cumulative sends reach max_sends <= 60; max_retries=0; persisted raw/ steps are skipped."
        ),
    }
    cfg.update(overrides)
    return validate_e3_config(cfg)


def build_live_e3_transport(
    config: dict[str, Any],
    *,
    api_key_file: Path | str | None = None,
    capture_http_error_body: bool = False,
) -> JevTransport:
    """Build a credential-redacting JevTransport; strictly refused unless live network is authorized."""
    cfg = validate_e3_config(config)
    _require(not cfg["dry_run"] and cfg["allow_network"], "LIVE_TRANSPORT_NOT_AUTHORIZED")
    remote_cfg = remote_mod.load_remote_config(
        data_identity="0" * 64,
        task_digest="0" * 64,
        method="jev_no_memory",
        enabled=False,
    )
    remote_cfg["model"] = cfg["model"]
    remote_cfg["endpoint"] = cfg["endpoint"]
    remote_cfg["api_key_env"] = cfg["api_key_env"]
    remote_cfg["timeout_s"] = cfg["timeout_s"]
    remote_cfg["max_retries"] = 0
    remote_cfg["max_request_bytes"] = cfg["max_request_bytes"]
    remote_cfg["response_max_bytes"] = cfg["response_max_bytes"]
    return JevTransport(
        remote_cfg,
        api_key_file=api_key_file,
        redact_response_credentials=True,
        capture_http_error_body=capture_http_error_body,
    )


def load_e3_dataset_bundle(repo_root: Path, config: dict[str, Any]) -> dict[str, Any]:
    """Load the official frozen packaging dataset and resolve source-group provenance tags."""
    repo_root = Path(repo_root).resolve()
    dataset_root = (repo_root / config["dataset_rel"]).resolve()
    ds = runtime_mod.load_runtime_dataset(dataset_root)
    source_manifest = json.loads((dataset_root / "source_manifest.json").read_text(encoding="utf-8"))
    split_manifest = json.loads((dataset_root / "split_manifest.json").read_text(encoding="utf-8"))

    sg_by_key = {s["source_key"]: s["source_group_id"] for s in source_manifest["sources"]}
    split_by_sg = {g["source_group_id"]: g["partition"] for g in split_manifest["groups"]}

    tasks_by_id = {t["task_id"]: t for t in ds["tasks"]}
    selected_tasks: list[dict[str, Any]] = []
    task_metadata: dict[str, dict[str, Any]] = {}
    for tid in config["task_ids"]:
        _require(tid in tasks_by_id, "UNKNOWN_E3_TASK_ID", tid)
        task = tasks_by_id[tid]
        sk = task["source_order_key"]
        sg_id = sg_by_key.get(sk, "")
        source_tags = sorted({t for t in (sk, f"SG_{sk}", sg_id) if t})
        selected_tasks.append(task)
        task_metadata[tid] = {
            "task_id": tid,
            "task_digest": digest(task),
            "source_order_key": sk,
            "source_group_id": sg_id,
            "split_partition": split_by_sg.get(sg_id, "UNKNOWN"),
            "exposed_training_only": bool(source_manifest.get("exposed_training_only", True)),
            "exposure_disclosure": "EXPOSED_EXPLORATION",
            "mode": task["mode"],
            "layer": task["layer"],
            "feasibility_status": task["feasibility_status"],
            "planned_items": len(task["items"]),
            "nonstackable_items": sum(1 for it in task["items"] if not it["stackable"]),
            "planned_volume_mm3": sum(math.prod(it["dimensions_mm"].values()) for it in task["items"]),
            "planned_mass_kg": round(sum(float(it["mass_kg"]) for it in task["items"]), 6),
            "container": copy.deepcopy(task["container"]),
            "source_tags": source_tags,
            # Exact mathematical worst-case single-episode API calls = planned_items (if 100% placed, 0 singletons)
            "theoretical_max_choice_calls_per_episode": len(task["items"]),
            "empirical_reference": copy.deepcopy(TASK_EMPIRICAL_CHOICE_REF.get(tid)),
        }

    return {
        "dataset_root": dataset_root,
        "data_identity": ds["data_identity"],
        "manifest": ds["manifest"],
        "source_manifest": source_manifest,
        "selected_tasks": selected_tasks,
        "task_metadata": task_metadata,
    }


def _card_source_tags(card: dict[str, Any]) -> set[str]:
    prov = card.get("private_provenance", {})
    return {
        prov.get("source_group", ""),
        prov.get("source_component", ""),
        prov.get("original_order", ""),
    } - {""}


def load_saved_prefix(repo_root, name, task, runtime_config):
    """Bind a new v2 suffix to an original C1 DECISION_READY stage and its exact public pool."""
    task_id, ordinal, stage_name = PREFIX_TASKS[name]
    relative_root = Path(
        "semantic_pallet_planner/outputs/JEV_JM1_B2_FREEZE_CLOSURE_20261112_01/materials/future_runs"
    ) / name
    relative_stage = relative_root / "stages" / stage_name
    stage_bytes = (repo_root / relative_stage).read_bytes()
    stage = json.loads(stage_bytes)
    activation = json.loads((repo_root / relative_root / "activation.json").read_bytes())
    historical = stage["checkpoint"]
    validate_schema("jm_v13_journal", stage)
    validate_schema("checkpoint_v13", historical)
    for record in (activation, stage, historical):
        _require(record["record_digest"] == digest({k: v for k, v in record.items() if k != "record_digest"}),
                 "C1_ARCHIVED_SEAL_CHANGED", name)
    parent = activation["execution"]
    _require(
        stage["execution_digest"] == digest(parent)
        and historical["config_digest"] == digest(parent["config"])
        and historical["task_digest"] == digest(task)
        and parent["task"] == task and task["task_id"] == task_id and task["partition"] == "train"
        and historical["runtime_identity"] == parent["config"]["runtime_identity"]
        and parent["config"]["runtime_identity"]["data_identity"] == runtime_config["runtime_identity"]["data_identity"],
        "C1_PREFIX_PARENT_CHANGED", name,
    )
    event = historical["pending_event"]
    state = historical["state"]
    _require(
        historical["phase"] == "DECISION_READY" and historical["reason"] is None
        and event is not None and historical["decision"] == ordinal
        and event["decision_id"] == f"{parent['job_id']}_D{ordinal:04d}"
        and event["before"] == event["after"] == state and event["selection"] is None
        and event["monitor"] is None and event["route"] == "CHOICE_REQUIRED"
        and historical["cursor"] == state["arrival_count"] and not episode_mod.can_wait(state),
        "C1_PREFIX_NOT_DECISION_READY", name,
    )
    _, _, bundle, context = episode_mod.decision_inputs(state, task, runtime_config, "PREFIX_CHECK", "PREFIX_CHECK_D0000")
    _require(
        bundle.data["physical_candidates"] == event["bundle"]["physical_candidates"]
        and bundle.data["selectable_candidates"] == event["bundle"]["selectable_candidates"]
        and context.data["display_mapping"] == event["context"]["display_mapping"]
        and canonical(context.data["request_body"]) == canonical(event["context"]["request_body"]),
        "C1_START_POOL_OR_PUBLIC_REQUEST_CHANGED", name,
    )
    public_receipt = (
        repo_root / "semantic_pallet_planner/outputs/JEV_JM1_C1_REAL_BASELINES_20261112_01/public"
        / name / f"D{ordinal:04d}" / "public.json"
    )
    public_doc = json.loads(public_receipt.read_bytes())
    original = public_doc["original"]
    _require(public_doc["decision_id"] == event["decision_id"]
             and context.data["display_mapping"][original["label"]]["candidate_id"] == original["candidate_id"],
             "C1_ORIGINAL_ACTION_CHANGED", name)
    geom = _compute_geometry_metrics(state, task)
    return {
        "version": PREFIX_PROTOCOL,
        "task_digest": digest(task),
        "config_digest": digest(runtime_config),
        "state": state,
        "cursor": historical["cursor"],
        "evidence": {
            "baseline": name,
            "historical_decision_id": event["decision_id"],
            "historical_algorithm": parent["config"]["stability_monitor"]["algorithm"],
            "stage": relative_stage.as_posix(),
            "stage_sha256": hashlib.sha256(stage_bytes).hexdigest(),
            "state_digest": digest(state),
            "candidate_count": len(bundle.data["selectable_candidates"]),
            "pool_digest": bundle.data["selectable_digest"],
            "display_mapping_digest": digest(context.data["display_mapping"]),
            "f0_request_digest": digest(context.data["request_body"]),
            "historical_original_candidate_id": original["candidate_id"],
            "prefix_placed_items": geom["placed_items"],
            "prefix_placed_volume_mm3": geom["placed_volume_mm3"],
            "prefix_placed_mass_kg": geom["placed_mass_kg"],
            "max_choice_sends_per_repeat_method": len(task["items"]) - geom["placed_items"],
        },
    }


def saved_prefix_checkpoint(binding, task, config, job_id):
    """Open a fresh suffix at the imported state. Historical v3 events stay in their archive."""
    _require(
        binding["task_digest"] == digest(task) and binding["config_digest"] == digest(config)
        and config["version"] == remote_mod.VERSION
        and config["stability_monitor"]["algorithm"] == "pct_contact_network_v2"
        and digest(binding["state"]) == binding["evidence"]["state_digest"]
        and binding["cursor"] == binding["state"]["arrival_count"],
        "E3B_PREFIX_BINDING_CHANGED",
    )
    return seal_checkpoint({
        "version": "jev_checkpoint_v6", "job_id": job_id, "method": "jev_no_memory",
        "task_digest": binding["task_digest"], "config_digest": binding["config_digest"],
        "state": copy.deepcopy(binding["state"]), "cursor": binding["cursor"],
        "decision": 0, "events": [], "reason": None, "phase": "READY",
        "pending_event": None, "runtime_identity": copy.deepcopy(config["runtime_identity"]),
    })


class _SharedBudgetState:
    """Tracks cumulative sends & early-stop flag across all episodes in a single E3 run."""

    def __init__(self, *, max_sends: int, existing_slot_ids: set[str]) -> None:
        self.max_sends = max_sends
        self.existing_slot_ids = set(existing_slot_ids)
        self.attempted_sends = len(self.existing_slot_ids)
        self.new_sends_this_run = 0
        self.reused_steps_count = 0
        self.batch_stopped_early = False
        self.batch_stop_reason: str | None = None


class TierEE3Selector:
    """Episode selector adapter for M0_F0_N / M1_F1_N / M2_F1_GatedE inside episode.run_episode.

    Never mutates the DecisionContext provided by episode.run_episode; builds and audits the exact
    method-specific request body on clean copies, enforces zero-leakage and F1-vs-F0 structural
    equivalence, runs two-stage gated retrieval for M2_F1_GatedE, manages desensitized raw/
    persistence + resume-skip + shared budget ceiling + max_retries=0, and returns a schema-valid
    jev_selection_result_v6 SelectionResult.
    """

    def __init__(
        self,
        *,
        job_id: str,
        task_meta: dict[str, Any],
        method_id: str,
        config: dict[str, Any],
        library: dict[str, Any],
        retrieval_cfg: dict[str, Any],
        raw_dir: Path,
        budget: _SharedBudgetState,
        transport: Any | None = None,
        shared_continuation: str | None = None,
    ) -> None:
        _require(method_id in SUPPORTED_METHODS, "INVALID_E3_METHODS", method_id)
        self.job_id = job_id
        self.task_meta = task_meta
        self.method_id = method_id
        self.config = config
        self.library = library
        self.retrieval_cfg = retrieval_cfg
        self.card_by_id = {c["card_id"]: c for c in library["cards"]}
        self.raw_dir = raw_dir
        self.budget = budget
        self.transport = transport
        self.shared_continuation = shared_continuation
        self.step_audits: dict[str, dict[str, Any]] = {}

    def effective_method(self, decision_id: str) -> str:
        if self.shared_continuation is not None and decision_id != f"{self.job_id}_D0000":
            return self.shared_continuation
        return self.method_id

    def restore_audits(self, checkpoint):
        """Recover bookkeeping from already-saved responses before resuming the episode."""
        events = list(checkpoint["events"])
        if checkpoint["pending_event"] is not None:
            events.append(checkpoint["pending_event"])
        for event in events:
            selection = event.get("selection")
            if event.get("route") != "CHOICE_REQUIRED" or selection is None:
                continue
            did = event["decision_id"]
            has_response = (self.raw_dir / f"{did}.response.json").is_file()
            budget_stop = selection["status"] == "budget_exhausted" and (
                self.budget.attempted_sends >= self.budget.max_sends
            )
            _require(has_response or budget_stop, "E3B_CHECKPOINT_RESPONSE_MISSING", did)
            restored = self.select(DecisionContext.from_dict(event["context"]), decision_id=did)
            _require(
                (restored.data["status"], restored.data["selected_candidate_id"])
                == (selection["status"], selection["selected_candidate_id"]),
                "E3B_CHECKPOINT_RESPONSE_CHANGED", did,
            )

    def _build_and_audit_choice_request(
        self,
        context: Any,
        *,
        decision_id: str,
    ) -> dict[str, Any]:
        val = context.data
        _require(val["route"] == "CHOICE_REQUIRED", "SELECTOR_CALLED_ON_NON_CHOICE_ROUTE", decision_id)
        model_state = copy.deepcopy(val["model_state"])
        f0_criteria = copy.deepcopy(val["criteria"])
        f0_body = copy.deepcopy(val["request_body"])
        method = self.effective_method(decision_id)
        _require(model_state.get("memories") == [], "CONTEXT_MEMORIES_NOT_EMPTY", decision_id)

        retrieval_audit: dict[str, Any] | None = None
        injected_entries: list[dict[str, Any]] = []
        is_cross_source_hit: bool | None = None
        nonhit_byte_equal_to_f1_n: bool | None = None
        nonhit_byte_equal_to_f0_n: bool | None = None

        if method in MEMORY_METHODS:
            q_online = mem.query_from_online_public(
                model_state,
                f0_criteria,
                route="CHOICE_REQUIRED",
                enable_fs_geometry=True,
            )
            injected_entries, retrieval_audit = mem.retrieve_experience(
                q_online,
                self.library,
                self.retrieval_cfg,
                excluded_sources=self.task_meta["source_tags"],
            )
            if retrieval_audit["selected_card_ids"]:
                top_card = self.card_by_id[retrieval_audit["selected_card_ids"][0]]
                is_cross_source_hit = not bool(set(self.task_meta["source_tags"]) & _card_source_tags(top_card))

        use_f1 = method in ("M1_F1_N", "M2_F1_GatedE") or (
            method == GATED_F1_METHOD and bool(injected_entries)
        )
        criteria = (
            probe.enrich_public_criteria_with_2d_floor_features(model_state, f0_criteria)
            if use_f1 else f0_criteria
        )
        request_body = mem.inject_into_public_request_state(
            model_state,
            criteria,
            route="CHOICE_REQUIRED",
            model=self.config["model"],
            injected_entries=injected_entries,
            max_request_bytes=self.config["max_request_bytes"],
        )
        _require(request_body is not None, "UNEXPECTED_NONE_REQUEST_BODY", decision_id)

        if method == "M0_F0_N":
            _require(canonical(request_body) == canonical(f0_body), "M0_REQUEST_DIFFERS_FROM_CONTEXT_F0", decision_id)
            ref_no_mem_body = f0_body
            base_f0 = None
        elif method == "M1_F1_N":
            ref_no_mem_body = request_body
            base_f0 = f0_body
        elif method == GATED_F1_METHOD and not injected_entries:
            ref_no_mem_body = f0_body
            base_f0 = None
            nonhit_byte_equal_to_f0_n = canonical(request_body) == canonical(f0_body)
            _require(nonhit_byte_equal_to_f0_n, "M3_NONHIT_REQUEST_NOT_BYTE_EQUAL_TO_M0", decision_id)
        else:
            ref_no_mem_body = mem.inject_into_public_request_state(
                model_state,
                criteria,
                route="CHOICE_REQUIRED",
                model=self.config["model"],
                injected_entries=[],
                max_request_bytes=self.config["max_request_bytes"],
            )
            _require(ref_no_mem_body is not None, "UNEXPECTED_NONE_REF_BODY", decision_id)
            base_f0 = f0_body
            if method == "M2_F1_GatedE" and not retrieval_audit["injection_nonempty"]:
                nonhit_byte_equal_to_f1_n = canonical(request_body) == canonical(ref_no_mem_body)
                _require(
                    nonhit_byte_equal_to_f1_n,
                    "M2_NONHIT_REQUEST_NOT_BYTE_EQUAL_TO_M1",
                    decision_id,
                )

        leakage_audit = probe.audit_request_body_zero_leakage(
            request_body,
            expected_criteria_labels=list(criteria.keys()),
            reference_no_memory_body=ref_no_mem_body,
            base_f0_body=base_f0,
            max_request_bytes=self.config["max_request_bytes"],
        )

        f1_summary: dict[str, Any] | None = None
        if use_f1:
            floor_rows = [r for r in criteria.values() if r["pose"]["z_base_mm"] == 0]
            nonfloor_rows = [r for r in criteria.values() if r["pose"]["z_base_mm"] > 0]
            f1_summary = {
                "floor_candidate_count": len(floor_rows),
                "nonfloor_candidate_count": len(nonfloor_rows),
                "nonfloor_all_fit_null": all(
                    r["features"]["visible_buffer_floor_fit_count"] is None for r in nonfloor_rows
                ),
            }

        return {
            "request_body": request_body,
            "leakage_audit": leakage_audit,
            "retrieval_audit": retrieval_audit,
            "injected_entries": injected_entries,
            "is_cross_source_hit": is_cross_source_hit,
            "nonhit_byte_equal_to_f1_n": nonhit_byte_equal_to_f1_n,
            "nonhit_byte_equal_to_f0_n": nonhit_byte_equal_to_f0_n,
            "f1_feature_summary": f1_summary,
        }

    def select(self, context: Any, *, decision_id: str) -> selector_mod.SelectionResult:
        pack = self._build_and_audit_choice_request(context, decision_id=decision_id)
        req_sha = pack["leakage_audit"]["request_body_sha256"]
        req_bytes = pack["leakage_audit"]["request_body_utf8_bytes"]

        # 1. Strictly offline 0-call dry-run mode: advance with deterministic local test double
        if self.config["dry_run"]:
            local_method = self.config["dry_run_local_selector"]
            if local_method == "local_geometry_test_double":
                chosen_label = selector_mod.baseline_label(context, "shared_geometry")
            else:
                chosen_label = min(context.data["criteria"])
            self.step_audits[decision_id] = {
                "slot_id": decision_id,
                "execution_mode": "DRY_RUN_LOCAL_DOUBLE",
                "reused_existing_raw": False,
                "new_send_this_run": False,
                "api_call_attempted": False,
                "request_body_sha256": req_sha,
                "request_body_utf8_bytes": req_bytes,
                "leakage_audit": pack["leakage_audit"],
                "retrieval_audit": pack["retrieval_audit"],
                "is_cross_source_hit": pack["is_cross_source_hit"],
                "nonhit_byte_equal_to_f1_n": pack["nonhit_byte_equal_to_f1_n"],
                "nonhit_byte_equal_to_f0_n": pack["nonhit_byte_equal_to_f0_n"],
                "f1_feature_summary": pack["f1_feature_summary"],
                "parse_status": "selected",
                "transport_status": "DRY_RUN_LOCAL_DOUBLE",
                "http_status": None,
                "latency_s": 0.0,
                "network_attempted": False,
                "served_model": None,
                "usage": None,
                "selected_display_id": chosen_label,
                "selected_candidate_id": context.data["display_mapping"][chosen_label]["candidate_id"],
                "error": None,
            }
            return selector_mod.result(context, status="selected", source="test_double", label=chosen_label)

        # 2. Mock or authorized live transport mode
        slot_id = decision_id
        req_path = self.raw_dir / f"{slot_id}.request.json"
        resp_path = self.raw_dir / f"{slot_id}.response.json"
        transport_origin = getattr(self.transport, "origin", "test_double")
        selection_source = "jev" if transport_origin == "jev" else "test_double"

        # A request reservation without a response can straddle a process interruption.
        # It already occupies its budget slot. Record the unknown outcome without a resend.
        if req_path.exists() and not resp_path.exists():
            reservation = json.loads(req_path.read_bytes())
            _require(reservation["slot_id"] == slot_id and reservation["request_body_sha256"] == req_sha,
                     "SAVED_STEP_REQUEST_CHANGED", slot_id)
            probe._atomic_write_json(resp_path, {
                "slot_id": slot_id, "job_id": self.job_id, "task_id": self.task_meta["task_id"],
                "method_id": self.method_id, "decision_id": decision_id,
                "recorded_at_utc": datetime.now(timezone.utc).isoformat(),
                "request_body_sha256": req_sha, "transport_origin": transport_origin,
                "transport_status": "UNKNOWN_IN_FLIGHT", "parse_status": "unknown_in_flight",
                "network_attempted": None, "error_stage": "interrupted_after_reservation",
                "error": "UNRESOLVED_REQUEST_RESERVATION",
            })

        # 2a. Resume: skip already-persisted step without resending (max_retries == 0)
        if resp_path.exists():
            saved_resp = json.loads(resp_path.read_text(encoding="utf-8"))
            _require(saved_resp.get("slot_id") == slot_id, "SAVED_STEP_SLOT_ID_MISMATCH", slot_id)
            _require(
                saved_resp.get("request_body_sha256") == req_sha,
                "SAVED_STEP_REQUEST_CHANGED",
                slot_id,
            )
            self.budget.reused_steps_count += 1
            saved_source = "jev" if saved_resp.get("transport_origin") == "jev" else "test_double"
            sel_status = saved_resp["parse_status"]
            if sel_status == "transport_exception":
                sel_status = "unknown_in_flight"
            attempt_dict = {
                "attempt_id": slot_id,
                "transport": {
                    "raw_sha256": saved_resp.get("raw_response_sha256"),
                    "latency_s": saved_resp.get("latency_s"),
                    "network_attempted": saved_resp.get("network_attempted"),
                    "error_stage": saved_resp.get("error_stage"),
                },
            }
            self.step_audits[decision_id] = {
                "slot_id": slot_id,
                "execution_mode": "REUSED_EXISTING_RAW",
                "reused_existing_raw": True,
                "new_send_this_run": False,
                "api_call_attempted": True,
                "request_body_sha256": req_sha,
                "request_body_utf8_bytes": req_bytes,
                "leakage_audit": pack["leakage_audit"],
                "retrieval_audit": pack["retrieval_audit"],
                "is_cross_source_hit": pack["is_cross_source_hit"],
                "nonhit_byte_equal_to_f1_n": pack["nonhit_byte_equal_to_f1_n"],
                "nonhit_byte_equal_to_f0_n": pack["nonhit_byte_equal_to_f0_n"],
                "f1_feature_summary": pack["f1_feature_summary"],
                "parse_status": saved_resp["parse_status"],
                "transport_status": saved_resp.get("transport_status"),
                "http_status": saved_resp.get("http_status"),
                "latency_s": saved_resp.get("latency_s"),
                "network_attempted": saved_resp.get("network_attempted"),
                "served_model": saved_resp.get("served_model"),
                "usage": saved_resp.get("usage"),
                "selected_display_id": saved_resp.get("selected_display_id"),
                "selected_candidate_id": saved_resp.get("selected_candidate_id"),
                "error": saved_resp.get("error"),
            }
            if sel_status == "selected":
                return selector_mod.result(
                    context,
                    status="selected",
                    source=saved_source,
                    label=saved_resp["selected_display_id"],
                    attempt=attempt_dict,
                    payload=saved_resp.get("raw_response_json"),
                )
            # Persisted failed step is NEVER retried (max_retries=0): stop batch immediately
            self.budget.batch_stopped_early = True
            self.budget.batch_stop_reason = f"STOPPED_ON_PERSISTED_{sel_status.upper()}:{saved_resp.get('error')}"
            return selector_mod.result(
                context,
                status=sel_status,
                source=saved_source,
                attempt=attempt_dict,
                error=str(saved_resp.get("error") or sel_status),
            )

        # 2b. Enforce hard shared budget cap before sending anything new
        if self.budget.attempted_sends >= self.budget.max_sends:
            self.budget.batch_stopped_early = True
            self.budget.batch_stop_reason = "BUDGET_CEILING_REACHED"
            self.step_audits[decision_id] = {
                "slot_id": slot_id,
                "execution_mode": "BUDGET_EXHAUSTED",
                "reused_existing_raw": False,
                "new_send_this_run": False,
                "api_call_attempted": False,
                "request_body_sha256": req_sha,
                "request_body_utf8_bytes": req_bytes,
                "leakage_audit": pack["leakage_audit"],
                "retrieval_audit": pack["retrieval_audit"],
                "is_cross_source_hit": pack["is_cross_source_hit"],
                "nonhit_byte_equal_to_f1_n": pack["nonhit_byte_equal_to_f1_n"],
                "nonhit_byte_equal_to_f0_n": pack["nonhit_byte_equal_to_f0_n"],
                "f1_feature_summary": pack["f1_feature_summary"],
                "parse_status": "budget_exhausted",
                "transport_status": "NOT_SENT_BUDGET_REACHED",
                "http_status": None,
                "latency_s": None,
                "network_attempted": False,
                "served_model": None,
                "usage": None,
                "selected_display_id": None,
                "selected_candidate_id": None,
                "error": "BUDGET_CEILING_REACHED",
            }
            return selector_mod.result(
                context,
                status="budget_exhausted",
                source=selection_source,
                error="BUDGET_CEILING_REACHED",
            )

        # 2c. Persist desensitized request BEFORE sending
        _require(self.transport is not None, "MISSING_TRANSPORT_FOR_LIVE_E3", slot_id)
        raw_req_record = {
            "slot_id": slot_id,
            "job_id": self.job_id,
            "task_id": self.task_meta["task_id"],
            "method_id": self.method_id,
            "effective_method_id": self.effective_method(decision_id),
            "decision_id": decision_id,
            "recorded_at_utc": datetime.now(timezone.utc).isoformat(),
            "request_body_sha256": req_sha,
            "request_body_utf8_bytes": req_bytes,
            "leakage_audit": pack["leakage_audit"],
            "retrieval_audit": pack["retrieval_audit"],
            "is_cross_source_hit": pack["is_cross_source_hit"],
            "request_body": pack["request_body"],
        }
        probe._atomic_write_json(req_path, raw_req_record)

        # 2d. Single send only (max_retries == 0)
        self.budget.attempted_sends += 1
        self.budget.new_sends_this_run += 1
        self.budget.existing_slot_ids.add(slot_id)
        try:
            t_outcome = self.transport.complete(pack["request_body"])
            parsed = probe.parse_choice_transport_outcome(
                t_outcome,
                criteria_labels=list(context.data["criteria"].keys()),
                display_mapping=context.data["display_mapping"],
                model=self.config["model"],
                response_max_bytes=self.config["response_max_bytes"],
                probability_tolerance=self.config["probability_tolerance"],
                probability_sum_validation=self.config["probability_sum_validation"],
            )
        except Exception as exc:
            # Delivery outcome unknown when transport wrapper raises -> record UNKNOWN_SEND conservatively
            parsed = {
                "transport_status": "UNKNOWN_IN_FLIGHT",
                "http_status": None,
                "latency_s": None,
                "network_attempted": None,
                "raw_response_sha256": None,
                "error_stage": "transport_exception",
                "served_model": None,
                "usage": None,
                "selected_display_id": None,
                "selected_candidate_id": None,
                "selected_pick_item_id": None,
                "selected_candidate_digest": None,
                "confidence": None,
                "selected_probability": None,
                "raw_response_json": None,
                "parse_status": "unknown_in_flight",
                "error": f"TRANSPORT_EXCEPTION:{type(exc).__name__}",
            }

        # 2e. Persist desensitized response immediately
        raw_resp_record = {
            "slot_id": slot_id,
            "job_id": self.job_id,
            "task_id": self.task_meta["task_id"],
            "method_id": self.method_id,
            "effective_method_id": self.effective_method(decision_id),
            "decision_id": decision_id,
            "recorded_at_utc": datetime.now(timezone.utc).isoformat(),
            "request_body_sha256": req_sha,
            "transport_origin": transport_origin,
            **parsed,
        }
        probe._atomic_write_json(resp_path, raw_resp_record)

        self.step_audits[decision_id] = {
            "slot_id": slot_id,
            "execution_mode": "SENT_SELECTED" if parsed["parse_status"] == "selected" else "SENT_FAILED",
            "reused_existing_raw": False,
            "new_send_this_run": True,
            "api_call_attempted": True,
            "request_body_sha256": req_sha,
            "request_body_utf8_bytes": req_bytes,
            "leakage_audit": pack["leakage_audit"],
            "retrieval_audit": pack["retrieval_audit"],
            "is_cross_source_hit": pack["is_cross_source_hit"],
            "nonhit_byte_equal_to_f1_n": pack["nonhit_byte_equal_to_f1_n"],
            "nonhit_byte_equal_to_f0_n": pack["nonhit_byte_equal_to_f0_n"],
            "f1_feature_summary": pack["f1_feature_summary"],
            "parse_status": parsed["parse_status"],
            "transport_status": parsed["transport_status"],
            "http_status": parsed.get("http_status"),
            "latency_s": parsed.get("latency_s"),
            "network_attempted": parsed.get("network_attempted"),
            "served_model": parsed.get("served_model"),
            "usage": parsed.get("usage"),
            "selected_display_id": parsed.get("selected_display_id"),
            "selected_candidate_id": parsed.get("selected_candidate_id"),
            "error": parsed.get("error"),
        }

        attempt_dict = {
            "attempt_id": slot_id,
            "transport": {
                "raw_sha256": parsed.get("raw_response_sha256"),
                "latency_s": parsed.get("latency_s"),
                "network_attempted": parsed.get("network_attempted"),
                "error_stage": parsed.get("error_stage"),
            },
        }
        if parsed["parse_status"] == "selected":
            return selector_mod.result(
                context,
                status="selected",
                source=selection_source,
                label=parsed["selected_display_id"],
                attempt=attempt_dict,
                payload=parsed.get("raw_response_json"),
            )

        sel_status = (
            parsed["parse_status"]
            if parsed["parse_status"] in ("provider_failure", "invalid_response", "unknown_in_flight")
            else "unknown_in_flight"
        )
        self.budget.batch_stopped_early = True
        self.budget.batch_stop_reason = f"STOPPED_ON_{sel_status.upper()}:{parsed.get('error')}"
        return selector_mod.result(
            context,
            status=sel_status,
            source=selection_source,
            attempt=attempt_dict,
            error=str(parsed.get("error") or sel_status),
        )


def _compute_geometry_metrics(state: dict[str, Any], task: dict[str, Any]) -> dict[str, Any]:
    placed = state["placed_items"]
    container = state["container"]
    c_vol = float(container["length_mm"] * container["width_mm"] * container["max_height_mm"])
    placed_vol = float(sum(math.prod(o["oriented_size_mm"]) for o in placed))
    planned_vol = float(sum(math.prod(o["dimensions_mm"].values()) for o in task["items"]))
    placed_mass = float(sum(o["mass_kg"] for o in placed))
    planned_mass = float(sum(o["mass_kg"] for o in task["items"]))
    max_height = float(max((o["pose"]["z_base_mm"] + o["oriented_size_mm"][2] for o in placed), default=0.0))

    if placed and max_height > 0.0:
        min_x = min(o["pose"]["x_mm"] - o["oriented_size_mm"][0] / 2.0 for o in placed)
        max_x = max(o["pose"]["x_mm"] + o["oriented_size_mm"][0] / 2.0 for o in placed)
        min_y = min(o["pose"]["y_mm"] - o["oriented_size_mm"][1] / 2.0 for o in placed)
        max_y = max(o["pose"]["y_mm"] + o["oriented_size_mm"][1] / 2.0 for o in placed)
        env_vol = (max_x - min_x) * (max_y - min_y) * max_height
        env_util: float | None = round(placed_vol / env_vol, 6) if env_vol > 0.0 else None
    else:
        env_util = None

    total = len(task["items"])
    return {
        "planned_items": total,
        "arrived_items": int(state["arrival_count"]),
        "placed_items": len(placed),
        "completed": len(placed) == total,
        "placed_item_ratio": round(len(placed) / total, 6) if total else 0.0,
        "placed_volume_mm3": round(placed_vol, 3),
        "planned_volume_mm3": round(planned_vol, 3),
        "placed_volume_ratio": round(placed_vol / planned_vol, 6) if planned_vol > 0 else 0.0,
        "placed_mass_kg": round(placed_mass, 6),
        "planned_mass_kg": round(planned_mass, 6),
        "placed_mass_ratio": round(placed_mass / planned_mass, 6) if planned_mass > 0 else 0.0,
        "fixed_container_volume_utilization": round(placed_vol / c_vol, 6) if c_vol > 0 else 0.0,
        "max_height_mm": round(max_height, 3),
        "envelope_utilization": env_util,
    }


def _build_episode_record(
    *,
    job_id: str,
    task: dict[str, Any],
    task_meta: dict[str, Any],
    method_id: str,
    episode_out: dict[str, Any],
    selector_obj: TierEE3Selector,
    library: dict[str, Any],
    retrieval_cfg: dict[str, Any],
    config: dict[str, Any],
) -> dict[str, Any]:
    """Assemble full step-level and order-level auditable record from an executed run_episode."""
    events = episode_out["events"]
    final_state = episode_out["final_state"]
    rt_summary = episode_out["summary"]
    reason = episode_out["checkpoint"]["reason"]
    geom = _compute_geometry_metrics(final_state, task)
    active_cards, _ = mem._select_library_cards(library, retrieval_cfg.get("library_scope", "full_tier_e"))
    card_by_id = {c["card_id"]: c for c in library["cards"]}

    decision_events = [e for e in events if e["event"] not in ("WAIT_RECEIVE", "EOS")]
    step_records: list[dict[str, Any]] = []
    gate_outcome_counts: dict[str, int] = {}
    retrieval_nonempty_steps = 0
    injection_nonempty_steps = 0
    real_request_injection_nonempty_steps = 0
    cross_source_injection_steps = 0
    same_source_injection_steps = 0
    singleton_suppressed_steps = 0
    total_input_tokens = 0
    total_output_tokens = 0
    latencies: list[float] = []
    api_calls_attempted = 0
    api_calls_new = 0
    api_calls_reused = 0
    network_calls_recorded = 0
    all_zero_leakage = True
    nonhit_eq_checks: list[bool] = []
    nonhit_f0_eq_checks: list[bool] = []

    for ordinal, ev in enumerate(decision_events):
        did = ev["decision_id"]
        route = ev["route"]
        mon = ev.get("monitor")
        mon_status = mon["status"] if isinstance(mon, dict) else "NOT_RUN"
        mon_reason = (mon.get("result") or {}).get("reason_code") if isinstance(mon, dict) else None
        sel = ev.get("selection") or {}
        ctx = ev.get("context") or {}

        if route == "CHOICE_REQUIRED":
            sa = selector_obj.step_audits.get(did)
            if sa is None:
                _require(ev["event"] == "DECISION_FAILURE", "MISSING_CHOICE_STEP_AUDIT", did)
                all_zero_leakage = False
                step_records.append({
                    "decision_ordinal": ordinal, "decision_id": did, "route": route,
                    "event": ev["event"], "reason": ev["reason"], "api_call_attempted": False,
                    "leakage_audit_passed": False, "monitor_status": mon_status,
                    "committed": False, "error": (ev.get("error") or {}).get("code"),
                })
                continue
            if not sa["leakage_audit"]["passed"]:
                all_zero_leakage = False
            if sa["nonhit_byte_equal_to_f1_n"] is not None:
                nonhit_eq_checks.append(bool(sa["nonhit_byte_equal_to_f1_n"]))
            if sa["nonhit_byte_equal_to_f0_n"] is not None:
                nonhit_f0_eq_checks.append(bool(sa["nonhit_byte_equal_to_f0_n"]))
            if sa["api_call_attempted"]:
                api_calls_attempted += 1
            if sa["new_send_this_run"]:
                api_calls_new += 1
            if sa["reused_existing_raw"]:
                api_calls_reused += 1
            if sa["network_attempted"] is True:
                network_calls_recorded += 1
            if sa.get("latency_s") is not None and sa["api_call_attempted"]:
                latencies.append(float(sa["latency_s"]))
            usage = sa.get("usage")
            if isinstance(usage, dict):
                total_input_tokens += int(usage.get("input_tokens", 0))
                total_output_tokens += int(usage.get("output_tokens", 0))
            ret_aud = sa["retrieval_audit"]
            is_xs = sa["is_cross_source_hit"]
            if ret_aud is not None:
                go = ret_aud["gate_outcome"]
                gate_outcome_counts[go] = gate_outcome_counts.get(go, 0) + 1
                if ret_aud["retrieval_nonempty"]:
                    retrieval_nonempty_steps += 1
                if ret_aud["injection_nonempty"]:
                    injection_nonempty_steps += 1
                    if sel.get("source") == "jev" and sa["network_attempted"] is True:
                        real_request_injection_nonempty_steps += 1
                    if is_xs is True:
                        cross_source_injection_steps += 1
                    elif is_xs is False:
                        same_source_injection_steps += 1
            step_records.append({
                "decision_ordinal": ordinal,
                "decision_id": did,
                "effective_method_id": selector_obj.effective_method(did),
                "route": route,
                "event": ev["event"],
                "reason": ev["reason"],
                "placed_before_count": len(ev["before"]["placed_items"]),
                "candidate_count": len(ctx.get("criteria", {})),
                "execution_mode": sa["execution_mode"],
                "api_call_attempted": sa["api_call_attempted"],
                "reused_existing_raw": sa["reused_existing_raw"],
                "network_attempted": sa["network_attempted"],
                "request_body_sha256": sa["request_body_sha256"],
                "request_body_utf8_bytes": sa["request_body_utf8_bytes"],
                "leakage_audit_passed": sa["leakage_audit"]["passed"],
                "nonhit_byte_equal_to_f1_n": sa["nonhit_byte_equal_to_f1_n"],
                "nonhit_byte_equal_to_f0_n": sa["nonhit_byte_equal_to_f0_n"],
                "f1_feature_summary": sa["f1_feature_summary"],
                "library_nonempty": ret_aud["library_nonempty"] if ret_aud else bool(active_cards),
                "retrieval_nonempty": ret_aud["retrieval_nonempty"] if ret_aud else False,
                "injection_nonempty": ret_aud["injection_nonempty"] if ret_aud else False,
                "gate_outcome": ret_aud["gate_outcome"] if ret_aud else "NOT_APPLICABLE_NO_MEMORY",
                "selected_card_ids": ret_aud["selected_card_ids"] if ret_aud else [],
                "is_cross_source_hit": is_xs,
                "selection_status": sel.get("status"),
                "selected_display_id": sel.get("selected_display_id"),
                "selected_candidate_id": sel.get("selected_candidate_id"),
                "served_model": sa.get("served_model"),
                "usage": usage,
                "latency_s": sa.get("latency_s"),
                "monitor_status": mon_status,
                "monitor_reason_code": mon_reason,
                "committed": ev["event"] == "PLACE",
                "error": sa.get("error"),
            })
        else:
            # SINGLETON_BYPASS or STOP_NO_PHYSICAL_CANDIDATE: strictly 0 API calls, 0 injection!
            ret_aud = None
            if selector_obj.effective_method(did) in MEMORY_METHODS and ctx:
                ms_clean = copy.deepcopy(ctx["model_state"])
                ms_clean["memories"] = []
                q_step = mem.query_from_online_public(
                    ms_clean,
                    ctx.get("criteria", {}),
                    route=route,
                    enable_fs_geometry=(route == "SINGLETON_BYPASS"),
                )
                injected_step, ret_aud = mem.retrieve_experience(
                    q_step,
                    library,
                    retrieval_cfg,
                    excluded_sources=task_meta["source_tags"],
                )
                _require(injected_step == [] and ret_aud["injection_nonempty"] is False, "NON_CHOICE_INJECTION_FORBIDDEN", did)
                go = ret_aud["gate_outcome"]
                gate_outcome_counts[go] = gate_outcome_counts.get(go, 0) + 1
                if ret_aud["retrieval_nonempty"]:
                    retrieval_nonempty_steps += 1
                    if route == "SINGLETON_BYPASS":
                        singleton_suppressed_steps += 1
            step_records.append({
                "decision_ordinal": ordinal,
                "decision_id": did,
                "effective_method_id": selector_obj.effective_method(did),
                "route": route,
                "event": ev["event"],
                "reason": ev["reason"],
                "placed_before_count": len(ev["before"]["placed_items"]),
                "candidate_count": len(ctx.get("criteria", {})),
                "execution_mode": route,
                "api_call_attempted": False,
                "reused_existing_raw": False,
                "network_attempted": False,
                "request_body_sha256": None,
                "request_body_utf8_bytes": 0,
                "leakage_audit_passed": True,
                "nonhit_byte_equal_to_f1_n": None,
                "nonhit_byte_equal_to_f0_n": None,
                "f1_feature_summary": None,
                "library_nonempty": ret_aud["library_nonempty"] if ret_aud else bool(active_cards),
                "retrieval_nonempty": ret_aud["retrieval_nonempty"] if ret_aud else False,
                "injection_nonempty": False,
                "gate_outcome": ret_aud["gate_outcome"] if ret_aud else "NOT_APPLICABLE_NO_MEMORY",
                "selected_card_ids": [],
                "is_cross_source_hit": None,
                "selection_status": sel.get("status"),
                "selected_display_id": sel.get("selected_display_id"),
                "selected_candidate_id": sel.get("selected_candidate_id"),
                "served_model": None,
                "usage": None,
                "latency_s": None,
                "monitor_status": mon_status,
                "monitor_reason_code": mon_reason,
                "committed": ev["event"] == "PLACE",
                "error": (ev.get("error") or {}).get("code") if isinstance(ev.get("error"), dict) else None,
            })

    mon_stats = rt_summary["monitor_statistics"]
    # Verify physical_valid directly from runtime summary (evaluate_state)
    physical_valid = bool(rt_summary["physical_valid"])
    _require(physical_valid, "COMMITTED_PHYSICAL_VIOLATION_DETECTED", job_id)

    has_live_calls = (not config["dry_run"]) and (api_calls_attempted > 0) and (
        network_calls_recorded > 0 or any(s["selection_status"] == "unknown_in_flight" for s in step_records)
    )

    return {
        "job_id": job_id,
        "task_id": task["task_id"],
        "source_order_key": task_meta["source_order_key"],
        "source_group_id": task_meta["source_group_id"],
        "exposure_disclosure": task_meta["exposure_disclosure"],
        "feasibility_status": task_meta["feasibility_status"],
        "method_id": method_id,
        "executed": True,
        "execution_status": "DRY_RUN_LOCAL_DOUBLE" if config["dry_run"] else "EXECUTED",
        "termination_reason": reason,
        "termination_category": normalize_termination_category(reason, executed=True),
        **geom,
        "physical_valid": physical_valid,
        "physical_zero_violation_interpretation": rt_summary["physical_zero_violation_interpretation"],
        "stability_algorithm": rt_summary["stability_algorithm"],
        "monitor_statuses": copy.deepcopy(mon_stats["statuses"]),
        "monitor_reason_coverage": copy.deepcopy(mon_stats["reason_coverage"]),
        "first_predicted_instability_progress": copy.deepcopy(mon_stats["first_predicted_instability_progress"]),
        "decision_steps": len(step_records),
        "choice_required_steps": sum(1 for s in step_records if s["route"] == "CHOICE_REQUIRED"),
        "singleton_bypass_steps": sum(1 for s in step_records if s["route"] == "SINGLETON_BYPASS"),
        "stop_empty_pool_steps": sum(1 for s in step_records if s["route"] == "STOP_NO_PHYSICAL_CANDIDATE"),
        "api_calls_attempted": api_calls_attempted,
        "api_calls_new_this_run": api_calls_new,
        "api_calls_reused_from_raw": api_calls_reused,
        "network_calls_recorded": network_calls_recorded,
        "all_steps_zero_leakage_passed": all_zero_leakage,
        "nonhit_byte_equal_to_f1_n_all_passed": all(nonhit_eq_checks) if nonhit_eq_checks else True,
        "nonhit_byte_equal_to_f0_n_all_passed": all(nonhit_f0_eq_checks),
        "nonhit_f0_check_count": len(nonhit_f0_eq_checks),
        "memory_accounting": {
            "library_nonempty": bool(active_cards),
            "active_library_count": len(active_cards),
            "retrieval_nonempty_steps": retrieval_nonempty_steps,
            "injection_nonempty_steps": injection_nonempty_steps,
            "real_request_injection_nonempty_steps": real_request_injection_nonempty_steps,
            "cross_source_injection_steps": cross_source_injection_steps,
            "same_source_injection_steps": same_source_injection_steps,
            "singleton_suppressed_steps": singleton_suppressed_steps,
            "gate_outcome_counts": gate_outcome_counts,
        },
        "total_input_tokens": total_input_tokens if (not config["dry_run"] and api_calls_attempted > 0) else 0,
        "total_output_tokens": total_output_tokens if (not config["dry_run"] and api_calls_attempted > 0) else 0,
        "total_tokens": (total_input_tokens + total_output_tokens) if (not config["dry_run"] and api_calls_attempted > 0) else 0,
        "mean_latency_s": round(sum(latencies) / len(latencies), 4) if latencies else None,
        "model_cost_usd": "UNKNOWN" if has_live_calls else 0,
        "steps": step_records,
    }


def _build_not_run_episode_record(
    *,
    job_id: str,
    task_meta: dict[str, Any],
    method_id: str,
    stop_reason: str,
    active_library_count: int,
) -> dict[str, Any]:
    """Preserve complete planned-order denominator when batch halts early or hits budget ceiling."""
    return {
        "job_id": job_id,
        "task_id": task_meta["task_id"],
        "source_order_key": task_meta["source_order_key"],
        "source_group_id": task_meta["source_group_id"],
        "exposure_disclosure": task_meta["exposure_disclosure"],
        "feasibility_status": task_meta["feasibility_status"],
        "method_id": method_id,
        "executed": False,
        "execution_status": "NOT_RUN_STOPPED_EARLY",
        "termination_reason": stop_reason,
        "termination_category": "NOT_RUN",
        "planned_items": task_meta["planned_items"],
        "arrived_items": 0,
        "placed_items": 0,
        "completed": False,
        "placed_item_ratio": None,
        "placed_volume_mm3": None,
        "planned_volume_mm3": task_meta["planned_volume_mm3"],
        "placed_volume_ratio": None,
        "placed_mass_kg": None,
        "planned_mass_kg": task_meta["planned_mass_kg"],
        "placed_mass_ratio": None,
        "fixed_container_volume_utilization": None,
        "max_height_mm": None,
        "envelope_utilization": None,
        "physical_valid": None,
        "physical_zero_violation_interpretation": "NOT_RUN",
        "stability_algorithm": "pct_contact_network_v2",
        "monitor_statuses": {"DISABLED": 0, "STABLE": 0, "UNSTABLE": 0, "UNASSESSABLE": 0, "ERROR": 0},
        "monitor_reason_coverage": {},
        "first_predicted_instability_progress": None,
        "decision_steps": 0,
        "choice_required_steps": 0,
        "singleton_bypass_steps": 0,
        "stop_empty_pool_steps": 0,
        "api_calls_attempted": 0,
        "api_calls_new_this_run": 0,
        "api_calls_reused_from_raw": 0,
        "network_calls_recorded": 0,
        "all_steps_zero_leakage_passed": True,
        "nonhit_byte_equal_to_f1_n_all_passed": True,
        "nonhit_byte_equal_to_f0_n_all_passed": True,
        "nonhit_f0_check_count": 0,
        "memory_accounting": {
            "library_nonempty": active_library_count > 0,
            "active_library_count": active_library_count,
            "retrieval_nonempty_steps": 0,
            "injection_nonempty_steps": 0,
            "real_request_injection_nonempty_steps": 0,
            "cross_source_injection_steps": 0,
            "same_source_injection_steps": 0,
            "singleton_suppressed_steps": 0,
            "gate_outcome_counts": {},
        },
        "total_input_tokens": 0,
        "total_output_tokens": 0,
        "total_tokens": 0,
        "mean_latency_s": None,
        "model_cost_usd": 0,
        "steps": [],
    }


def analyze_e3_episodes(episodes: list[dict[str, Any]], config: dict[str, Any]) -> dict[str, Any]:
    """Offline full-denominator aggregator for E3 closed-loop episode records."""
    by_method: dict[str, dict[str, Any]] = {}
    for m in config["methods"]:
        rows = [ep for ep in episodes if ep["method_id"] == m]
        executed = [ep for ep in rows if ep["executed"]]
        planned_n = len(rows)

        term_cats = {
            c: sum(1 for ep in rows if ep["termination_category"] == c)
            for c in (
                "COMPLETED",
                "EMPTY_POOL",
                "PREDICTED_STATIC_INSTABILITY",
                "UNASSESSABLE",
                "ERROR",
                "TECHNICAL_FAILURE",
                "NOT_RUN",
            )
        }
        mon_totals = {"DISABLED": 0, "STABLE": 0, "UNSTABLE": 0, "UNASSESSABLE": 0, "ERROR": 0}
        for ep in rows:
            for k in mon_totals:
                mon_totals[k] += int(ep["monitor_statuses"].get(k, 0))

        def _mean(field: str) -> float | None:
            vals = [float(ep[field]) for ep in executed if ep.get(field) is not None]
            return round(sum(vals) / len(vals), 6) if vals else None

        gate_totals: dict[str, int] = {}
        for ep in rows:
            for k, v in ep["memory_accounting"]["gate_outcome_counts"].items():
                gate_totals[k] = gate_totals.get(k, 0) + int(v)

        has_live = any(ep["model_cost_usd"] == "UNKNOWN" for ep in rows)
        by_method[m] = {
            "planned_orders": planned_n,
            "executed_orders": len(executed),
            "not_run_orders": planned_n - len(executed),
            "completed_orders": sum(1 for ep in executed if ep["completed"]),
            "completion_rate_over_planned": round(sum(1 for ep in executed if ep["completed"]) / planned_n, 4) if planned_n else 0.0,
            "termination_categories": term_cats,
            "total_planned_items": sum(ep["planned_items"] for ep in rows),
            "total_placed_items": sum(ep["placed_items"] for ep in executed),
            "mean_placed_item_ratio": _mean("placed_item_ratio"),
            "mean_placed_volume_ratio": _mean("placed_volume_ratio"),
            "mean_placed_mass_ratio": _mean("placed_mass_ratio"),
            "mean_fixed_container_volume_utilization": _mean("fixed_container_volume_utilization"),
            "mean_max_height_mm": _mean("max_height_mm"),
            "mean_envelope_utilization": _mean("envelope_utilization"),
            "monitor_statuses_total": mon_totals,
            "choice_required_steps_total": sum(ep["choice_required_steps"] for ep in rows),
            "singleton_bypass_steps_total": sum(ep["singleton_bypass_steps"] for ep in rows),
            "api_calls_attempted_total": sum(ep["api_calls_attempted"] for ep in rows),
            "api_calls_new_this_run": sum(ep["api_calls_new_this_run"] for ep in rows),
            "api_calls_reused_from_raw": sum(ep["api_calls_reused_from_raw"] for ep in rows),
            "network_calls_recorded": sum(ep["network_calls_recorded"] for ep in rows),
            "all_steps_zero_leakage_passed": all(ep["all_steps_zero_leakage_passed"] for ep in rows),
            "nonhit_byte_equal_to_f1_n_all_passed": all(ep["nonhit_byte_equal_to_f1_n_all_passed"] for ep in rows),
            "memory_accounting_total": {
                "library_nonempty": any(ep["memory_accounting"]["library_nonempty"] for ep in rows),
                "retrieval_nonempty_steps": sum(ep["memory_accounting"]["retrieval_nonempty_steps"] for ep in rows),
                "injection_nonempty_steps": sum(ep["memory_accounting"]["injection_nonempty_steps"] for ep in rows),
                "cross_source_injection_steps": sum(ep["memory_accounting"]["cross_source_injection_steps"] for ep in rows),
                "same_source_injection_steps": sum(ep["memory_accounting"]["same_source_injection_steps"] for ep in rows),
                "singleton_suppressed_steps": sum(ep["memory_accounting"]["singleton_suppressed_steps"] for ep in rows),
                "gate_outcome_counts": gate_totals,
            },
            "total_input_tokens": sum(ep["total_input_tokens"] for ep in rows),
            "total_output_tokens": sum(ep["total_output_tokens"] for ep in rows),
            "total_tokens": sum(ep["total_tokens"] for ep in rows),
            "model_cost_usd": "UNKNOWN" if has_live else 0,
        }

    # Per-task side-by-side comparison and paired deltas
    by_task: dict[str, dict[str, Any]] = {}
    repeats = config.get("repeats", 1)
    extended = bool(config.get("prefix_starts")) or repeats > 1 or GATED_F1_METHOD in config["methods"]
    ep_lookup = {(ep["task_id"], ep["method_id"], ep.get("repeat_idx", 1)): ep for ep in episodes}
    _require(len(ep_lookup) == len(episodes) == len(config["task_ids"]) * len(config["methods"]) * repeats,
             "E3_EPISODE_DENOMINATOR_CHANGED")

    def task_slot(tid, repeat_idx):
        m_rows: dict[str, Any] = {}
        for m in config["methods"]:
            ep = ep_lookup[tid, m, repeat_idx]
            m_rows[m] = {k: v for k, v in ep.items() if k != "steps"}

        def _delta(a_m: str, b_m: str) -> dict[str, Any] | None:
            if a_m not in m_rows or b_m not in m_rows:
                return None
            a, b = m_rows[a_m], m_rows[b_m]
            if not (a["executed"] and b["executed"]):
                return None
            if extended and any(r["termination_category"] in ("TECHNICAL_FAILURE", "ERROR") for r in (a, b)):
                return None
            out: dict[str, Any] = {
                "placed_items_delta": a["placed_items"] - b["placed_items"],
                "placed_item_ratio_delta": round(a["placed_item_ratio"] - b["placed_item_ratio"], 6),
                "placed_volume_ratio_delta": round(a["placed_volume_ratio"] - b["placed_volume_ratio"], 6),
                "placed_mass_ratio_delta": round(a["placed_mass_ratio"] - b["placed_mass_ratio"], 6),
                "fixed_container_volume_utilization_delta": round(
                    a["fixed_container_volume_utilization"] - b["fixed_container_volume_utilization"], 6
                ),
                "max_height_mm_delta": round(a["max_height_mm"] - b["max_height_mm"], 3),
                "envelope_utilization_delta": (
                    round(a["envelope_utilization"] - b["envelope_utilization"], 6)
                    if (a["envelope_utilization"] is not None and b["envelope_utilization"] is not None)
                    else None
                ),
            }
            return out

        row = {
            "methods": m_rows,
            "paired_deltas": {
                "M1_minus_M0_pure_feature_effect": _delta("M1_F1_N", "M0_F0_N"),
                "M2_minus_M1_gated_experience_effect": _delta("M2_F1_GatedE", "M1_F1_N"),
                "M2_minus_M0_combined_effect": _delta("M2_F1_GatedE", "M0_F0_N"),
            },
        }
        if extended:
            row["paired_deltas"]["M3_minus_M0"] = _delta(GATED_F1_METHOD, "M0_F0_N")
        return row

    for tid in config["task_ids"]:
        if not extended:
            by_task[tid] = task_slot(tid, 1)
            continue
        slots = {str(i): task_slot(tid, i) for i in range(1, repeats + 1)}
        pairs = [row["paired_deltas"]["M3_minus_M0"] for row in slots.values()]
        observed = [pair for pair in pairs if pair is not None]
        by_task[tid] = {
            "by_repeat": slots,
            "method_summary": {
                m: _repeat_method_summary([ep_lookup[tid, m, i] for i in range(1, repeats + 1)])
                for m in config["methods"]
            },
            "M3_minus_M0": {
                "planned_pairs": repeats if {"M0_F0_N", GATED_F1_METHOD} <= set(config["methods"]) else 0,
                "observed_pairs": len(observed),
                "distribution": {
                    field: _distribution([p[field] for p in observed if p[field] is not None])
                    for field in observed[0]
                } if observed else {},
            },
        }

    total_api_attempted = sum(ep["api_calls_attempted"] for ep in episodes)
    total_network = sum(ep["network_calls_recorded"] for ep in episodes)
    total_in = sum(ep["total_input_tokens"] for ep in episodes)
    total_out = sum(ep["total_output_tokens"] for ep in episodes)
    any_unknown_cost = any(ep["model_cost_usd"] == "UNKNOWN" for ep in episodes)

    report = {
        "denominator_planned_episodes": len(episodes),
        "executed_episodes": sum(1 for ep in episodes if ep["executed"]),
        "not_run_episodes": sum(1 for ep in episodes if not ep["executed"]),
        "total_choice_required_steps": sum(ep["choice_required_steps"] for ep in episodes),
        "total_singleton_bypass_steps": sum(ep["singleton_bypass_steps"] for ep in episodes),
        "total_api_calls_attempted": total_api_attempted,
        "total_network_calls_recorded": total_network,
        "total_input_tokens": total_in,
        "total_output_tokens": total_out,
        "total_tokens": total_in + total_out,
        "model_cost_usd": "UNKNOWN" if any_unknown_cost else 0,
        "all_steps_zero_leakage_passed": all(ep["all_steps_zero_leakage_passed"] for ep in episodes),
        "nonhit_byte_equal_to_f1_n_all_passed": all(ep["nonhit_byte_equal_to_f1_n_all_passed"] for ep in episodes),
        "by_method": by_method,
        "by_task": by_task,
    }
    if extended:
        for method, result in by_method.items():
            result["memory_accounting_total"]["real_request_injection_nonempty_steps"] = sum(
                ep["memory_accounting"].get("real_request_injection_nonempty_steps", 0)
                for ep in episodes if ep["method_id"] == method
            )
        report.update(
            repeats=repeats,
            nonhit_byte_equal_to_f0_n_all_passed=all(
                ep.get("nonhit_byte_equal_to_f0_n_all_passed", True) for ep in episodes
            ),
            nonhit_f0_check_count=sum(ep.get("nonhit_f0_check_count", 0) for ep in episodes),
            theoretical_max_sends=sum(
                ep["saved_prefix"]["max_choice_sends_per_repeat_method"]
                if ep.get("saved_prefix") else ep["planned_items"] for ep in episodes
            ),
        )
    return report


def _distribution(values):
    return {"values": values, "mean": round(sum(values) / len(values), 6) if values else None}


def _repeat_method_summary(rows):
    executed = [row for row in rows if row["executed"]]
    return {
        "planned": len(rows),
        "executed": len(executed),
        "termination_counts": {
            category: sum(row["termination_category"] == category for row in rows)
            for category in (
                "COMPLETED", "EMPTY_POOL", "PREDICTED_STATIC_INSTABILITY", "UNASSESSABLE",
                "ERROR", "TECHNICAL_FAILURE", "NOT_RUN",
            )
        },
        "distribution": {
            field: _distribution([row[field] for row in executed if row.get(field) is not None])
            for field in (
                "placed_items", "placed_item_ratio", "placed_volume_ratio", "placed_mass_ratio",
                "fixed_container_volume_utilization", "max_height_mm", "envelope_utilization",
                "suffix_placed_items", "choice_required_steps", "singleton_bypass_steps",
            )
        },
    }


def _render_e3_exp_card_markdown(
    output_dir: Path,
    config: dict[str, Any],
    env_meta: dict[str, Any],
    dataset_bundle: dict[str, Any],
    analysis: dict[str, Any],
) -> str:
    if config.get("prefix_starts"):
        return _render_prefix_exp_card(config, env_meta, dataset_bundle, analysis)
    mode_label = "0 调用 Dry-Run 预检" if config["dry_run"] else "受控整单闭环实跑"
    call_desc = (
        f"0（dry-run 离线守护模式，本地 `{config['dry_run_local_selector']}` 预检，零网络/零凭证）"
        if config["dry_run"]
        else f"<= {config['max_sends']}（已授权）"
    )
    meta = dataset_bundle["task_metadata"]
    n_methods = len(config["methods"])
    theo_per_method = sum(meta[tid]["theoretical_max_choice_calls_per_episode"] for tid in config["task_ids"])
    theo_total = theo_per_method * n_methods
    dry_total_choices = analysis["total_choice_required_steps"]

    task_lines = []
    for tid in config["task_ids"]:
        tm = meta[tid]
        ref = tm.get("empirical_reference") or {}
        exp_rng = ref.get("expected_jev_choice_range")
        rng_str = f"{exp_rng[0]}–{exp_rng[1]}" if exp_rng else "UNKNOWN"
        c1_hist = ref.get("historical_c1_jev_choice_steps")
        c1_str = str(c1_hist) if c1_hist is not None else "未曾实跑"
        task_lines.append(
            f"- **`{tid}`**（来源 `{tm['source_order_key']}` / `{tm['source_group_id']}`，分割 `{tm['split_partition']}`，**`EXPOSED_EXPLORATION`**，"
            f"可满足性 `{tm['feasibility_status']}`）：共 `{tm['planned_items']}` 件（不可堆叠 `{tm['nonstackable_items']}` 件）；"
            f"单单理论最大调用上界 = `{tm['theoretical_max_choice_calls_per_episode']}`（100% 装完且 0 单候选极端情形）；"
            f"本地基线多候选步数 = `{ref.get('local_geometry_choice_steps', 'N/A')}`（`local_first={ref.get('local_first_choice_steps', 'N/A')}`，"
            f"历史 C1 Jev=`{c1_str}`），预计单单实跑约 `{rng_str}` 步；"
            f"跨源/同源关系：{ref.get('cross_source_fs_card', '见检索记录')}。"
        )

    xs_desc = (
        "`exclude_same_source=True`（严格排除同源经验卡，全部注入均为跨源命中）"
        if config["exclude_same_source"]
        else "`exclude_same_source=False`（允许同源探索命中，显式标注同源/跨源明细）"
    )

    return "\n".join([
        f"# Tier-E 关卡 E3 实验卡：轻量整单闭环三组对照（{mode_label}）",
        "",
        f"- **实验编号**：`{output_dir.name}`（档位：`Tier-E` 探索档，来源暴露声明：**`EXPOSED_EXPLORATION`**）",
        f"- **代码基线**：`{env_meta['git_short_commit']}`（`{env_meta['git_commit']}`）；模型：`{config['model']}`；固定 `display_order_seed={config['display_order_seed']}`",
        f"- **数据身份**：`{config['dataset_rel']}`（`data_identity={dataset_bundle['data_identity'][:16]}...`）",
        f"- **本轮实际 API 调用**：`{call_desc}`；硬上限 `max_sends={config['max_sends']}`（Tier-E 硬封顶 `<= {TIER_E_HARD_BUDGET_CEILING}`），`max_retries=0`",
        "",
        "## 1. 唯一检验假设（承接 E2b 单步协同结论）",
        "- E2b 实测（`EXP_TIER_E_20261208_E2B_LIVE`，48 槽）表明：纯公开 2D 特征 `F1` + 两级门控 `E` 产生超加性协同（3 误选态严格占优地板率 `6/9 = 66.67%` vs `A0_F0_N / A1_F1_N / A3_F1_G` 均 `0/9`）。",
        "- **本轮假设**：在完整订单闭环（`run_episode` + 公共候选池 + `pct_contact_network_v2` 选后静态稳定性监测 + `commit_physical`）下，对比 `M0_F0_N`、`M1_F1_N` 与 `M2_F1_GatedE`，检验：(a) 全步增补纯公开 `F1` 特征在非命中步是否引入副作用（`M1_F1_N` vs `M0_F0_N`）；(b) 两级门控检索与 `F1` 协同在整单闭环中能否转化为更高装入件数/体积/质量或更优空间紧凑性，同时不增加预测静态失稳或破坏非命中步（`M2_F1_GatedE` vs `M1_F1_N` & `M0_F0_N`）。",
        "",
        "## 2. 优选 2 个开发订单与来源暴露/跨源关系（`EXPOSED_EXPLORATION`）",
        *task_lines,
        f"- **检索跨源策略**：预设 `{config['retrieval_preset']}`（`library_scope={config['library_scope']}`），{xs_desc}。",
        "- **诚实边界**：上述订单均来自已暴露训练来源（`DATA_JEV_PACKAGING_LOAD_20261102_02`），包装承载上限为合成属性，任务可满足性为 `UNKNOWN`，结果仅作 Tier-E 闭环诊断证据，不包装为独立未见泛化。",
        "",
        "## 3. 三组公平整单对照与公共红线（R1–R4）",
        "1. **`M0_F0_N`**：原公开特征（`F0`）+ 无经验（`memories=[]`）。",
        "2. **`M1_F1_N`**：全步增补纯公开单候选 2D 特征（`visible_buffer_floor_fit_count` [地板为非负整数、非地板严格 `null`] + `min_wall_clearance_mm`）+ 无经验（观测 `F1` 整单副作用）。",
        "3. **`M2_F1_GatedE`**：全步 `F1` + 两级门控检索（未命中步注入 `[]` 且与同步 `F1+N` 请求体逐字节一致；独立记录 `库非空 / 检索非空 / 注入非空`；`SINGLETON_BYPASS` 不耗 API 预算且 `injection_nonempty=False`）。",
        "- 三组冻结完全相同的数据、到货序列、缓冲容量（`3`）、候选器（`Top-16/box, max 48`）、`display_order_seed=20261102`、原物理检查与选后 `balance_adapter.assess_candidate`（`pct_contact_network_v2`）；严禁 PCT 预过滤/重排/失稳改选。",
        "",
        "## 4. 精确理论最大调用上界与预算测算（硬上限 `<= 60`）",
        f"- **计划矩阵**：`{len(config['task_ids'])}` 订单 × `{n_methods}` 方法 = **`{len(config['task_ids']) * n_methods}` 整单**。",
        f"- **严格数学理论最大上界**（若每单 100% 装完且 `0` 单候选）：单轮 3 方法理论上限 = `({' + '.join(str(meta[t]['planned_items']) for t in config['task_ids'])}) × {n_methods}` = **`{theo_total}`** 次（受 Tier-E 运行时硬预算 `max_sends={config['max_sends']} <= 60` 强制兜底，若触发立即以 `BUDGET_EXHAUSTED` 停批并保留完整分母）。",
        f"- **本机 Dry-Run 实测步数参考**：本次 `{config['dry_run_local_selector']}` 闭环总多候选步数 = **`{dry_total_choices}`** 步；结合历史 C1 基线与 `+2–3` 箱改善余量，预计真实 Jev 闭环总调用约 **`39–52` 次**（落在 `<= 60` 次预算内）。",
        "- **停批与容错**：`max_retries=0`；逐决策脱敏落盘 `raw/`；已落盘步骤断点跳过不重发；遇任何 HTTP/超时/解析/未知发送异常立即保存现场并停批。",
        "",
        "## 5. Fast-Fail 预期判据",
        "- **闭环有效（可准备 E4 / Tier-P 预注册）**：`M2_F1_GatedE` 在跨源命中订单上保持或提升装入件数/体积比例且无新增预测静态失稳（`PREDICTED_STATIC_INSTABILITY`），同时 `M1_F1_N` 与 `M2_F1_GatedE` 在非命中步无明显退化。",
        "- **闭环退化或零收益（停止扩跑并诊断根因）**：若 `M1_F1_N` 明显劣于 `M0_F0_N`（说明 `F1` 在非命中步干扰先验），或 `M2_F1_GatedE` 命中纠偏后反而降低整单装入量/触发预测失稳，则立即回退分析具体轨迹分叉步，不盲目扩大付费矩阵。",
        "",
    ])


def _git_worktree_state_note(env_meta: dict[str, Any]) -> str:
    status_sb = str(env_meta.get("git_status_sb") or "").strip()
    if not status_sb or status_sb == "UNKNOWN":
        return "工作区状态未知"
    dirty_lines = [ln for ln in status_sb.splitlines() if ln.strip() and not ln.startswith("##")]
    return "工作区含未提交改动" if dirty_lines else "干净工作区"


def _render_prefix_exp_card(config, env_meta, dataset_bundle, analysis):
    sources = dataset_bundle["task_metadata"]
    e3e = "baseline_2" in config["prefix_starts"]
    lines = [
        "# Tier-E E3e｜跨来源紧凑度配对" if e3e else "# Tier-E E3b｜共享真实前缀闭环",
        "",
        "在多个已暴露来源比较起点的门控改选，以及共用后续策略下的垛高与包络利用率。"
        if e3e else "检验门控联动能否在真实 F-S 误选起点触发改选，并在同一后续策略下改善终止指标。",
        "起点对照为 M0 的 F0+N 与 M3 的命中联动 F1+E。M3 未命中使用与原生 F0 字节等价的请求。",
        f"起点以后两臂共用 `{config.get('shared_continuation', 'M0_F0_N')}`。"
        "重新采样的 M0 起点逐重复标记是否重选历史原动作。",
        "",
        f"基础提交 `{env_meta['git_short_commit']}`（{_git_worktree_state_note(env_meta)}）。"
        f"模型 `{config['model']}`，范围 `{config['library_scope']}`，"
        f"{config.get('repeats', 1)} 次重复，{analysis['denominator_planned_episodes']} 个计划后缀。",
        "样本为 `EXPOSED_EXPLORATION`，包装承载为合成属性，可满足性为 `UNKNOWN`。",
        "",
    ]
    for task_id, meta in sources.items():
        origin = meta["saved_prefix"]
        lines.append(
            f"- `{task_id}` 从 `{origin['baseline']}/{origin['historical_decision_id'].rsplit('_', 1)[-1]}`"
            f" 启动（本次后缀编号 D0000），已装 {origin['prefix_placed_items']} 件，"
            f"同一公开状态、{origin['candidate_count']} 个同序候选、同一展示映射。"
            f" `exclude_same_source={origin['exclude_same_source']}`。"
        )
    bound = sum(m["saved_prefix"]["max_choice_sends_per_repeat_method"] for m in sources.values())
    bound *= len(config["methods"]) * config.get("repeats", 1)
    lines.extend([
        "",
        "前缀沿用归档 v3 提交状态。v2 监测从首次新选动作开始，单候选绕过请求但继续监测。"
        "终值含前缀，调用与监测分布仅计后缀。",
        "",
        "## 预算与 Fast-Fail",
        "",
        f"本矩阵未封顶最坏需 {bound} 次，硬上限 {config['max_sends']} 次，零重试。"
        f"本次{'本地预检' if config['dry_run'] else '运行'}走过 {analysis['total_choice_required_steps']} 个多候选步。"
        "技术故障、发送不明或达到预算后需要再发时立即停批，保留未运行分母。",
        "",
    ])
    if not e3e:
        lines.extend([
            "| 待授权实跑选项（M0/M3 起点，fs_only，后续共用 M0） | 计划后缀 | 理论最坏 | 发送硬上限 |",
            "|---|---:|---:|---:|",
            "| A：仅 baseline_4，3 次，严格跨源 | 6 | (19−2) × 2 × 3 = 102 | 60 |",
            "| B：baseline_4 与 baseline_3，各 3 次；后者显式允许同源 | 12 | ((19−2)+(18−5)) × 2 × 3 = 180 | 60 |",
            "",
            "两套三重复配置都可能因封顶而留有未运行后缀。若必须在数学最坏情形下覆盖双起点，"
            "每个起点做 1 对恰为 60 次；该规模仅能核对链路。baseline_3 历史起点的 v2 已知有不可评价风险，单列该终止。",
            "",
        ])
    lines.extend([
        "先比较同池起点的动作与后续配对终值。命中后无稳定改选、后缀指标退化，或出现预测静态失稳时，"
        "优先复查具体轨迹。不可评价单独报告。干跑使用本地选择器，仅验证工程路径。",
        "",
    ])
    return "\n".join(lines)


def run_e3_episodes(repo_root, output_dir, config=None, *, transport=None, api_key_file=None):
    """Run one writer at a time for an output directory that can reserve sends."""
    cfg = validate_e3_config(config if config is not None else make_e3_config())
    if cfg["dry_run"]:
        return _run_e3_episodes(repo_root, output_dir, cfg, transport=transport, api_key_file=api_key_file)
    output = Path(output_dir).resolve()
    output.mkdir(parents=True, exist_ok=True)
    with exclusive(output):
        return _run_e3_episodes(repo_root, output, cfg, transport=transport, api_key_file=api_key_file)


def _run_e3_episodes(
    repo_root: Path,
    output_dir: Path,
    config: dict[str, Any] | None = None,
    *,
    transport: Any | None = None,
    api_key_file: Path | str | None = None,
) -> dict[str, Any]:
    """Execute Tier-E Stage E3 closed-loop comparison in 0-call dry-run or authorized/mock mode."""
    cfg = validate_e3_config(config if config is not None else make_e3_config(dry_run=True))
    repo_root = Path(repo_root).resolve()
    output_dir = Path(output_dir).resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    raw_dir = output_dir / "raw"
    raw_dir.mkdir(parents=True, exist_ok=True)
    if cfg["dry_run"]:
        _require(not any(raw_dir.glob("*.json")), "DRY_RUN_REQUIRES_NON_LIVE_OUTPUT")

    def _run_all() -> tuple[dict[str, Any], dict[str, Any], list[dict[str, Any]], _SharedBudgetState]:
        ds_bundle = load_e3_dataset_bundle(repo_root, cfg)
        library = mem.build_default_tier_e_library(repo_root)
        active_cards, _ = mem._select_library_cards(library, cfg["library_scope"])
        prefix_by_task = {PREFIX_TASKS[p][0]: p for p in cfg.get("prefix_starts", [])}
        repeats = cfg.get("repeats", 1)
        jobs = []
        for task in ds_bundle["selected_tasks"]:
            tid = task["task_id"]
            rt_cfg = remote_mod.load_remote_config(
                data_identity=ds_bundle["data_identity"], task_digest=digest(task),
                method="jev_no_memory", enabled=True,
            )
            name = prefix_by_task.get(tid)
            prefix = load_saved_prefix(repo_root, name, task, rt_cfg) if name else None
            exclude = cfg["exclude_same_source"] if name != "baseline_4" else True
            retrieval_cfg = mem.make_retrieval_config(
                cfg["retrieval_preset"], exclude_same_source=exclude, library_scope=cfg["library_scope"],
            )
            t_meta = ds_bundle["task_metadata"][tid]
            if prefix:
                t_meta["saved_prefix"] = {**prefix["evidence"], "exclude_same_source": exclude}
            for repeat_idx in range(1, repeats + 1):
                for method_id in cfg["methods"]:
                    job_id = f"{tid}__{method_id}"
                    if prefix or repeats > 1:
                        job_id += f"__R{repeat_idx:03d}"
                    jobs.append((task, t_meta, rt_cfg, prefix, retrieval_cfg, repeat_idx, method_id, job_id))

        if prefix_by_task and not cfg["dry_run"]:
            # Freeze the slot matrix and input identities before a send can be reserved.
            plan = {
                "e3_config": cfg, "data_identity": ds_bundle["data_identity"],
                "library_digest": library["library_digest"], "selected_task_metadata": ds_bundle["task_metadata"],
            }
            plan_path = output_dir / "config.json"
            if plan_path.exists():
                saved = json.loads(plan_path.read_bytes())
                _require(all(saved.get(k) == v for k, v in plan.items()), "E3B_RESUME_PLAN_CHANGED")
            else:
                probe._atomic_write_json(plan_path, plan)

        active_transport = transport
        if isinstance(active_transport, JevTransport):
            _require(not cfg["dry_run"] and cfg["allow_network"], "LIVE_TRANSPORT_NOT_AUTHORIZED")
        if not cfg["dry_run"] and active_transport is None:
            _require(cfg["allow_network"] is True, "NETWORK_NOT_AUTHORIZED")
            active_transport = build_live_e3_transport(cfg, api_key_file=api_key_file)

        existing_slot_ids = {
            p.name.rsplit(".", 2)[0]
            for pattern in ("*.request.json", "*.response.json") for p in raw_dir.glob(pattern)
        }
        budget = _SharedBudgetState(max_sends=cfg["max_sends"], existing_slot_ids=existing_slot_ids)
        episodes = []
        for task, t_meta, rt_cfg, prefix, retrieval_cfg, repeat_idx, method_id, job_id in jobs:
            if budget.batch_stopped_early:
                row = _build_not_run_episode_record(
                    job_id=job_id, task_meta=t_meta, method_id=method_id,
                    stop_reason=budget.batch_stop_reason, active_library_count=len(active_cards),
                )
            else:
                sel = TierEE3Selector(
                    job_id=job_id, task_meta={k: t_meta[k] for k in ("task_id", "source_tags")},
                    method_id=method_id, config=cfg,
                    library=library, retrieval_cfg=retrieval_cfg, raw_dir=raw_dir,
                    budget=budget, transport=active_transport,
                    shared_continuation=cfg.get("shared_continuation", "M0_F0_N") if prefix else None,
                )
                resume = None
                persist = None
                if prefix and not cfg["dry_run"]:
                    cp_path = output_dir / "checkpoints" / f"{job_id}.json"
                    if cp_path.is_file():
                        from .packaging_counterfactual import validate_branch_checkpoint

                        resume = json.loads(cp_path.read_bytes())
                        validate_branch_checkpoint(resume, task, rt_cfg, job_id, prefix)
                        sel.restore_audits(resume)
                    def persist(checkpoint):
                        probe._atomic_write_json(cp_path, checkpoint)

                ep_out = episode_mod.run_episode(
                    task, sel, rt_cfg, job_id=job_id, method="jev_no_memory", training_fork=prefix,
                    resume=resume, on_checkpoint=persist,
                )
                row = _build_episode_record(
                    job_id=job_id, task=task, task_meta=t_meta, method_id=method_id, episode_out=ep_out,
                    selector_obj=sel, library=library, retrieval_cfg=retrieval_cfg, config=cfg,
                )
                if row["termination_category"] in ("TECHNICAL_FAILURE", "ERROR") and not budget.batch_stopped_early:
                    budget.batch_stopped_early = True
                    budget.batch_stop_reason = f"STOPPED_ON_{row['termination_reason']}"
            if prefix or repeats > 1:
                row["repeat_idx"] = repeat_idx
            if prefix:
                row["saved_prefix"] = t_meta["saved_prefix"]
                row["shared_continuation"] = cfg.get("shared_continuation", "M0_F0_N")
                row["suffix_placed_items"] = (
                    row["placed_items"] - prefix["state"]["placed_count"] if row["executed"] else None
                )
                selected = row["steps"][0].get("selected_candidate_id") if row["steps"] else None
                row["first_choice_matches_historical_original"] = (
                    selected == prefix["evidence"]["historical_original_candidate_id"] if selected else None
                )
            episodes.append(row)

        return ds_bundle, library, episodes, budget

    env_meta = mem._git_environment_metadata(repo_root)
    guard_counters: dict[str, int] | None = None
    if cfg["dry_run"]:
        from .dataset_j4 import offline_dataset_guard

        with offline_dataset_guard() as counters:
            ds_bundle, library, episodes, budget = _run_all()
            analysis = analyze_e3_episodes(episodes, cfg)
            guard_counters = dict(counters)

        stopped_early = budget.batch_stopped_early
        stop_reason = budget.batch_stop_reason or "DRY_RUN_COMPLETE_ZERO_CALLS"
        probe._atomic_write_text(
            raw_dir / "README.txt",
            f"Tier-E Stage E3 dry-run preparation (0 API calls authorized or executed; 0 credentials read).\n"
            f"Closed-loop precheck executed offline with {cfg['dry_run_local_selector']} and post-selection balance_adapter v2.\n",
        )
    else:
        ds_bundle, library, episodes, budget = _run_all()
        analysis = analyze_e3_episodes(episodes, cfg)
        stopped_early = budget.batch_stopped_early
        stop_reason = budget.batch_stop_reason or "COMPLETED_ALL_PLANNED_EPISODES"

    config_payload = {
        "experiment_id": output_dir.name,
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "environment": env_meta,
        "e3_config": cfg,
        "data_identity": ds_bundle["data_identity"],
        "selected_task_metadata": ds_bundle["task_metadata"],
        "prompt_instructions_verbatim": mem.DEFAULT_PACKAGING_QUESTION,
        "library_digest": library["library_digest"],
        "planned_episode_count": len(episodes),
        "real_api_calls_executed_this_run": 0 if cfg["dry_run"] else budget.new_sends_this_run,
        "reused_existing_steps_count": budget.reused_steps_count,
        "offline_guard_counters": guard_counters,
    }

    results_payload = {
        "experiment_id": output_dir.name,
        "experiment_tier": cfg["experiment_tier"],
        "experiment_kind": cfg["experiment_kind"],
        "exposure_disclosure": cfg["exposure_disclosure"],
        "dry_run": cfg["dry_run"],
        "stopped_early": stopped_early,
        "stop_reason": stop_reason,
        "planned_episode_count": len(episodes),
        "new_sends_this_run": 0 if cfg["dry_run"] else budget.new_sends_this_run,
        "reused_existing_steps_count": budget.reused_steps_count,
        "episodes": episodes,
    }

    metrics_payload = {
        "experiment_id": output_dir.name,
        "experiment_tier": cfg["experiment_tier"],
        "experiment_kind": cfg["experiment_kind"],
        "exposure_disclosure": cfg["exposure_disclosure"],
        "dry_run": cfg["dry_run"],
        "stopped_early": stopped_early,
        "stop_reason": stop_reason,
        "git_short_commit": env_meta["git_short_commit"],
        "data_identity": ds_bundle["data_identity"],
        "max_sends_budget": cfg["max_sends"],
        "max_retries": cfg["max_retries"],
        "exclude_same_source": cfg["exclude_same_source"],
        "library_scope": cfg["library_scope"],
        "new_sends_this_run": 0 if cfg["dry_run"] else budget.new_sends_this_run,
        "reused_existing_steps_count": budget.reused_steps_count,
        "offline_guard_counters": guard_counters,
        **analysis,
    }

    exp_card_md = _render_e3_exp_card_markdown(output_dir, cfg, env_meta, ds_bundle, analysis)
    probe._atomic_write_text(output_dir / "exp_card.md", exp_card_md)
    probe._atomic_write_json(output_dir / "config.json", config_payload)
    probe._atomic_write_json(output_dir / "results.json", results_payload)
    probe._atomic_write_json(output_dir / "metrics.json", metrics_payload)
    return metrics_payload


def analyze_saved_e3_dir(repo_root: Path, output_dir: Path) -> dict[str, Any]:
    """Read-only 0-call offline re-analysis of a saved E3 output directory under offline_dataset_guard."""
    from .dataset_j4 import offline_dataset_guard

    output_dir = Path(output_dir).resolve()
    with offline_dataset_guard() as guard_counters:
        config_doc = json.loads((output_dir / "config.json").read_text(encoding="utf-8"))
        cfg = validate_e3_config(config_doc["e3_config"])
        results_doc = json.loads((output_dir / "results.json").read_text(encoding="utf-8"))
        probe.assert_desensitized_artifact(config_doc, path="config.json")
        probe.assert_desensitized_artifact(results_doc, path="results.json")
        analysis = analyze_e3_episodes(results_doc["episodes"], cfg)
    return {
        "experiment_id": output_dir.name,
        "offline_guard_counters": dict(guard_counters),
        **analysis,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Tier-E Stage E3 Whole-Order Closed-Loop Comparison Runner")
    sub = parser.add_subparsers(dest="command", required=True)

    def _add_common(p: argparse.ArgumentParser) -> None:
        p.add_argument(
            "--repo-root",
            type=Path,
            default=Path(__file__).resolve().parents[4],
            help="Repository root path",
        )
        p.add_argument(
            "--output",
            type=Path,
            required=True,
            help="Tier-E E3 output directory",
        )
        p.add_argument(
            "--task-ids",
            nargs="+",
            default=None,
            help="Task IDs from DATA_JEV_PACKAGING_LOAD_20261102_02 (default: 2 cross-source-ready orders)",
        )
        p.add_argument(
            "--methods",
            nargs="+",
            choices=SUPPORTED_METHODS,
            default=None,
            help="Default: M0/M3 for saved prefixes, original E3 methods for whole orders",
        )
        p.add_argument("--prefix-starts", nargs="+", choices=PREFIX_TASKS, default=[],
                       help="Resume from the registered C1 decision-ready stages")
        p.add_argument("--repeats", type=int, default=1, help="Number of paired repeats per start")
        p.add_argument("--shared-continuation", choices=("M0_F0_N", GATED_F1_METHOD), default="M0_F0_N",
                       help="Common policy after the first decision of each imported prefix")
        p.add_argument(
            "--max-sends",
            type=int,
            default=60,
            help="Explicit total API budget cap (Tier-E hard ceiling <= 60)",
        )
        p.add_argument(
            "--allow-same-source",
            action="store_true",
            help="Allow same-source exploration (required for baseline_3; baseline_4 stays cross-source)",
        )
        p.add_argument(
            "--library-scope",
            choices=("full_tier_e", "fs_only", "opening_only"),
            default="full_tier_e",
            help="Experience library scope for M2_F1_GatedE (default: full_tier_e)",
        )
        p.add_argument(
            "--dry-run-local-selector",
            choices=runtime_mod.METHODS,
            default="local_geometry_test_double",
            help="Offline deterministic test double used only in dry-run precheck",
        )

    dry_p = sub.add_parser("dry-run", help="0-call offline closed-loop precheck and zero-leakage audit")
    _add_common(dry_p)

    run_p = sub.add_parser("run", help="Execute authorized live E3 closed-loop run (requires explicit flag)")
    _add_common(run_p)
    run_p.add_argument(
        "--authorize-live-sends",
        action="store_true",
        required=True,
        help="Explicit authorization flag required to enable live API calls",
    )
    run_p.add_argument(
        "--api-key-file",
        type=Path,
        default=None,
        help="Optional API key file path passed to JevTransport",
    )

    ana_p = sub.add_parser("analyze", help="Offline 0-call re-analysis of a saved E3 output directory")
    ana_p.add_argument(
        "--repo-root",
        type=Path,
        default=Path(__file__).resolve().parents[4],
        help="Repository root path",
    )
    ana_p.add_argument(
        "--output",
        type=Path,
        required=True,
        help="Saved Tier-E E3 output directory",
    )

    args = parser.parse_args(argv)
    if args.command in ("dry-run", "run"):
        dry_run = args.command == "dry-run"
        prefix_tasks = [PREFIX_TASKS[p][0] for p in args.prefix_starts]
        cfg = make_e3_config(
            dry_run=dry_run,
            allow_network=not dry_run and args.authorize_live_sends,
            task_ids=args.task_ids or prefix_tasks or DEFAULT_E3_TASK_IDS,
            methods=args.methods or (("M0_F0_N", GATED_F1_METHOD) if prefix_tasks else E3_METHODS_ORDER),
            prefix_starts=args.prefix_starts,
            repeats=args.repeats,
            shared_continuation=args.shared_continuation,
            max_sends=args.max_sends,
            exclude_same_source=not args.allow_same_source,
            library_scope=args.library_scope,
            dry_run_local_selector=args.dry_run_local_selector,
        )
        summary = run_e3_episodes(args.repo_root, args.output, cfg, api_key_file=getattr(args, "api_key_file", None))
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0
    if args.command == "analyze":
        summary = analyze_saved_e3_dir(args.repo_root, args.output)
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())

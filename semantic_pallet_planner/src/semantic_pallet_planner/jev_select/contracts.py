"""J0 value snapshots and closed, package-local JSON contracts. No model calls."""
from __future__ import annotations
from .packaging_versions import (GEOMETRY_NATIVE_SCHEMAS, GEOMETRY_NATIVE_VERSION,
    GEOMETRY_JEV_SCHEMAS, GEOMETRY_JEV_VERSION, GEOMETRY_JEV_BUNDLE, GEOMETRY_JEV_CONTEXT, GEOMETRY_JEV_SELECTION)

from dataclasses import dataclass
from functools import lru_cache
import hashlib
from importlib.resources import files
import json

from jsonschema import Draft202012Validator
from .packaging_versions import GEOMETRY_ORDER_SCHEMAS, GEOMETRY_ORDER_VERSION, GEOMETRY_ORDER_CONTEXT, GEOMETRY_ORDER_BUNDLE, GEOMETRY_RUN_SCHEMAS, GEOMETRY_RUN_VERSION, GEOMETRY_RUN_CONTEXT, GEOMETRY_RUN_BUNDLE, GEOMETRY_SCHEMAS, GEOMETRY_VERSION, GEOMETRY_BUNDLE, GEOMETRY_CONTEXT


class JevSelectError(ValueError):
    def __init__(self, code: str, detail: str = ""):
        self.code = code
        super().__init__(code + (f": {detail}" if detail else ""))


def canonical(value: object) -> str:
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True,
                          separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise JevSelectError("invalid_json", str(exc)) from exc


def digest(value: object) -> str:
    return hashlib.sha256(canonical(value).encode("utf-8")).hexdigest()


@lru_cache(maxsize=64)
def schema_validator(name: str) -> Draft202012Validator:
    from .packaging_versions import GEOMETRY_JEV_SWITCH_SCHEMAS, JM_ARCHIVE_PREFIX_SCHEMAS, JM_PAIR_SCHEMAS, JM_PAIR_DRIVER_SCHEMAS, JM_D1_SCHEMAS, JM_C1_PREFIX_SCHEMAS
    if name not in set(JM_C1_PREFIX_SCHEMAS.values()) | set(JM_D1_SCHEMAS.values()) | set(JM_PAIR_DRIVER_SCHEMAS.values()) | set(JM_PAIR_SCHEMAS.values()) | set(JM_ARCHIVE_PREFIX_SCHEMAS.values()) | set(GEOMETRY_JEV_SWITCH_SCHEMAS.values()) | set(GEOMETRY_JEV_SCHEMAS.values()) | set(GEOMETRY_NATIVE_SCHEMAS.values()) | set(GEOMETRY_ORDER_SCHEMAS.values()) | set(GEOMETRY_RUN_SCHEMAS.values()) | set(GEOMETRY_SCHEMAS.values()) | {'jm_fs_input_v1','jm_fs_result_v1','jm_e_fact_pack_v1','jm_e_generation_v1','jm_e_gate_v1','jm_t_projection_v1','jm_t_query_v1','jm_scenario_input_v1','jm_scenario_signature_v1','jm_action_contrast_v1','jm_v13_schedule','config_v13','candidate_bundle_v13','decision_context_v13','selection_result_v13','checkpoint_v13','jm_v13_start','jm_v13_execution','jm_v13_journal','jm_v13_metrics','jm_activation_v1','jm_checkpoint_journal_v1','jm_recovery_v1','jm_recovery_checkpoint_v1','jm_repeat_schedule_v1','jm_continuation_v1','jm_fork_start_v1','jm_fork_binding_v1','jm_forced_selection_v1','synthetic_remainder_plan_v3','config_v12','candidate_bundle_v12','decision_context_v12','selection_result_v12','checkpoint_v12','synthetic_supplement_plan_v2','synthetic_supplement_run_v2','synthetic_registration_v1','config_v11','candidate_bundle_v11','decision_context_v11','selection_result_v11','checkpoint_v11','synthetic_dataset_v1','synthetic_orders_plan_v1','synthetic_orders_run_v1',"evaluation_dataset_v1", "evaluation_orders_plan_v1", "evaluation_orders_run_v1", "evaluation_order_metrics_v1", "evaluation_packaging_task_v1", "source_provenance_v1", "source_trust_policy_v1", "config_v10", "candidate_bundle_v10", "decision_context_v10", "selection_result_v10", "checkpoint_v10", "evaluation_memory_view_v1", "evaluation_retrieval_v1", "evaluation_episode_metrics_v1", "evaluation_control_v1", "evaluation_plan_blocked_v1", "config_v9", "candidate_bundle_v9", "decision_context_v9", "selection_result_v9", "checkpoint_v9", "pilot_memory_view_v1", "pilot_retrieval_v1", "pilot_order_metrics_v1", "pilot_plan_v1", "pilot_run_v1", "pilot_decision_v1", "config_v8", "candidate_bundle_v8", "decision_context_v8", "selection_result_v8", "checkpoint_v8", "contrast_order_metrics_v1", "packaging_contrast_generation_v1", "packaging_contrast_fact_pack_v1", "packaging_contrast_card_v1", "packaging_contrast_snapshot_v1", "packaging_contrast_view_v1", "packaging_contrast_public_v1", "memory_order_metrics_v1", "packaging_public_fragment_v1", "config_v7", "candidate_bundle_v7", "decision_context_v7", "selection_result_v7", "checkpoint_v7", "packaging_evidence_v1", "packaging_trajectory_v1", "packaging_memory_snapshot_v1", "packaging_memory_view_v1", "packaging_memory_query_v1", "packaging_reanalysis_plan_v2", "packaging_comparison_record_v2", "packaging_comparison_plan_v1", "packaging_comparison_record_v1", "packaging_fork_snapshot_v1", "packaging_fork_binding_v1", "packaging_fork_plan_v1", "packaging_branch_receipt_v1", "packaging_full_order_decision_v1", "packaging_full_order_plan_v2", "packaging_full_order_run_v2", "config_v6", "candidate_bundle_v6", "decision_context_v6", "selection_result_v6", "checkpoint_v6", "remote_order_metrics_v1", "packaging_full_order_plan_v1", "monitored_order_metrics_v1", "config_v5", "candidate_bundle_v5", "decision_context_v5", "selection_result_v5", "checkpoint_v5", "config_v4", "candidate_bundle_v4", "decision_context_v4", "selection_result_v4", "checkpoint_v4", "packaging_order_metrics_v1", "packaging_load_config_v1", "packaging_load_task_v1", "business_spec_v2", "config", "candidate_bundle", "decision_context", "selection_result", "transport_result", "config_v2", "candidate_bundle_v2", "decision_context_v2", "selection_result_v2", "business_state", "plan_v2", "checkpoint_v2", "order_metrics_v2", "metrics_v2",
                    "config_v3", "candidate_bundle_v3", "decision_context_v3", "selection_result_v3", "plan_v3", "checkpoint_v3", "order_metrics_v3", "metrics_v3", "memory_card", "memory_snapshot", "memory_episode_export", "memory_query", "memory_index", "memory_retrieval", "memory_generation_result", "memory_review", "memory_generator_config", "memory_review_authorization"}:
        raise JevSelectError("unknown_schema", name)
    resource = files("semantic_pallet_planner.jev_select").joinpath("schemas", f"{name}.schema.json")
    schema = json.loads(resource.read_text(encoding="utf-8"))
    Draft202012Validator.check_schema(schema)
    return Draft202012Validator(schema)


def validate_schema(name: str, value: dict) -> None:
    canonical(value)
    from .packaging_versions import JM_ARCHIVE_PREFIX_SCHEMAS, JM_PAIR_SCHEMAS, JM_PAIR_DRIVER_SCHEMAS, JM_D1_SCHEMAS, JM_C1_PREFIX_SCHEMAS
    name = JM_C1_PREFIX_SCHEMAS.get(name, JM_D1_SCHEMAS.get(name, name))
    name = JM_PAIR_DRIVER_SCHEMAS.get(name, JM_PAIR_SCHEMAS.get(name, JM_ARCHIVE_PREFIX_SCHEMAS.get(name, name)))
    from .packaging_versions import GEOMETRY_JEV_SWITCH_SCHEMAS, GEOMETRY_JEV_SWITCH_ENVELOPES
    switch_versions={'config':'jev_packaging_geometry_jev_v19', 'candidate_bundle':'jev_candidate_bundle_v19',
        'decision_context':'jev_decision_context_v19','selection_result':'jev_selection_result_v19'}
    if name in switch_versions and value.get('version')==switch_versions[name]:
        name=GEOMETRY_JEV_SWITCH_SCHEMAS[name]
    elif name in GEOMETRY_JEV_SWITCH_ENVELOPES and value.get('runtime_version')=='jev_packaging_geometry_jev_v19':
        name=GEOMETRY_JEV_SWITCH_ENVELOPES[name]
    jev_versions={'config':GEOMETRY_JEV_VERSION,'candidate_bundle':GEOMETRY_JEV_BUNDLE,'decision_context':GEOMETRY_JEV_CONTEXT,'selection_result':GEOMETRY_JEV_SELECTION}
    if name in jev_versions and value.get('version')==jev_versions[name]:
        name=GEOMETRY_JEV_SCHEMAS[name]
    native_versions={'config':GEOMETRY_NATIVE_VERSION,'candidate_bundle':'jev_candidate_bundle_v17','decision_context':'jev_decision_context_v17','selection_result':'jev_selection_result_v17'}
    if name in native_versions and value.get('version')==native_versions[name]:
        name=GEOMETRY_NATIVE_SCHEMAS[name]
    order_versions={'config':GEOMETRY_ORDER_VERSION,'candidate_bundle':GEOMETRY_ORDER_BUNDLE,'decision_context':GEOMETRY_ORDER_CONTEXT,'selection_result':'jev_selection_result_v16'}
    if name in order_versions and value.get('version')==order_versions[name]:
        name=GEOMETRY_ORDER_SCHEMAS[name]
    run_versions={'config':GEOMETRY_RUN_VERSION,'candidate_bundle':GEOMETRY_RUN_BUNDLE,'decision_context':GEOMETRY_RUN_CONTEXT,'selection_result':'jev_selection_result_v15'}
    if name in run_versions and value.get('version')==run_versions[name]:
        name=GEOMETRY_RUN_SCHEMAS[name]
    geometry_versions={'config':GEOMETRY_VERSION,'candidate_bundle':GEOMETRY_BUNDLE,'decision_context':GEOMETRY_CONTEXT}
    if name in geometry_versions and value.get('version')==geometry_versions[name]:
        name=GEOMETRY_SCHEMAS[name]
    if name == 'selection_result' and value.get('version') == 'jev_jm_forced_selection_v1':
        name = 'jm_forced_selection_v1'
    if name in {"config", "candidate_bundle", "decision_context", "selection_result"}:
        for suffix in ("_v13", "_v12", "_v11", "_v10", "_v2", "_v3", "_v4", "_v5", "_v6", "_v7", "_v8", "_v9"):
            if str(value.get("version", "")).endswith(suffix):
                name += suffix
                break
    errors = sorted(schema_validator(name).iter_errors(value), key=lambda e: str(list(e.path)))
    if errors:
        error = errors[0]
        raise JevSelectError(f"invalid_{name}", f"/{'/'.join(map(str, error.path))}: {(error.message[:240] if error.validator not in ("anyOf", "oneOf") else "value does not match the versioned contract")}")


@dataclass(frozen=True)
class Snapshot:
    """A JSON-backed value: every read is independent of caller mutation."""
    _json: str

    @classmethod
    def from_dict(cls, value: dict):
        return cls(canonical(value))

    @property
    def data(self) -> dict:
        return json.loads(self._json)


class CandidateBundle(Snapshot):
    pass


class PublicPolicyContext(Snapshot):
    pass


class BusinessEvaluation(Snapshot):
    pass


class DecisionContext(Snapshot):
    pass


class MemorySnapshot(Snapshot):
    @classmethod
    def empty(cls):
        return cls.from_dict({"version": "memory_none_v1", "cards": []})


class MemoryQuery(Snapshot):
    pass


class RetrievalResult(Snapshot):
    pass

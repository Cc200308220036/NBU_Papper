"""E3h BED-BPP v1 component holdout v2 and offline development-only F-S audit."""
from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import dataclass
from decimal import Decimal
import hashlib
import importlib.util
import json
import math
from pathlib import Path

from . import dataset_packaging, episode, packaging_remote, packaging_runtime
from . import packaging_tier_e_e3_episode as e3
from . import packaging_tier_e_e3f_cross_source_diag as diag
from . import packaging_tier_e_e3f_step as step
from . import packaging_tier_e_memory as memory
from . import packaging_tier_e_probe as probe
from .contracts import digest
from .dataset_j4 import raw_items

BASE = "d49a57476136cc315943b8f83d99cba1eb14c626"
VERSION = "bed_bpp_v1_component_holdout_v2"
OUTPUT = diag.OUTPUTS / "EXP_TIER_E_20261210_E3H_BEDBPP_HOLDOUT_AUDIT"
HISTORY = diag.OUTPUTS / "JEV_JN4_20261105_01"
RAW = Path("raw/bed_bpp/bed-bpp_v1.json")
INPUT_SHA = {
    RAW: "6ecc91d92b9ce88de113ac66c45a450ac3eec303018f14cd73e4bd0eaf8eb3cc",
    HISTORY / "source_audit.json": "d5095679bd7a3eccfadb88e0535ffc9ebe84d54ac578d18f4d00651467189711",
    HISTORY / "near_duplicate_components.json": "a80e4feaaf6e0014f97c8555c40248ae9a2fab54e540e30954a473c4ef05c8f7",
    HISTORY / "split_manifest.json": "f958db86048639117af4c29394e977fc169857609f7dd73b18c2287f45e2c562",
}
SEED = 20261105
BANDS = ((14, 20), (21, 30), (31, 40))
EXPOSURE_COUNTS = {"TRAIN_DEV_OR_REAL_RUN": 64, "HISTORICAL_TEST": 62, "UNKNOWN_EXPOSURE": 3522}
FORMAL, DEVELOPMENT = "TIER_P_PERMANENT_HOLDOUT", "TIER_E_DEVELOPMENT_ONLY"
LOCAL_METHOD = "local_first_test_double"
# Historical baseline_4/D0002 C02 (0.74628125) to wall-touching C44 (0.73715010).
REFERENCE_WALL_SCORE_COST = Decimal("0.00913115")
LAYER = "controlled_heterogeneous"
DOC_SCOPE = {
    "claim": "within BED-BPP v1, disjoint from locally recorded exposed and historical-test components",
    "cross_dataset_generalization": "NOT_EVALUATED",
    "foundation_model_pretraining_exposure": "UNKNOWN",
    "unrecorded_project_exposure": "UNKNOWN",
    "packing_feasibility": "UNKNOWN",
    "top_load_capacity": "SYNTHETIC_FROZEN_TRAINING_PARAMETERS",
}


@dataclass(frozen=True)
class Component:
    component_id: str
    raw_keys: tuple[str, ...]
    identities: tuple[str, ...]
    exposure: str
    item_count: int

    @property
    def representative(self):
        return min(self.raw_keys)


def file_sha(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def load_corpus(repo):
    for rel, expected in INPUT_SHA.items():
        if file_sha(repo / rel) != expected:
            raise ValueError(f"Frozen BED-BPP input changed: {rel}")
    raw = diag.read_json(repo / RAW)
    audit = diag.read_json(repo / HISTORY / "source_audit.json")
    clusters = diag.read_json(repo / HISTORY / "near_duplicate_components.json")
    split = diag.read_json(repo / HISTORY / "split_manifest.json")
    rule = diag.read_json(repo / HISTORY / clusters["rule_ref"])
    if len(raw) != 10003 or len(audit["components"]) != 3648 or audit["counts"] != EXPOSURE_COUNTS:
        raise ValueError("Historical BED-BPP source audit denominator changed")
    if rule["version"] != "jev_source_admission_rule_v1" or "transitive union" not in rule["near_duplicate"]:
        raise ValueError("Historical clustering rule changed")
    membership = {}
    components = {}
    assignments = {row["component"]: row for row in split["assignments"]}
    for row in audit["components"]:
        cid = row["component"]
        keys = tuple(sorted(row["raw_keys"]))
        exposure = row["exposure_status"]
        recorded_use = set(row["evidence_statuses"]) & {"TRAIN_DEV_OR_REAL_RUN", "HISTORICAL_TEST"}
        if (cid in components or cid != min(keys) or sorted(clusters["components"][cid]) != list(keys)
                or assignments[cid]["exposure_status"] != exposure or
                (exposure == "UNKNOWN_EXPOSURE" and recorded_use)):
            raise ValueError(f"Inconsistent frozen component membership/exposure: {cid}")
        for key in keys:
            if key in membership or audit["descriptors"][key]["component"] != cid:
                raise ValueError(f"Inconsistent raw-key partition: {key}")
            membership[key] = cid
        length = audit["descriptors"][cid]["item_count"]
        if length != len(raw[cid]["item_sequence"]):
            raise ValueError(f"Frozen representative length changed: {cid}")
        components[cid] = Component(cid, keys, tuple(sorted(row["identities"])), exposure, length)
    if set(membership) != set(raw) or set(components) != set(clusters["components"]) or set(components) != set(assignments):
        raise ValueError("Incomplete frozen connected-component partition")
    if Counter(row.exposure for row in components.values()) != EXPOSURE_COUNTS:
        raise ValueError("Historical exposure counts changed")
    return raw, components, rule


def assert_isolation(formal_ids, development_ids, recorded_ids):
    formal, development = set(formal_ids), set(development_ids)
    if len(formal) != len(formal_ids) or len(development) != len(development_ids):
        raise ValueError("Duplicate component within pool")
    if formal & development or (formal | development) & recorded_ids:
        raise ValueError("Component isolation violated")


def split_components(components):
    """Apply one hash ordering per length band before any static or dynamic outcome."""
    formal, development, available = [], [], []
    historical = {row.component_id for row in components.values() if row.exposure != "UNKNOWN_EXPOSURE"}
    for lo, hi in BANDS:
        eligible = [row for row in components.values() if row.component_id not in historical
                    and lo <= row.item_count <= hi]
        eligible.sort(key=lambda row: (digest([SEED, row.component_id]), row.component_id))
        if len(eligible) < 6:
            raise ValueError(f"Insufficient eligible components in {lo}-{hi}")
        formal += eligible[:2]
        development += eligible[2:6]
        available.append({"band": [lo, hi], "eligible": len(eligible), "formal": 2, "development": 4})
    assert_isolation([row.component_id for row in formal], [row.component_id for row in development], historical)
    return formal, development, historical, available


def dimensions(row):
    return tuple(row[key] for key in ("length/mm", "width/mm", "height/mm"))


def ordered_rows(order):
    rows = raw_items(order)
    if [row["sequence"] for row in rows] != list(range(1, len(rows) + 1)):
        raise ValueError("Original arrival sequence is incomplete or ambiguous")
    return rows


def static_screen(rows, container):
    """Necessary arithmetic checks only; independent of all planner code."""
    length, width, height = (container[key] for key in ("length_mm", "width_mm", "max_height_mm"))
    total_volume, total_mass = Decimal(0), Decimal(0)
    dimension_failures, mass_failures, projection_failures = [], [], []
    for index, row in enumerate(rows, 1):
        dims = dimensions(row)
        mass = row["weight/kg"]
        if any(type(value) not in (int, float) or not math.isfinite(value) or value <= 0
               for value in (*dims, mass)):
            raise ValueError(f"Invalid original box geometry or mass at sequence {index}")
        l, w, h = dims
        if not (h <= height and ((l <= length and w <= width) or (w <= length and l <= width))):
            dimension_failures.append(index)
        if mass > container["max_payload_kg"]:
            mass_failures.append(index)
        if any(int(value) != value for value in dims):
            projection_failures.append(index)
        a, b, c = (Decimal(str(value)) for value in dims)
        total_volume += a * b * c
        total_mass += Decimal(str(mass))
    fits_volume = total_volume <= length * width * height
    fits_mass = total_mass <= Decimal(str(container["max_payload_kg"]))
    passed = not (dimension_failures or mass_failures) and fits_volume and fits_mass
    return {
        "static_screen_status": "STATIC_SCREEN_PASSED" if passed else "STATIC_SCREEN_FAILED",
        "item_dimension_failure_ordinals": dimension_failures, "item_payload_failure_ordinals": mass_failures,
        "total_volume_mm3": float(total_volume), "total_mass_kg": float(total_mass),
        "volume_within_container": fits_volume, "payload_within_container": fits_mass,
        "legacy_dimension_precision_conflict_ordinals": projection_failures,
        "feasibility_status": "UNKNOWN",
    }


def manifest_entry(component, raw, container):
    order = raw[component.representative]
    rows = ordered_rows(order)
    if len(rows) != component.item_count:
        raise ValueError("Representative length changed")
    hashes = {key: digest(raw[key]) for key in component.raw_keys}
    return {
        "component_id": component.component_id,
        "historical_exposure_status": component.exposure,
        "representative_raw_key": component.representative,
        "component_member_raw_keys": list(component.raw_keys),
        "component_member_order_digests": hashes,
        "component_digest": digest([component.component_id, hashes, component.identities]),
        "representative_order_digest": hashes[component.representative],
        "arrival_digest": digest(rows), "items": len(rows),
        "rank_hash": digest([SEED, component.component_id]),
        "static_necessary_conditions": static_screen(rows, container),
    }


def prepare(repo):
    raw, components, rule = load_corpus(repo)
    formal, development, historical, available = split_components(components)
    spec = dataset_packaging.packaging_spec()
    src_config = diag.read_json(repo / "semantic_pallet_dataset_v1/configs/mvd_v0.1.json")
    shared = {
        "version": VERSION, "base_git_commit": BASE, "scope": DOC_SCOPE,
        "source_inputs_sha256": {path.as_posix(): sha for path, sha in INPUT_SHA.items()},
        "source_audit_counts": EXPOSURE_COUNTS, "near_duplicate_rule": rule["near_duplicate"],
        "seed": SEED, "hash_rule": "canonical SHA-256([20261105, component_id]); tie-break component_id",
        "representative_rule": "smallest raw key of complete transitive component",
        "allocation": "once per band: hash ranks 1-2 formal, 3-6 permanent development; no replacement",
        "bands": available, "recorded_exposure_and_test_component_ids": sorted(historical),
        "packaging_seed": spec["seed"], "frozen_training_calibration": spec["calibration"],
        "layer": LAYER, "container": src_config["container"],
    }
    manifests = {
        pool: shared | {"pool": pool, "permanent": True, "orders": [
            manifest_entry(row, raw, src_config["container"]) for row in values
        ]}
        for pool, values in ((FORMAL, formal), (DEVELOPMENT, development))
    }
    formal_manifest = manifests[FORMAL]
    planned_boxes = sum(row["items"] for row in formal_manifest["orders"])
    formal_manifest["future_budget"] = {
        "sources": 6, "methods": 6, "variants": 1, "repeats": 1,
        "natural_slots": 36, "remote_slots": 24, "sum_order_items": planned_boxes,
        "conservative_send_upper_bound": 4 * planned_boxes,
        "formula": "4 remote methods × sum of complete order lengths",
        "authorized_now": 0, "executed_now": 0, "formal_slots_executed": 0,
    }
    formal_manifest["access_policy"] = "static metadata, hashes and necessary arithmetic only"
    manifests[DEVELOPMENT]["access_policy"] = "offline diagnostics only; excluded from future Tier-P test"
    return manifests, raw, components, spec, src_config


def authorize_development(component_id, manifests):
    formal = [row["component_id"] for row in manifests[FORMAL]["orders"]]
    development = [row["component_id"] for row in manifests[DEVELOPMENT]["orders"]]
    history = set(manifests[DEVELOPMENT]["recorded_exposure_and_test_component_ids"])
    assert_isolation(formal, development, history)
    if component_id not in development:
        raise ValueError("Replay forbidden outside the permanent Tier-E development pool")


def load_normalizer(repo):
    path = repo / "semantic_pallet_dataset_v1/scripts/build_dataset.py"
    spec = importlib.util.spec_from_file_location("e3h_existing_bed_bpp_normalizer", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def development_task(entry, order, spec, src_cfg, weight_classes, normalizer):
    task_id = "E3H_DEV_" + entry["component_id"]
    items = []
    for index, source in enumerate(ordered_rows(order), 1):
        row = normalizer.normalize_source_item(
            source, src_cfg["dataset_seed"], src_cfg["geometry_ood"]["height_threshold_mm"],
        )
        if tuple(row["dimensions"]) != dimensions(source) or row["mass_kg"] != source["weight/kg"]:
            raise ValueError("Legacy projection would alter frozen geometry or mass")
        mass = row["mass_kg"]
        weight_class = ("light" if mass <= weight_classes["light_max"] else
                        "medium" if mass <= weight_classes["medium_max"] else "heavy")
        original = normalizer.public_item(row | {"item_id": f"item_{index:02d}", "weight_class": weight_class})
        sku = row["source_article_id"]
        setting = spec["layers"][LAYER]
        profile = dataset_packaging.profile_for(spec, sku, setting)
        capacity = profile["capacity_kg"] * setting["capacity_factor"]
        items.append(original | {
            "sku_id": sku, "packaging_profile_id": f"{profile['id']}_x{setting['capacity_factor']}",
            "stackable": profile["stackable"], "top_load_limit_kg_synthetic": capacity,
            "max_top_load_kg": capacity, "effective_top_permission_kg": capacity if profile["stackable"] else 0,
            "physical_provenance": "BED-BPP original sizes and masses; measurement provenance unverified",
            "capacity_provenance": "controlled_synthetic_experimental", "original_physical": original,
        })
    envelope = {
        "version": dataset_packaging.VERSION, "task_id": task_id, "scenario_id": task_id,
        "source_group_id": "BEDBPP_COMPONENT_" + entry["component_id"],
        "source_order_key": entry["representative_raw_key"],
        "source_order_id": str(order["properties"]["id"]),
        # The legacy task validator requires this internal adapter label. The v2
        # dev manifest authorizes the run and the legacy label is never persisted.
        "partition": "train", "layer": LAYER, "mode": "controlled_packaging",
        "buffer_capacity": spec["buffer_capacity"], "candidate_limits": spec["candidate_limits"],
        "container": src_cfg["container"], "arrival_order": [item["item_id"] for item in items],
        "mass_distribution": spec["mass_distribution"], "centroid_model": spec["centroid_model"],
        "geometry_contract_version": "jev_packaging_geometry_v1", "regions": [], "rules": [],
        "items": items, "feasibility_status": "UNKNOWN",
        "static_screen_status": entry["static_necessary_conditions"]["static_screen_status"],
        "witness": {"status": "NOT_AVAILABLE", "candidate_reachability": "NOT_RUN", "online_solvability": "NOT_RUN"},
        "runtime_compatibility": "NOT_RUN_TARGET_TWO_REQUIRED",
    }
    task = packaging_runtime.runtime_task(envelope)
    task["partition"] = "dev"
    return task


def pair_details(event, opportunity):
    ctx = event["context"]
    state = ctx["model_state"]
    enriched = probe.enrich_public_criteria_with_2d_floor_features(state, ctx["criteria"])
    baseline = opportunity["baseline_label"]
    details = []
    for low, high in opportunity["v2_stable_floor_pairs"]:
        lo, hi = enriched[low], enriched[high]
        lo_score = lo["features"]["geometry_score"]
        hi_score = hi["features"]["geometry_score"]
        score_delta = Decimal(str(hi_score)) - Decimal(str(lo_score))
        low_wall = lo["features"]["min_wall_clearance_mm"]
        high_wall = hi["features"]["min_wall_clearance_mm"]
        lo_fit = opportunity["actions"][low]["fit_ids"]
        hi_fit = opportunity["actions"][high]["fit_ids"]
        details.append({
            "dominated": low, "improvement": high, "pick_object": hi["pick_object"],
            "yaw_deg": hi["pose"]["yaw_deg"], "geometry_scores": [lo_score, hi_score],
            "geometry_score_delta_improvement_minus_dominated": float(score_delta),
            "wall_clearance_mm": [low_wall, high_wall], "wall_touching_improvement": high_wall == 0,
            "fit_ids": [lo_fit, hi_fit], "additional_fit_ids": sorted(set(hi_fit) - set(lo_fit)),
            "baseline_was_dominated": low == baseline,
            "baseline_like_geometry": high_wall == 0 and low_wall > 0 and score_delta >= -REFERENCE_WALL_SCORE_COST,
        })
    return details


def audit_event(event, library, config, tags):
    ctx = event.get("context")
    row = {"decision_id": event["decision_id"], "route": event.get("route"),
           "event": event["event"], "reason": event.get("reason"), "gate_hit": False,
           "legal_trigger": False, "reference_action_opportunity": False, "baseline_like_opportunity": False}
    if ctx is None:
        return row | {"classification": "NO_PUBLIC_CONTEXT"}
    state, criteria = ctx["model_state"], ctx["criteria"]
    geometry = memory.floor_geometry_competitiveness(criteria)
    row.update({
        "geometry": geometry, "state_digest": digest(event["before"]),
        "pool_digest": event["bundle"]["selectable_digest"], "pool_size": len(criteria),
        "display_mapping_digest": digest(ctx["display_mapping"]),
        "monitor_status": (event.get("monitor") or {}).get("status"),
    })
    if event["route"] != "CHOICE_REQUIRED":
        return row | {"classification": event["route"]}
    query = memory.query_from_online_public(state, criteria, route=event["route"])
    _, receipt = memory.retrieve_experience(query, library, config, excluded_sources=tags, public_criteria=criteria)
    strict = query["structural_indicators"]["fs_strict_pair_count"]
    row.update({"strict_pairs": strict, "gate_hit": receipt["injection_nonempty"],
                "classification": receipt["gate_outcome"], "cards": receipt["selected_card_ids"],
                "card_evaluations": receipt["candidates"]})
    if not row["gate_hit"]:
        return row
    if any(card["source_excluded"] or not card["tradeoff_ok"] or not card["stage_ok"]
           for card in receipt["candidates"] if card["card_id"] in receipt["selected_card_ids"]):
        raise ValueError("Invalid gated retrieval hit")
    if not event.get("selection") or not event["selection"].get("selected_display_id"):
        return row | {"classification": "GATE_HIT_SELECTION_UNAVAILABLE"}
    opportunity = diag.audit_opportunity(event, strict)
    pairs = pair_details(event, opportunity)
    return row | {
        "classification": "LEGAL_TRIGGER" if pairs else "GATE_HIT_NO_V2_LEGAL_PAIR",
        "legal_trigger": bool(pairs),
        "reference_action_opportunity": opportunity["baseline_has_v2_legal_strict_alternative"],
        "baseline_like_opportunity": any(pair["baseline_was_dominated"] and pair["baseline_like_geometry"] for pair in pairs),
        "baseline_like_geometry_in_pool": any(pair["baseline_like_geometry"] for pair in pairs),
        "visible_buffer": [{"box": box["object_id"], "dimensions_mm": box["dimensions_mm"], "mass_kg": box["mass_kg"]}
                           for box in state["available_objects"]],
        "baseline_label": opportunity["baseline_label"],
        "baseline_is_floor": opportunity["baseline_is_floor"],
        "strict_actions": opportunity["actions"], "v2_legal_pairs": pairs,
    }


def replay_development(repo, manifests, raw, components, spec, src_config):
    library = memory.build_default_tier_e_library(repo)
    gate = diag.retrieval_config(.86) | {"max_upper_geometry_advantage": 0.0}
    dev = manifests[DEVELOPMENT]
    identity = digest(dev)
    normalizer = load_normalizer(repo)
    weight_classes = diag.read_json(repo / "semantic_pallet_dataset_v1/statistics/dataset_summary.json")[
        "weight_class_thresholds_kg"]
    historical = set(dev["recorded_exposure_and_test_component_ids"])
    excluded_identities = {alias for cid in historical for alias in components[cid].identities}
    active_cards, _ = memory._select_library_cards(library, gate["library_scope"])
    if any(card["private_provenance"]["original_order"] not in excluded_identities for card in active_cards):
        raise ValueError("Experience card source is outside the archived exclusion set")
    orders = []
    for entry in dev["orders"]:
        cid = entry["component_id"]
        authorize_development(cid, manifests)
        component = components[cid]
        tags = sorted(set(component.identities) | {cid, f"BEDBPP_COMPONENT_{cid}"}
                      | {f"SG_{alias}" for alias in component.identities})
        if any(set(tags) & e3._card_source_tags(card) for card in active_cards):
            raise ValueError("Development component intersects an active F-S card")
        task = development_task(entry, raw[entry["representative_raw_key"]], spec, src_config,
                                weight_classes, normalizer)
        runtime = packaging_remote.load_remote_config(data_identity=identity, task_digest=digest(task), enabled=True)
        if runtime["per_object_top_k"] != 16 or runtime["display_order_seed"] != probe.DEFAULT_DISPLAY_ORDER_SEED:
            raise ValueError("Frozen candidate or presentation configuration changed")
        result = episode.run_episode(task, diag.LocalSelector(LOCAL_METHOD), runtime,
                                     job_id=task["task_id"], method="jev_no_memory")
        events = [event for event in result["events"] if event.get("decision_id")]
        rows = [audit_event(event, library, gate, tags) for event in events]
        orders.append({
            "component_id": cid, "planned_items": entry["items"], "placed_items": result["final_state"]["placed_count"],
            "termination": result["checkpoint"]["reason"], "task_digest": digest(task), "steps": rows,
        })
    return orders, gate, library["library_digest"]


def summarize(orders):
    rows = [row for order in orders for row in order["steps"]]
    choices = sum(row["route"] == "CHOICE_REQUIRED" for row in rows)
    legal = sum(row["legal_trigger"] for row in rows)
    hit_orders = sum(any(row["legal_trigger"] for row in order["steps"]) for order in orders)
    clear_orders = [next(row["decision_id"] for row in order["steps"] if row["baseline_like_opportunity"])
                    for order in orders if any(row["baseline_like_opportunity"] for row in order["steps"])]
    meeting = clear_orders[:3] if len(clear_orders) >= 2 else []
    return {
        "planned_orders": len(orders), "decision_steps": len(rows), "choice_required_steps": choices,
        "gate_hits": sum(row["gate_hit"] for row in rows),
        "legal_triggers": legal, "legal_trigger_rate_all_steps": legal / len(rows) if rows else None,
        "legal_trigger_rate_choice_steps": legal / choices if choices else None,
        "legal_trigger_orders": hit_orders, "legal_trigger_order_rate": hit_orders / len(orders) if orders else None,
        "zero_legal_trigger_orders": len(orders) - hit_orders,
        "baseline_like_geometry_in_pool": sum(row.get("baseline_like_geometry_in_pool", False) for row in rows),
        "baseline_like_reference_opportunity_steps": sum(row["baseline_like_opportunity"] for row in rows),
        "baseline_like_reference_opportunity_orders": len(clear_orders),
        "step_classifications": dict(Counter(row["classification"] for row in rows)),
        "terminations": dict(Counter(order["termination"] for order in orders)),
        "candidate_fast_fail_steps": meeting, "would_require_separate_send_authorization": 6 * len(meeting),
    }


def render(report, formal):
    counts = report["summary"]
    audit = report["isolation"]
    budget = formal["future_budget"]
    failures = sum(row["static_necessary_conditions"]["static_screen_status"] == "STATIC_SCREEN_FAILED"
                   for row in formal["orders"])
    lines = [
        "# E3h BED-BPP v1 双池冻结与 F-S 体检",
        "",
        f"协议 `{VERSION}`，基线 `{BASE[:9]}`，仅衡量 BED-BPP v1 语料内的组件级留出。"
        "旧 UNKNOWN_EXPOSURE 原样保留，未登记的项目使用及基础模型预训练曝光均为 UNKNOWN。"
        "使用原始完整到货序列与记录质量，实测履历未独立认证。包装承载为训练冻结的合成属性，可行性 UNKNOWN。",
        "",
        f"旧 90% 近重复传递组件覆盖 10,003 单。排除 64 暴露及 62 历史测试组件后，"
        f"对 3,522 个历史未知组件按既有种子 {SEED} 在三档内哈希排序。每档前两单永久留出、"
        "随后四单永久开发。静态结果和回放表现均未参与抽样，失败留在分母。",
        "",
        f"正式池 6 单仅做静态必要条件检查，{failures} 单未通过。正式池、开发池相交 "
        f"{audit['formal_development_intersection']}，与历史组件相交 "
        f"{audit['selected_historical_intersection']}。正式池派发轨迹/候选枚举均为 0。"
        f"未来 36 槽中 24 个远程槽，保守上限 `4 × {budget['sum_order_items']} = "
        f"{budget['conservative_send_upper_bound']}`；尚未授权执行。本次 0 模型调用、0 凭证读取及 0 网络请求。",
        "",
        "## 开发池轨迹与合法触发",
        "",
        f"12 单经公共候选器 top_k=16 与固定 `{LOCAL_METHOD}` 回放。"
        "`max_upper_geometry_advantage=0.00`，Gate-2 0.86，严格排同源。"
        "门控只读公开状态，轨迹仍由本地参考策略选择。合法触发要求门控命中，并且存在"
        "同箱同朝向地板可放集合严格包含、两动作均通过公共检查且选后 v2 STABLE 的候选对。"
        "候选对是选后独立离线评估，结果不回流到选择器或门控。",
        "",
        f"共 {counts['decision_steps']} 个决策步（含单候选、空池和失败），其中 {counts['choice_required_steps']} "
        f"个多候选步。门控命中 {counts['gate_hits']} 步，合法触发 {counts['legal_triggers']} 步，"
        f"{counts['legal_trigger_orders']}/12 单有触发，{counts['zero_legal_trigger_orders']}/12 单无触发。"
        f"全步触发率 {(counts['legal_trigger_rate_all_steps'] or 0):.1%}，"
        f"多候选步触发率 {(counts['legal_trigger_rate_choice_steps'] or 0):.1%}。",
        "",
        "| 开发组件 | 放入 / 完整订单 | 决策步 | 门控 / 合法触发 | 终止 |",
        "|---|---:|---:|---:|---|",
    ]
    for order in report["development_orders"]:
        states = order["steps"]
        lines.append(f"| {order['component_id']} | {order['placed_items']}/{order['planned_items']} | "
                     f"{len(states)} | {sum(row['gate_hit'] for row in states)} / "
                     f"{sum(row['legal_trigger'] for row in states)} | {order['termination']} |")
    lines.extend([
        "",
        f"以历史 `baseline_4/D0002` 为参照。明确机会要求合法候选对的优位碰墙、劣位离墙，"
        f"优位几何分损失不超过 {REFERENCE_WALL_SCORE_COST}，并且固定参考实际选了劣位。"
        f"池内有类似几何的步数为 {counts['baseline_like_geometry_in_pool']}，"
        f"参考动作同时满足的有 {counts['baseline_like_reference_opportunity_steps']} 步，"
        f"分布在 {counts['baseline_like_reference_opportunity_orders']} 单。逐步几何、卡片收据、"
        "地板对分差、剩余可见箱及 v2 检查见 [metrics.json](metrics.json)。",
        "",
    ])
    steps = counts["candidate_fast_fail_steps"]
    if steps:
        lines.append(f"建议另行审批开发池单步 Fast-Fail。按冻结单序每组件取首个明确机会，"
                     f"选 {len(steps)} 步，各做两臂 × 3 重复，上限 {6 * len(steps)} 次，零重试。"
                     "先看首步严格翻盘，依据结果再决定是否启用正式评估。")
    else:
        lines.append("本轮未形成至少两个不同开发组件的明确机会。建议保留正式留出池的冻结状态，"
                     "暂不为当前开发池启动 2–3 步付费 Fast-Fail。准备下一步时应保留负例并报告触发不足。")
    lines.append("正式清单 [pool1_tier_p_holdout.json](pool1_tier_p_holdout.json)，"
                 "开发清单 [pool2_tier_e_development.json](pool2_tier_e_development.json)。")
    return "\n".join(lines) + "\n"


def run(repo, output):
    with step.offline() as counters:
        manifests, raw, components, spec, src_cfg = prepare(repo)
        formal = manifests[FORMAL]
        dev = manifests[DEVELOPMENT]
        formal_ids = {row["component_id"] for row in formal["orders"]}
        dev_ids = {row["component_id"] for row in dev["orders"]}
        historical = set(dev["recorded_exposure_and_test_component_ids"])
        if (len(formal_ids), len(dev_ids), len(historical)) != (6, 12, 126):
            raise ValueError("Pool or history denominator drift")
        output.mkdir(parents=True)
        probe._atomic_write_json(output / "pool1_tier_p_holdout.json", formal)
        probe._atomic_write_json(output / "pool2_tier_e_development.json", dev)
        orders, gate, library_digest = replay_development(repo, manifests, raw, components, spec, src_cfg)
        replayed = [order["component_id"] for order in orders]
        assert_isolation(list(formal_ids), replayed, historical)
        if set(replayed) != dev_ids:
            raise ValueError("Development replay did not account for every frozen component")
        if any(file_sha(repo / path) != expected for path, expected in INPUT_SHA.items()):
            raise ValueError("Frozen inputs altered during audit")
        report = {
            "version": VERSION, "base_git_commit": BASE, "scope": DOC_SCOPE,
            "manifests": {pool: digest(manifest) for pool, manifest in manifests.items()},
            "isolation": {"formal_development_intersection": len(formal_ids & dev_ids),
                          "selected_historical_intersection": len((formal_ids | dev_ids) & historical),
                          "formal_replay_intersection": len(formal_ids & set(replayed)),
                          "formal_strategy_dispatches": 0, "formal_candidate_enumerations": 0,
                          "proof": "only authorized development components enter runtime/candidate dispatch",
                          "development_replayed_components": replayed},
            "policy": LOCAL_METHOD, "per_item_top_k": 16, "gate_config": gate, "library_digest": library_digest,
            "api_calls": 0, "offline_guard": dict(counters),
            "summary": summarize(orders), "development_orders": orders,
        }
        probe._atomic_write_json(output / "metrics.json", report)
        probe._atomic_write_text(output / "diagnosis.md", render(report, formal))
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-root", type=Path, default=Path.cwd())
    parser.add_argument("--output", type=Path, default=OUTPUT)
    args = parser.parse_args(argv)
    repo = args.repo_root.resolve()
    output = (repo / args.output).resolve()
    if output.exists():
        parser.error("Choose a new output directory to preserve the frozen manifests.")
    report = run(repo, output)
    print(json.dumps({"offline_guard": report["offline_guard"], "summary": report["summary"]}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

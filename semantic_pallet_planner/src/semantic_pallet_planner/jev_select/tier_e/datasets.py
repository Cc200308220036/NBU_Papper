"""Shared BED-BPP pool manifest loading, isolation checks, task materialization, and prefix replay."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import mmap
from pathlib import Path
import re
from typing import Any, Collection

from .. import dataset_packaging, episode, packaging_remote, packaging_runtime, selector
from ..contracts import JevSelectError, digest
from ..dataset_j4 import raw_items

RAW_BEDBPP_REL = Path("raw/bed_bpp/bed-bpp_v1.json")
POOL2_MANIFEST_REL = Path(
    "semantic_pallet_planner/outputs/EXP_TIER_E_20261210_E3H_BEDBPP_HOLDOUT_AUDIT/pool2_tier_e_development.json"
)
FORMAL_POOL_TAG = "TIER_P_PERMANENT_HOLDOUT"
DEV_POOL_TAG = "TIER_E_DEVELOPMENT_ONLY"
DEFAULT_LAYER = "controlled_heterogeneous"
DEFAULT_LOCAL_METHOD = "local_first_test_double"
LOCAL_GEOMETRY_METHODS = frozenset({"local_geometry", "local_geometry_test_double"})
LOCAL_FIRST_METHODS = frozenset({"local_first", "local_first_test_double"})
DEFAULT_DISPLAY_ORDER_SEED = 20261102
_KEY_PREFIX = re.compile(rb',\s*"\d{8}":\s*\{"item_sequence":')


class _PrefixCaptured(Exception):
    """Internal signal raised once the target decision prefix is captured."""


def _require(condition: bool, code: str, detail: str = "") -> None:
    if not condition:
        raise JevSelectError(code, detail)


def file_sha256(path: Path) -> str:
    """Compute streaming SHA-256 hex digest of a file."""
    hasher = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def assert_disjoint_pools(
    formal_ids: Collection[str], development_ids: Collection[str], exposed_ids: Collection[str]
) -> None:
    """Guarantee strict source-group separation across formal, development, and exposed pools."""
    formal, dev, exposed = set(formal_ids), set(development_ids), set(exposed_ids)
    _require(not (formal & dev), "FORMAL_DEVELOPMENT_OVERLAP", str(sorted(formal & dev)))
    _require(not (formal & exposed), "FORMAL_EXPOSED_OVERLAP", str(sorted(formal & exposed)))
    _require(not (dev & exposed), "DEVELOPMENT_EXPOSED_OVERLAP", str(sorted(dev & exposed)))


def load_pool_manifest(
    repo: Path,
    rel_path: Path = POOL2_MANIFEST_REL,
    *,
    expected_pool: str = DEV_POOL_TAG,
    expected_sha256: str | None = None,
    allow_formal_holdout: bool = False,
) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    """Load and validate a sealed pool manifest; blocks Pool 1 unless explicitly authorized."""
    if not allow_formal_holdout and any(p.lower().startswith("pool1") for p in rel_path.parts):
        raise JevSelectError("POOL1_ACCESS_FORBIDDEN", str(rel_path))
    full_path = repo / rel_path
    if expected_sha256 is not None:
        actual = file_sha256(full_path)
        _require(actual == expected_sha256, "SEALED_MANIFEST_SHA_MISMATCH", actual)
    manifest = json.loads(full_path.read_text(encoding="utf-8"))
    pool_tag = str(manifest.get("pool", ""))
    if not allow_formal_holdout and pool_tag == FORMAL_POOL_TAG:
        raise JevSelectError("POOL1_ACCESS_FORBIDDEN", pool_tag)
    if expected_pool:
        _require(pool_tag == expected_pool, "UNEXPECTED_POOL_TAG", pool_tag)
    entries = {str(row["component_id"]): row for row in manifest.get("orders", [])}
    _require(len(entries) == len(manifest.get("orders", [])), "DUPLICATE_COMPONENT_IN_MANIFEST")
    return manifest, entries


def decode_authorized_bedbpp_order(
    corpus_path: Path, entry: dict[str, Any], *, allowed_keys: Collection[str]
) -> dict[str, Any]:
    """Seek and decode one allowlisted BED-BPP order via mmap without deserializing the corpus."""
    key, cid, allowed = str(entry["representative_raw_key"]), str(entry["component_id"]), set(allowed_keys)
    _require(key in allowed and cid in allowed, "UNAUTHORIZED_RAW_ORDER", key)
    marker = f'"{key}": {{"item_sequence":'.encode("utf-8")
    with corpus_path.open("rb") as stream, mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ) as data:
        start = data.find(marker)
        _require(start >= 0 and data.find(marker, start + len(marker)) == -1, "AMBIGUOUS_OR_MISSING_RAW_ORDER", key)
        following = _KEY_PREFIX.search(data, start + len(marker))
        end = following.start() if following else len(data)
        order, _ = json.JSONDecoder().raw_decode(data[start + len(key) + 4 : end].decode("utf-8"))
    expected_digest = entry.get("representative_order_digest")
    if expected_digest is not None:
        _require(digest(order) == expected_digest, "AUTHORIZED_RAW_ORDER_DIGEST_CHANGED", key)
    return order


def _load_bedbpp_normalizer(repo: Path) -> Any:
    path = repo / "semantic_pallet_dataset_v1/scripts/build_dataset.py"
    spec = importlib.util.spec_from_file_location("tier_e_bedbpp_normalizer", path)
    _require(spec is not None and spec.loader is not None, "MISSING_BEDBPP_NORMALIZER", str(path))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def build_bedbpp_packaging_task(
    repo: Path,
    entry: dict[str, Any],
    order: dict[str, Any],
    *,
    task_prefix: str = "E3H_DEV_",
    partition: str = "dev",
    layer: str = DEFAULT_LAYER,
) -> dict[str, Any]:
    """Materialize a runtime packaging task from an authorized BED-BPP order using frozen parameters."""
    rows = raw_items(order)
    _require([row["sequence"] for row in rows] == list(range(1, len(rows) + 1)), "INVALID_ARRIVAL_SEQUENCE")
    src_cfg = json.loads((repo / "semantic_pallet_dataset_v1/configs/mvd_v0.1.json").read_text(encoding="utf-8"))
    w_thresh = json.loads(
        (repo / "semantic_pallet_dataset_v1/statistics/dataset_summary.json").read_text(encoding="utf-8")
    )["weight_class_thresholds_kg"]
    spec = dataset_packaging.packaging_spec()
    setting, normalizer = spec["layers"][layer], _load_bedbpp_normalizer(repo)
    items: list[dict[str, Any]] = []
    for index, source in enumerate(rows, 1):
        norm = normalizer.normalize_source_item(
            source, src_cfg["dataset_seed"], src_cfg["geometry_ood"]["height_threshold_mm"]
        )
        dims = tuple(source[k] for k in ("length/mm", "width/mm", "height/mm"))
        _require(tuple(norm["dimensions"]) == dims and norm["mass_kg"] == source["weight/kg"], "NORMALIZER_ALTERED_PHYSICS")
        mass = norm["mass_kg"]
        w_cls = "light" if mass <= w_thresh["light_max"] else ("medium" if mass <= w_thresh["medium_max"] else "heavy")
        original = normalizer.public_item(norm | {"item_id": f"item_{index:02d}", "weight_class": w_cls})
        sku = norm["source_article_id"]
        profile = dataset_packaging.profile_for(spec, sku, setting)
        capacity = profile["capacity_kg"] * setting["capacity_factor"]
        items.append(original | {
            "sku_id": sku, "packaging_profile_id": f"{profile['id']}_x{setting['capacity_factor']}",
            "stackable": profile["stackable"], "top_load_limit_kg_synthetic": capacity,
            "max_top_load_kg": capacity, "effective_top_permission_kg": capacity if profile["stackable"] else 0,
            "physical_provenance": "BED-BPP original sizes and masses; measurement provenance unverified",
            "capacity_provenance": "controlled_synthetic_experimental", "original_physical": original,
        })
    task_id = f"{task_prefix}{entry['component_id']}"
    envelope = {
        "version": dataset_packaging.VERSION, "task_id": task_id, "scenario_id": task_id,
        "source_group_id": f"BEDBPP_COMPONENT_{entry['component_id']}",
        "source_order_key": entry["representative_raw_key"], "source_order_id": str(order["properties"]["id"]),
        "partition": "train", "layer": layer, "mode": "controlled_packaging",
        "buffer_capacity": spec["buffer_capacity"], "candidate_limits": spec["candidate_limits"],
        "container": src_cfg["container"], "arrival_order": [item["item_id"] for item in items],
        "mass_distribution": spec["mass_distribution"], "centroid_model": spec["centroid_model"],
        "geometry_contract_version": "jev_packaging_geometry_v1", "regions": [], "rules": [], "items": items,
        "feasibility_status": "UNKNOWN",
        "static_screen_status": entry["static_necessary_conditions"]["static_screen_status"],
        "witness": {"status": "NOT_AVAILABLE", "candidate_reachability": "NOT_RUN", "online_solvability": "NOT_RUN"},
        "runtime_compatibility": "NOT_RUN_TARGET_TWO_REQUIRED",
    }
    task = packaging_runtime.runtime_task(envelope)
    task["partition"] = partition
    return task


class LocalBaselineSelector:
    """Deterministic local selector for reproducible offline prefix replay."""

    def __init__(self, method: str = DEFAULT_LOCAL_METHOD):
        _require(method in (LOCAL_GEOMETRY_METHODS | LOCAL_FIRST_METHODS), "UNKNOWN_LOCAL_BASELINE_METHOD", str(method))
        self.method = method

    def select(self, context: Any, *, decision_id: str) -> dict[str, Any]:
        del decision_id
        label = (
            selector.baseline_label(context, "shared_geometry")
            if self.method in LOCAL_GEOMETRY_METHODS
            else min(context.data["criteria"])
        )
        return selector.result(context, status="selected", source="test_double", label=label)


def replay_decision_prefix(
    task: dict[str, Any], *, data_identity: str, ordinal: int,
    local_method: str = DEFAULT_LOCAL_METHOD, stability_enabled: bool = True,
    expected_top_k: int = 16, expected_display_seed: int = DEFAULT_DISPLAY_ORDER_SEED,
) -> dict[str, Any]:
    """Deterministically replay a task to decision ordinal Dxxxx and capture its decision event."""
    decision_id = f"{task['task_id']}_D{ordinal:04d}"
    cfg = packaging_remote.load_remote_config(data_identity=data_identity, task_digest=digest(task), enabled=stability_enabled)
    _require(cfg["per_object_top_k"] == expected_top_k and cfg["display_order_seed"] == expected_display_seed, "CANDIDATE_OR_DISPLAY_CONFIG_CHANGED")
    captured: dict[str, Any] = {}

    def hook(phase: str, event: dict[str, Any]) -> None:
        if phase == "decision_ready" and event["decision_id"] == decision_id:
            _require(event["route"] == "CHOICE_REQUIRED", "FROZEN_ROUTE_CHANGED", decision_id)
            captured.update(event)
            raise _PrefixCaptured()

    try:
        episode.run_episode(task, LocalBaselineSelector(local_method), cfg, job_id=task["task_id"], method="jev_no_memory", hook=hook)
    except _PrefixCaptured:
        return captured
    raise JevSelectError("FROZEN_PREFIX_NOT_REACHED", decision_id)

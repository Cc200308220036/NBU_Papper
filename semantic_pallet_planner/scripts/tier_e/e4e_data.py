"""Read the sealed E4d reference and decode only its authorized Pool-2 entries."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import sys

from semantic_pallet_planner.jev_select.config import generator_config_for
from semantic_pallet_planner.jev_select.contracts import digest
from semantic_pallet_planner.jev_select.stability.monitor import load_monitor_config
from semantic_pallet_planner.jev_select.tier_e import (
    POOL2_MANIFEST_REL, RAW_BEDBPP_REL, build_bedbpp_packaging_task,
    decode_authorized_bedbpp_order, file_sha256, load_pool_manifest,
)
from semantic_pallet_planner.jev_select.tier_e.m5_policy import ONE, TWO

OUTPUTS = Path("semantic_pallet_planner/outputs")
REFERENCE = OUTPUTS / "EXP_TIER_E_20261213_E4D_M5_TOPDOWN_CLEARANCE_OFFLINE/metrics.json"
REFERENCE_SHA = "2e5318930e166c2012b13448b6c73ea714a15aaa095a7170513fd558f6f55d46"
POOL_SHA = "cd820c624f38ba53f43ad11ea9bc2d4b686a8aa157f1080f746cd5afa6ca0f0f"


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


class PoolBoundary:
    def __init__(self, repo):
        self.raw = (repo / RAW_BEDBPP_REL).resolve()
        self.active = self.decoding = False
        self.opens = self.blocked = 0
        self.decoded = []

    @contextmanager
    def protect(self):
        sys.addaudithook(self.audit)
        self.active = True
        try:
            yield self
        finally:
            self.active = False

    def audit(self, event, args):
        if not self.active or event not in ("open", "os.listdir", "os.scandir"):
            return
        if not isinstance(args[0], (str, bytes, os.PathLike)):
            return
        path = Path(os.fsdecode(args[0]))
        resolved = path.resolve()
        if any("p1_holdout" in part.lower() or part.lower().startswith("tier_p_12_manifest")
               for candidate in (path, resolved) for part in candidate.parts):
            self.blocked += 1
            raise PermissionError("Tier-P holdout access blocked")
        if resolved == self.raw:
            if event != "open" or not self.decoding:
                self.blocked += 1
                raise PermissionError("Corpus access requires an authorized Pool-2 key")
            self.opens += 1

    def decode(self, cid, entries):
        require(cid in entries and entries[cid]["representative_raw_key"] == cid
                and cid not in self.decoded, "Unexpected Pool-2 key")
        self.decoding = True
        try:
            order = decode_authorized_bedbpp_order(self.raw, entries[cid], allowed_keys=entries.keys())
        finally:
            self.decoding = False
        self.decoded.append(cid)
        return order


def reference(repo):
    path = repo / REFERENCE
    require(file_sha256(path) == REFERENCE_SHA, "E4d metrics digest changed")
    archive = read(path)
    rows = {(r["cid"], r["arm"]): r for r in archive["rows"] if r["arm"] in (ONE, TWO)}
    frozen = archive["config"]
    require(archive["pool_sha256"] == POOL_SHA and len(frozen["task_digests"]) == 12
            and set(rows) == {(cid, arm) for cid in frozen["task_digests"] for arm in (ONE, TWO)},
            "E4d denominator or pool changed")
    return frozen, rows


def inputs(repo, boundary, frozen):
    manifest, entries = load_pool_manifest(repo, POOL2_MANIFEST_REL, expected_sha256=POOL_SHA)
    require(set(entries) == set(frozen["task_digests"]), "Pool-2 denominator changed")
    identity = digest(manifest)
    for cid, entry in sorted(entries.items()):
        task = build_bedbpp_packaging_task(repo, entry, boundary.decode(cid, entries))
        task_sha = digest(task)
        require(task_sha == frozen["task_digests"][cid] and len(task["items"]) == entry["items"],
                f"Task differs from E4d: {cid}")
        config = load_monitor_config(data_identity=identity, task_digest=task_sha, enabled=True)
        monitor = config["stability_monitor"]
        require(monitor["algorithm"] == frozen["monitor"]
                and monitor["algorithm_identity"] == frozen["monitor_identity"]
                and config["per_object_top_k"] == frozen["candidate_limit_per_box"]
                and config["display_order_seed"] == frozen["display_seed"]
                and task["buffer_capacity"] == frozen["buffer_capacity"]
                and generator_config_for(config) == frozen["generator"], "Frozen runtime differs from E4d")
        yield cid, task, config

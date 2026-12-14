"""Read only the sealed E4a baseline and authorized Pool-2 development records."""
from collections import Counter
from contextlib import contextmanager
import json
import os
from pathlib import Path
import sys

from semantic_pallet_planner.jev_select.contracts import digest
from semantic_pallet_planner.jev_select.stability.monitor import load_monitor_config
from semantic_pallet_planner.jev_select.tier_e import (
    POOL2_MANIFEST_REL, RAW_BEDBPP_REL, build_bedbpp_packaging_task,
    decode_authorized_bedbpp_order, file_sha256, load_pool_manifest,
)

POOL_SHA = "cd820c624f38ba53f43ad11ea9bc2d4b686a8aa157f1080f746cd5afa6ca0f0f"
BASELINE_SHA = "84b9c7ec1e67f358d83ff571ed83e86662db5c54142c520afebecc0b8fde9d89"
BASELINE = Path("semantic_pallet_planner/outputs/EXP_TIER_E_20261213_E4A_M5_BUFFER_LOOKAHEAD_OFFLINE/metrics.json")
BANDS = ((14, 20), (21, 30), (31, 40))


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def band(items):
    return next(f"{lo}–{hi}" for lo, hi in BANDS if lo <= items <= hi)


class PoolBoundary:
    def __init__(self, repo):
        self.raw = (repo / RAW_BEDBPP_REL).resolve()
        self.active = self.decoding = False
        self.opens = self.blocked = 0
        self.decoded = []
        sys.addaudithook(self.audit)

    @contextmanager
    def protect(self):
        self.active = True
        try:
            yield self
        finally:
            self.active = False

    def audit(self, event, args):
        if not self.active or event not in ("open", "os.listdir", "os.scandir"):
            return
        if not args or not isinstance(args[0], (str, bytes, os.PathLike)):
            return
        path = Path(os.fsdecode(args[0]))
        resolved = path.resolve()
        if any("p1_holdout" in part.lower() or part.lower().startswith("tier_p_12_manifest")
               for p in (path, resolved) for part in p.parts):
            self.blocked += 1
            raise PermissionError("E4b blocked Tier-P holdout access")
        if resolved == self.raw:
            if event != "open" or not self.decoding:
                self.blocked += 1
                raise PermissionError("E4b corpus read requires an authorized Pool-2 record")
            self.opens += 1

    def decode(self, cid, entries):
        require(cid in entries and entries[cid]["representative_raw_key"] == cid,
                "Record outside sealed Pool-2 keys")
        self.decoding = True
        try:
            order = decode_authorized_bedbpp_order(self.raw, entries[cid], allowed_keys=entries.keys())
        finally:
            self.decoding = False
        self.decoded.append(cid)
        return order


def baseline_archive(repo, head):
    path = repo / BASELINE
    require(file_sha256(path) == BASELINE_SHA, "Frozen E4a baseline signature changed")
    data = json.loads(path.read_text(encoding="utf-8"))
    config = data["run_config"]
    rows = {r["cid"]: r for r in data["rows"] if r["arm"] == "local_geometry"}
    require(data["base_git_head"] == head and config["pool_sha256"] == POOL_SHA
            and config["monitor"] == "pct_contact_network_v2" and len(rows) == 12
            and sum(r["placed_items"] for r in rows.values()) == 152,
            "Incompatible E4a baseline")
    for row in rows.values():
        row["timing_origin"] = "E4a archived on the same machine"
    return rows, config


def inputs(repo, boundary, archived_config, baselines):
    manifest, entries = load_pool_manifest(repo, POOL2_MANIFEST_REL, expected_sha256=POOL_SHA)
    require(Counter(band(e["items"]) for e in entries.values()) == {band(lo): 4 for lo, _ in BANDS}
            and set(entries) == set(baselines), "Pool-2 denominator changed")
    identity = digest(manifest)
    for cid, entry in sorted(entries.items()):
        task = build_bedbpp_packaging_task(repo, entry, boundary.decode(cid, entries))
        task_sha = digest(task)
        require(task_sha == archived_config["task_digests"][cid] and len(task["items"]) == entry["items"],
                "Task differs from the archived baseline")
        config = load_monitor_config(data_identity=identity, task_digest=task_sha, enabled=True)
        monitor = config["stability_monitor"]
        require(monitor["algorithm_identity"] == archived_config["monitor_identity"]
                and config["per_object_top_k"] == archived_config["candidate_limit_per_box"]
                and config["display_order_seed"] == archived_config["display_seed"],
                "Candidate display or monitor changed")
        yield cid, task, config

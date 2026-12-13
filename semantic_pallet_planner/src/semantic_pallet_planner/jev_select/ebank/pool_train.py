"""Allocate experimental pools using sealed metadata and gate corpus reads."""
from contextlib import contextmanager
from itertools import combinations
import json
import os
from pathlib import Path
import sys

from ..contracts import digest
from ..dataset_j4 import raw_items
from ..tier_e.datasets import (
    RAW_BEDBPP_REL, assert_disjoint_pools, decode_authorized_bedbpp_order,
    file_sha256, load_pool_manifest,
)
from ..tier_e.guards import GuardPolicy, isolation_guard
from ..tier_p.manifest import AUDIT_SHA, BANDS, CLUSTERS_SHA, HISTORY, POOL2_SHA, SEED


def require(condition, detail):
    if not condition:
        raise RuntimeError(detail)


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def allocate(repo):
    audit_path = repo / HISTORY / "source_audit.json"
    member_path = repo / HISTORY / "near_duplicate_components.json"
    require(file_sha256(audit_path) == AUDIT_SHA and file_sha256(member_path) == CLUSTERS_SHA,
            "JN4 source metadata changed")
    audit, members = read(audit_path), read(member_path)["components"]
    indexed = {row["component"]: row for row in audit["components"]}
    require(len(indexed) == len(audit["components"]) == 3648 and indexed.keys() == members.keys(),
            "Component denominator changed")
    history = set()
    counts = {}
    for cid, row in indexed.items():
        require(sorted(row["raw_keys"]) == sorted(members[cid]) and min(members[cid]) == cid,
                "Component membership changed")
        if row["exposure_status"] != "UNKNOWN_EXPOSURE":
            history.add(cid)
        else:
            require(not {"TRAIN_DEV_OR_REAL_RUN", "HISTORICAL_TEST"}.intersection(row["evidence_statuses"]),
                    "Conflicting historic exposure")
            counts[cid] = audit["descriptors"][cid]["item_count"]
    dev_manifest, dev = load_pool_manifest(repo, expected_sha256=POOL2_SHA)
    train, reserved, ranked_dev = {}, set(), []
    for band, size in zip(BANDS, (285, 415, 995), strict=True):
        ids = sorted((c for c, n in counts.items() if band[0] <= n <= band[1]),
                     key=lambda c: (digest([SEED, c]), c))
        require(len(ids) == size, "Band denominator changed")
        reserved.update(ids[:2] + ids[6:8])
        for rank, cid in enumerate(ids[2:6], 3):
            row = dev[cid]
            require(row["representative_raw_key"] == cid and row["items"] == counts[cid] and
                    row["rank_hash"] == digest([SEED, cid]) and
                    sorted(row["component_member_raw_keys"]) == sorted(members[cid]), "Sealed dev entry differs")
            ranked_dev.append(cid)
        for rank, cid in enumerate(ids[8:18], 9):
            train[cid] = {"component_id": cid, "representative_raw_key": cid,
                          "component_member_raw_keys": members[cid], "items": counts[cid],
                          "band": list(band), "rank": rank, "rank_hash": digest([SEED, cid]),
                          "sequence_fingerprint": audit["descriptors"][cid]["ordered_rotation_mass_digest"],
                          "historical_exposure_status": "UNKNOWN_EXPOSURE"}
    require(ranked_dev == list(dev) and len(counts) == 3522, "Sealed dev ranks changed")
    proof = disjoint(history, reserved, set(dev), set(train), members)
    manifest = {"pool": "bed_bpp_v1_pool_train_30_v1", "seed": SEED,
                "inputs": {"source_audit": AUDIT_SHA, "components": CLUSTERS_SHA, "pool2": POOL2_SHA},
                "allocation_proof": proof, "orders": list(train.values())}
    return manifest, dev_manifest


def disjoint(history, reserved, dev, train, members):
    pools = dict(history=history, reserved=reserved, dev=dev, train=train)
    require([len(v) for v in pools.values()] == [126, 12, 12, 30], "Four-way denominator changed")
    raw = {k: {key for cid in ids for key in members[cid]} for k, ids in pools.items()}
    for index in (pools, raw):
        for a, b, c in combinations(index, 3):
            assert_disjoint_pools(index[a], index[b], index[c])
    return {k: {"component_count": len(ids), "raw_key_count": len(raw[k]),
                "component_digest": digest(sorted(ids)), "raw_key_digest": digest(sorted(raw[k]))}
            for k, ids in pools.items()}


class PoolBoundary:
    def __init__(self, repo, manifest, authorized_pool):
        require(authorized_pool in {"train", "dev"}, "Unauthorized pool")
        self.raw = (repo / RAW_BEDBPP_REL).resolve()
        self.entries = {row["component_id"]: row for row in manifest["orders"]}
        expected = "bed_bpp_v1_pool_train_30_v1" if authorized_pool == "train" else "TIER_E_DEVELOPMENT_ONLY"
        require(manifest["pool"] == expected, "Manifest and decode scope differ")
        self.active = self.decoding = False
        self.opens = 0
        self.decoded = []

    @contextmanager
    def protect(self):
        sys.addaudithook(self.audit)
        self.active = True
        try:
            yield
        finally:
            self.active = False

    def audit(self, event, args):
        if not self.active or event not in {"open", "os.listdir", "os.scandir"}:
            return
        if not isinstance(args[0], (str, bytes, os.PathLike)):
            return
        path = Path(os.fsdecode(args[0]))
        resolved = path.resolve()
        if any("p1_holdout" in p or p.startswith(("pool1", "tier_p_12_manifest"))
               for candidate in (path, resolved) for p in (x.lower() for x in candidate.parts)):
            raise PermissionError("Formal holdout blocked")
        if self.raw is not None and resolved.is_relative_to(self.raw.parents[1]):
            if resolved != self.raw or event != "open" or not self.decoding:
                raise PermissionError("Raw access requires a selected experimental key")
            self.opens += 1

    def decode(self, cid):
        require(self.active and cid in self.entries and cid not in self.decoded, "Unauthorized key")
        entry = self.entries[cid]
        require(entry["representative_raw_key"] == cid, "Unauthorized representative")
        self.decoding = True
        try:
            order = decode_authorized_bedbpp_order(self.raw, entry, allowed_keys={cid})
        finally:
            self.decoding = False
        rows = raw_items(order)
        require(len(rows) == entry["items"], "Unexpected decoded item count")
        if "sequence_fingerprint" in entry:
            require(digest([fingerprint(row) for row in rows]) == entry["sequence_fingerprint"],
                    "Train sequence metadata mismatch")
        self.decoded.append(cid)
        return order


def fingerprint(row):
    a, b, h = (round(float(row[k])) for k in ("length/mm", "width/mm", "height/mm"))
    return min(a, b), max(a, b), h, round(float(row["weight/kg"]), 2)


@contextmanager
def metadata_guard(commands=()):
    with isolation_guard(GuardPolicy(block_raw=True, allowed_subprocesses=tuple(commands))) as counters:
        # This path-only boundary extends the shared guard to the second formal manifest.
        boundary = PoolBoundary.__new__(PoolBoundary)
        boundary.active = False
        boundary.raw = None
        with boundary.protect():
            yield counters

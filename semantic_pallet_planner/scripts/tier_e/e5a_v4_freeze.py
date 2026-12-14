"""Verify archive lineage and freeze the experience-only temperature."""
from math import isfinite
from statistics import median
from types import SimpleNamespace

from semantic_pallet_planner.jev_select.config import generator_config
from semantic_pallet_planner.jev_select.contracts import digest
from semantic_pallet_planner.jev_select.ebank.calibration_v4 import PRIOR_MAX, PRIOR_MIN, SMOOTHING, VERSION, validate_tau
from semantic_pallet_planner.jev_select.ebank.calibrator import public_binding
from semantic_pallet_planner.jev_select.ebank.pool_train import read, require
from semantic_pallet_planner.jev_select.tier_e.datasets import file_sha256

from e5a_runtime import ROOT
from e5a_v2_evidence import verified_training
from e5a_v3_scale import GENERATOR, SNAPSHOT_SHA, snapshot_from_archive

V3 = ROOT / "EXP_TIER_E_20261214_E5A3_SCALE_MATCHING"
WORKSHEET = V3 / "frozen_scale_receipt.json"
WORKSHEET_SHA = "3d0f0dc2200271a2e5c0590f960a338a74c2fd98005057f7c9f45bed50a291f9"
V3_CHECKSUMS_SHA = "a1bdd358a69b364bb37549b0eb161cd5031644cf1e6f6ccbf09d2f20cd66a3f2"
DIVISOR = 4.0
LINEAGE = ("root", "cid", "band", "decision", "pool_digest", "state_digest", "mapping_digest", "origins")


def worksheet_spans(roots, worksheet):
    by_root = {row["root"]: row for row in roots}
    rows = worksheet["rows"]
    require(len(rows) == len(by_root) == 604 and {row["root"] for row in rows} == by_root.keys(),
            "Worksheet roots must cover every archived root exactly once")
    spans = []
    for saved in rows:
        original = by_root[saved["root"]]
        pub = original["starting_public"]
        require(all(saved[key] == original[key] for key in LINEAGE)
                and saved["public_binding"] == public_binding(SimpleNamespace(data=pub))
                and len(pub["criteria"]) == saved["pool_size"] > 1
                and 1 <= saved["legal_size"] <= saved["pool_size"],
                "Worksheet root lineage differs")
        span = saved["raw_experience_span"]
        require(type(span) in (int, float) and isfinite(span) and span >= 0,
                "Invalid archived experience span")
        spans.append(span)
    return spans


def freeze(manifest):
    train, roots, binding = verified_training(manifest)
    snapshot = snapshot_from_archive()
    checksums = V3 / "checksums.sha256"
    require(file_sha256(checksums) == V3_CHECKSUMS_SHA and file_sha256(WORKSHEET) == WORKSHEET_SHA
            and [WORKSHEET_SHA, WORKSHEET.name] in [line.split() for line in checksums.read_text().splitlines()],
            "Frozen worksheet bytes differ")
    worksheet = read(WORKSHEET)
    require(binding == worksheet["training_binding"] == snapshot["training_binding"]
            and worksheet["snapshot_sha256"] == SNAPSHOT_SHA and worksheet["snapshot_digest"] == digest(snapshot)
            and worksheet["generator"] == GENERATOR == generator_config(), "Worksheet source binding differs")
    root_ids = {row["root"] for row in roots}
    require(all(set(c["evidence_ledger"]["root_refs"]) <= root_ids for c in snapshot["cards"]),
            "A sealed card references a root outside Pool-Train-30")
    spans = worksheet_spans(roots, worksheet)
    positive = [span for span in spans if span > 0]
    require(positive, "Temperature requires positive archived experience spans")
    m_train = median(positive)
    tau = m_train / DIVISOR
    validate_tau(tau)
    receipt = {
        "parameters": {"version": VERSION, "m_train": m_train, "tau": tau, "temperature_divisor": DIVISOR,
                       "smoothing": SMOOTHING, "prior_min": PRIOR_MIN, "prior_max": PRIOR_MAX},
        "population": {"orders": len(train), "roots": len(spans), "positive": len(positive),
                       "zero": len(spans) - len(positive)},
        "snapshot_sha256": SNAPSHOT_SHA, "worksheet_sha256": WORKSHEET_SHA,
        "worksheet_checksums_sha256": V3_CHECKSUMS_SHA, "training_binding": binding,
        "fit_values_digest": digest(sorted(zip((row["root"] for row in worksheet["rows"]), spans, strict=True))),
        "fit_field": "raw_experience_span",
        "fit_prior_vectors": 0, "train_raw_decodes": 0, "train_replays": 0,
        "mining_runs": 0, "reclustering_runs": 0, "dev_tuning_runs": 0, "pre_freeze_dev_scoring": 0,
    }
    return receipt, train, snapshot

"""Static allocation and arithmetic screening for the frozen BED-BPP main benchmark."""
from decimal import Decimal, ROUND_CEILING
from pathlib import Path

from ..contracts import JevSelectError, digest
from ..dataset_j4 import raw_items
from ..ledger import read
from ..tier_e import (
    FORMAL_POOL_TAG, RAW_BEDBPP_REL, assert_disjoint_pools, decode_authorized_bedbpp_order,
    file_sha256, load_pool_manifest, pool1_isolation_guard,
)

PROTOCOL = "bed_bpp_v1_tier_p_12_v1"
OUTPUTS = Path("semantic_pallet_planner/outputs")
OUTPUT = OUTPUTS / "EXP_TIER_P_20261212_P1_HOLDOUT12_PREFLIGHT"
E3H = OUTPUTS / "EXP_TIER_E_20261210_E3H_BEDBPP_HOLDOUT_AUDIT"
E3O = OUTPUTS / "EXP_TIER_E_20261211_E3O_M4_COMPACT_CLOSED_LOOP_LIVE"
HISTORY = OUTPUTS / "JEV_JN4_20261105_01"
SEED = 20261105
BANDS = ((14, 20), (21, 30), (31, 40))
POOL2_SHA = "cd820c624f38ba53f43ad11ea9bc2d4b686a8aa157f1080f746cd5afa6ca0f0f"
CORE_SHA = "91ea2ea7839d47aef6b3bf72606fa2d57bb7206315e26728c93733b9c59b2728"
AUDIT_SHA = "d5095679bd7a3eccfadb88e0535ffc9ebe84d54ac578d18f4d00651467189711"
CLUSTERS_SHA = "a80e4feaaf6e0014f97c8555c40248ae9a2fab54e540e30954a473c4ef05c8f7"


def require(condition, code):
    if not condition:
        raise JevSelectError(code)


def ranks(audit, clusters):
    indexed = {row["component"]: row for row in audit["components"]}
    require(len(indexed) == len(audit["components"]) == 3648 and set(indexed) == set(clusters["components"]),
            "TIER_P_COMPONENT_DENOMINATOR_CHANGED")
    history, eligible = set(), []
    for cid, record in indexed.items():
        keys = record["raw_keys"]
        require(min(keys) == cid and sorted(keys) == sorted(clusters["components"][cid]),
                "TIER_P_COMPONENT_MEMBERSHIP_CHANGED")
        if record["exposure_status"] != "UNKNOWN_EXPOSURE":
            history.add(cid)
        else:
            require(not {"TRAIN_DEV_OR_REAL_RUN", "HISTORICAL_TEST"}.intersection(record["evidence_statuses"]),
                    "TIER_P_EXPOSURE_CONFLICT")
            eligible.append((cid, audit["descriptors"][cid]["item_count"]))
    require(len(history) == 126, "TIER_P_EXPOSURE_DENOMINATOR_CHANGED")
    chosen = {}
    for lo, hi in BANDS:
        pool = [(cid, count) for cid, count in eligible if lo <= count <= hi]
        ordered = sorted(pool, key=lambda row: (digest([SEED, row[0]]), row[0]))
        require(len(ordered) >= 8, "TIER_P_BAND_SHORTFALL")
        chosen[(lo, hi)] = ordered[:8]
    return history, chosen


def screen(order, container):
    rows = raw_items(order)
    require([row["sequence"] for row in rows] == list(range(1, len(rows) + 1)),
            "TIER_P_ARRIVAL_SEQUENCE_CHANGED")
    length, width, height, payload = (Decimal(str(container[key])) for key in
                                     ("length_mm", "width_mm", "max_height_mm", "max_payload_kg"))
    volume, mass_sum = Decimal(0), Decimal(0)
    dimension_failures, mass_failures, precision = [], [], []
    for index, row in enumerate(rows, 1):
        a, b, h, mass = (Decimal(str(row[key])) for key in ("length/mm", "width/mm", "height/mm", "weight/kg"))
        require(all(value.is_finite() and value > 0 for value in (a, b, h, mass)), "TIER_P_INVALID_BOX")
        if h > height or not ((a <= length and b <= width) or (a <= width and b <= length)):
            dimension_failures.append(index)
        if mass > payload:
            mass_failures.append(index)
        if any(value != int(value) for value in (a, b, h)):
            precision.append(index)
        volume += a * b * h
        mass_sum += mass
    fits_volume, fits_mass = volume <= length * width * height, mass_sum <= payload
    passed = fits_volume and fits_mass and not dimension_failures and not mass_failures
    return {
        "static_screen_status": "STATIC_SCREEN_PASSED" if passed else "STATIC_SCREEN_FAILED",
        "item_dimension_failure_ordinals": dimension_failures, "item_payload_failure_ordinals": mass_failures,
        "legacy_dimension_precision_conflict_ordinals": precision, "total_volume_mm3": float(volume),
        "total_mass_kg": float(mass_sum), "volume_within_container": fits_volume,
        "payload_within_container": fits_mass, "feasibility_status": "UNKNOWN",
    }


def expansion_entry(repo, cid, count, members, allowed, container, descriptor):
    seed = {"component_id": cid, "representative_raw_key": cid}
    order = decode_authorized_bedbpp_order(repo / RAW_BEDBPP_REL, seed, allowed_keys=allowed)
    rows = raw_items(order)
    require(len(rows) == count, "TIER_P_EXPANSION_ITEMS_CHANGED")
    rotation_mass = []
    for row in rows:
        length, width, height = (round(float(row[key])) for key in ("length/mm", "width/mm", "height/mm"))
        rotation_mass.append((min(length, width), max(length, width), height, round(float(row["weight/kg"]), 2)))
    require(digest(rotation_mass) == descriptor["ordered_rotation_mass_digest"]
            and digest(sorted(rotation_mass)) == descriptor["multiset_rotation_mass_digest"],
            "TIER_P_EXPANSION_HISTORICAL_FINGERPRINT_CHANGED")
    return seed | {"items": count, "component_member_raw_keys": members,
                   "representative_order_digest": digest(order), "arrival_digest": digest(rows),
                   "historical_ordered_rotation_mass_digest": digest(rotation_mass),
                   "historical_exposure_status": "UNKNOWN_EXPOSURE", "rank_hash": digest([SEED, cid]),
                   "static_necessary_conditions": screen(order, container)}


def budget(rows, attempts, opportunities):
    items = sum(row["items"] for row in rows)
    cap = 4 * 3 * items
    rate = Decimal(attempts) / opportunities

    def estimate(fraction):
        return int((cap * fraction).to_integral_value(rounding=ROUND_CEILING))

    return {"orders": len(rows), "sum_order_items": items, "hard_cap": cap,
            "local_slots": 2 * len(rows), "remote_slots": 12 * len(rows), "authorized_sends_p1": 0,
            "proxy_sends": estimate(rate), "sensitivity_25_60_percent": [estimate(Decimal(".25")), estimate(Decimal(".60"))]}


def e3o_proxy(repo):
    calibration = read(repo / E3O / "metrics.json")["tokenization_calibration"]
    start = {}
    for row in calibration["steps"]:
        key = row["repeat"], row["arm"]
        start.setdefault(key, row["placed_before"])
    orders = read(repo / E3O / "results.json")["orders"]
    opportunities = sum(row["geometry"]["planned_items"] - start[row["repeat"], row["arm"]] for row in orders)
    return calibration["observed_steps"], opportunities


def freeze(repo):
    """Read only historic metadata and selected Expansion-6 geometry for arithmetic."""
    core, core_entries = load_pool_manifest(repo, E3H / "pool1_tier_p_holdout.json",
                                           expected_pool=FORMAL_POOL_TAG, expected_sha256=CORE_SHA,
                                           allow_formal_holdout=True)
    dev, dev_entries = load_pool_manifest(repo, expected_sha256=POOL2_SHA)
    audit_path, clusters_path = repo / HISTORY / "source_audit.json", repo / HISTORY / "near_duplicate_components.json"
    require(file_sha256(audit_path) == AUDIT_SHA and file_sha256(clusters_path) == CLUSTERS_SHA,
            "TIER_P_HISTORY_SEAL_CHANGED")
    audit, clusters = read(audit_path), read(clusters_path)
    history, ranked = ranks(audit, clusters)
    require(history == set(dev["recorded_exposure_and_test_component_ids"]), "TIER_P_EXPOSURE_PROOF_CHANGED")
    core_rank = [cid for ordered in ranked.values() for cid, _ in ordered[:2]]
    dev_rank = [cid for ordered in ranked.values() for cid, _ in ordered[2:6]]
    require(core_rank == list(core_entries) and dev_rank == list(dev_entries), "TIER_P_HISTORICAL_RANK_MISMATCH")
    expansion = {cid for ordered in ranked.values() for cid, _ in ordered[6:8]}
    assert_disjoint_pools(set(core_rank) | expansion, dev_entries, history)
    require(len(set(core_rank) | expansion) == 12 and len(dev_entries) == 12, "TIER_P_ALLOCATION_CHANGED")
    rows = []
    with pool1_isolation_guard(allow_raw=True):
        for band, ordered in ranked.items():
            for rank in (1, 2, 7, 8):
                cid, count = ordered[rank - 1]
                entry = core_entries[cid] if rank < 3 else expansion_entry(
                    repo, cid, count, clusters["components"][cid], expansion, core["container"],
                    audit["descriptors"][cid],
                )
                require(entry["items"] == count and entry["rank_hash"] == digest([SEED, cid]),
                        "TIER_P_REPRESENTATIVE_METADATA_CHANGED")
                rows.append(entry | {"band": list(band), "rank": rank, "cohort": "Core-6" if rank < 3 else "Expansion-6"})
    require(not core_entries["00102117"]["static_necessary_conditions"]["volume_within_container"],
            "TIER_P_KNOWN_STATIC_NEGATIVE_MISSING")
    attempts, opportunities = e3o_proxy(repo)
    return {"protocol": PROTOCOL, "seed": SEED, "container": core["container"], "scope": core["scope"],
            "orders": rows, "history_excluded": len(history), "development_excluded": len(dev_entries),
            "intersections": {"formal_historical": 0, "formal_development": 0},
            "source_sha256": {"core": CORE_SHA, "pool2": POOL2_SHA, "source_audit": AUDIT_SHA, "clusters": CLUSTERS_SHA},
            "access": {"core_raw_orders_opened": 0, "expansion_static_decodes": len(expansion),
                       "holdout_strategy_replays": 0, "holdout_candidate_enumerations": 0},
            "budget_formula": "4 × 3 × sum of complete order item counts",
            "budget_proxy": {"e3o_sends": attempts, "e3o_remaining_items": opportunities},
            "first_order": {"component": rows[0]["component_id"], "slots": 14, "hard_cap": 12 * rows[0]["items"]},
            "budget": {"Core-6": budget([row for row in rows if row["cohort"] == "Core-6"], attempts, opportunities),
                       "Full-12": budget(rows, attempts, opportunities)}}

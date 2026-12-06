"""Compare committed C1 metrics and choose two unexecuted saved-state pairs, without runtime imports."""
from collections import Counter
from hashlib import sha256
import json
from decimal import Decimal
from math import isclose, prod
from pathlib import Path
import subprocess

OUTPUT = Path("semantic_pallet_planner/outputs")
RESULT = OUTPUT / "JEV_JM_C1_FORMAL_RESULT_QA_20261206_01"
SOURCE = OUTPUT / "JEV_JM_C1_SAVED_FIT_SUPPLEMENT_20261205_01"
HEAD = "bd02fe0b4aee0abe9e484d555a517f7d364ee27b"
PRIMARY = ((3, 4), (6, 4))
SEQUENCE = ("A_R1", "B_R1", "B_R2", "A_R2")


def sha(raw):
    return sha256(raw).hexdigest()


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def digest(value):
    return sha(canonical(value))


def json_at(value, pointer):
    for field in pointer.split("/")[1:]:
        key = field.replace("~1", "/").replace("~0", "~")
        value = value[int(key)] if isinstance(value, list) else value[key]
    return value


def read(path, expected=None):
    raw = Path(path).read_bytes()
    if expected is not None:
        assert sha(raw) == expected, path
    return json.loads(raw)


def ref(reference, pointer=None):
    body = read(reference["path"], reference["sha256"])
    return json_at(body, reference["pointer"] if pointer is None else pointer)


def sealed(value):
    assert value["record_digest"] == digest({k: v for k, v in value.items() if k != "record_digest"})


def result_check():
    manifest = read(RESULT / "delivery_manifest.json")
    for entry in manifest["files"]:
        path = entry["path"]
        raw = subprocess.check_output(["git", "show", f"{HEAD}:{path}"])
        assert sha(raw) == entry["sha256"] and len(raw) == entry["bytes"], path
    metrics = read(RESULT / "metrics.stdout.json")
    readback = read(RESULT / "independent_readback.json")
    assert metrics["batch_status"] == "COMPLETE"
    assert metrics["whole_order"] == {"items": 18, "volume_mm3": 849505750, "mass_kg": 106.187}
    assert metrics["planned_slots"] == 4 and metrics["valid_pairs"] == metrics["planned_pairs"] == 2
    slots = {}
    for slot, checked in zip(metrics["slots"], readback["slots"], strict=True):
        name = slot["slot"]
        diag = slot["diagnostics"]
        assert slot["reason"] == "STOP_NO_PHYSICAL_CANDIDATE" and slot["stable_complete"] is False
        assert slot["category"] == "EMPTY_POOL" and diag["actual_height_mm"] == 635
        assert len(checked["requests"]) == slot["confirmed_network_attempts"]
        assert checked["placed"]["items"] == diag["loading"]["placed_items"]
        slots[name] = {"placed": checked["placed"], "item_ids": checked["placed_item_ids"],
                       "height_mm": diag["actual_height_mm"], "volume_ratio": diag["loading"]["placed_volume_ratio"],
                       "new_stable_commits": diag["new_stable_commits"], "confirmed_sends": len(checked["requests"]),
                       "wall_s": checked["wall_seconds"], "envelope_utilization": diag["envelope_utilization"]}
    assert tuple(slots) == SEQUENCE and sum(s["confirmed_sends"] for s in slots.values()) == metrics["real_calls"] == 12
    pairs = []
    for repeat, p in enumerate(metrics["pairs"], start=1):
        a, b = (slots[s] for s in p["slots"])
        d = p["delta_b_minus_a"]
        assert p["valid"] and p["outcome"] == "SUPPORTS_B" and d["stable_complete"] == 0
        assert b["placed"]["items"] - a["placed"]["items"] == d["placed_items"] == 2
        assert b["placed"]["volume_mm3"] - a["placed"]["volume_mm3"] == d["placed_volume_mm3"] == 118855500
        assert isclose(d["placed_volume_ratio"], 118855500 / metrics["whole_order"]["volume_mm3"], abs_tol=1e-12)
        a_ids, b_ids = set(a["item_ids"]), set(b["item_ids"])
        assert b_ids - a_ids == {"item_08", "item_10"} and not a_ids - b_ids
        assert "item_05" not in a_ids | b_ids and "item_06" in a_ids & b_ids
        pairs.append({"repeat": repeat, "outcome": p["outcome"], "delta": d, "B_only_item_ids": sorted(b_ids-a_ids)})
    assert metrics["actual_cost_usd"] == "UNKNOWN" and metrics["list_price_estimate_usd"] == 0.0049581
    return {"slots": slots, "pairs": pairs, "whole_order": metrics["whole_order"],
            "confirmed_calls": metrics["real_calls"], "list_price_estimate_usd": metrics["list_price_estimate_usd"],
            "actual_cost_usd": metrics["actual_cost_usd"]}


def check_prefix(state, frozen):
    activation = ref(state["activation"])
    sealed(activation)
    ex = activation["execution"]
    for record in (ex, activation["initial_checkpoint"]):
        sealed(record)
    branch = Path(state["target"]["path"]).parent
    prior = activation
    for sequence in range(1, state["stage_sequence"] + 1):
        path = branch / f"{sequence:06}.json"
        row = read(path, frozen[str(path)])
        sealed(row)
        cp = row["checkpoint"]
        sealed(cp)
        assert row["sequence"] == sequence and row["previous_digest"] == digest(prior)
        assert row["execution_digest"] == digest(ex)
        assert cp["task_digest"] == digest(ex["task"]) and cp["job_id"] == ex["job_id"]
        prior = row
    assert prior == ref(state["target"]) and cp["phase"] == "DECISION_READY"
    assert cp["state"]["placed_count"] == len(state["inherited_commits"]) == 4
    assert cp["state"]["arrival_count"] == cp["cursor"] == state["binding"]["cursor"] == 7
    assert cp["pending_event"]["before"] == cp["state"] and cp["pending_event"]["decision_id"] == state["decision_id"]
    assert cp["pending_event"]["selection"] is cp["pending_event"]["monitor"] is None
    placed = []
    for data in state["inherited_commits"]:
        monitor, commit, ready = (ref(data[key]) for key in ("monitor", "commit", "ready"))
        assert monitor["status"] == data["monitor_status"] == "STABLE"
        assert not monitor["result"]["diagnostics"].get("TEST_DOUBLE")
        assert commit["event"] == "PLACE" and commit["decision_id"] == data["decision_id"]
        assert commit["monitor"] == monitor and commit["after"] == ready
        assert commit["action"]["candidate_id"] == data["candidate_id"]
        assert ready["placed_items"][-1]["item_id"] == data["placed_item_id"]
        placed.append(data["placed_item_id"])
    assert placed == [box["item_id"] for box in cp["state"]["placed_items"]]
    return ex, cp, placed


def check_candidate(state, cp, row):
    event = cp["pending_event"]
    candidates = event["bundle"]["selectable_candidates"]
    mapping = event["context"]["display_mapping"]
    pool = ref(state["pool"])
    public = ref(state["public"])
    assert len(candidates) == len(mapping) == len(pool) == state["candidate_count"] == 48
    assert candidates == pool == [c["frozen_candidate"] for c in public["pool"]]
    projected = {m["label"]:(m["candidate_id"],m["candidate_digest"]) for m in public["display_mapping"]}
    assert projected == {k:(m["candidate_id"],m["candidate_digest"]) for k,m in mapping.items()}
    assert public["public_state"] == ref(state["prefix"])
    ref(state["index"])
    assert event["context"] == ref(state["binding"]["ledger_context"])
    a, b = (ref(source) for source in row["original_actions"])
    fields = ("pick_item_id", "oriented_size_mm")
    assert all(a[k] == b[k] for k in fields)
    assert a["pose"]["yaw_deg"] == b["pose"]["yaw_deg"]
    assert a["pose"]["z_base_mm"] == b["pose"]["z_base_mm"] == 0
    assert (a["pose"]["x_mm"], a["pose"]["y_mm"]) != (b["pose"]["x_mm"], b["pose"]["y_mm"])
    labels = []
    for role, action in zip("AB", (a, b), strict=True):
        key = row[role]
        assert key == action["candidate_id"]
        assert sum(c["candidate_id"] == key for c in candidates) == 1
        labels.append(next(label for label, entry in mapping.items() if entry["candidate_id"] == key))
    assert set(row["A_fit_ids"]) < set(row["B_fit_ids"])
    assert state["geometry_material"] == "PUBLIC_FILES_BOUND" and state["inherited_gaps"] == []
    return {"A": {"candidate_id": row["A"], "display_id": labels[0], "fit_ids": row["A_fit_ids"], "pose": a["pose"]},
            "B": {"candidate_id": row["B"], "display_id": labels[1], "fit_ids": row["B_fit_ids"], "pose": b["pose"]}}


def scope_check():
    inputs = {e["path"]:e["sha256"] for e in read(SOURCE / "manifest.json")["files"]}
    def bound(name):
        path = SOURCE / name
        return read(path, inputs[str(path)])

    group = bound("strict_pairs.json")["all_strict_pairs"]
    key = lambda p: (p["baseline"], p["decision"], p["A"], p["B"])
    assert len(group) == len({key(p) for p in group}) == 315
    assert [key(p) for p in group] == sorted(key(p) for p in group)
    directions = Counter()
    for p in group:
        a, b = set(p["A_fit_ids"]), set(p["B_fit_ids"])
        direction = "A_STRICT_SUPERSET" if b < a else "B_STRICT_SUPERSET" if a < b else "INVALID"
        assert direction != "INVALID" and p["fit_relation"] == direction
        directions[direction] += 1
    assert directions == {"B_STRICT_SUPERSET":212,"A_STRICT_SUPERSET":103}
    counts = Counter((p["baseline"], p["decision"]) for p in group)
    assert counts == {(3,3):30,(3,4):42,(3,5):90,(6,4):63,(6,5):90}
    assert {p["original_order"] for p in group} == {"00100150"}
    assert len({p["component"] for p in group}) == 1
    inv = bound("state_inventory.json")
    frozen = bound("freeze_manifest.json")["historical_file_receipts"]
    assert len(inv["states"]) == 30
    src = bound("source_inventory.json")
    assert src["independent_unseen_sources"] == 0
    summary = bound("fit_summary.json")
    assert summary["pairs_written"] == summary["all_pairs"] == 25976
    selected = []
    for bs, decision in PRIMARY:
        idx, item = next((i, p) for i, p in enumerate(group) if (p["baseline"], p["decision"]) == (bs,decision))
        archived = item["pair_record"]
        pair_file = Path(archived["path"]).read_bytes()
        assert sha(pair_file) == archived["sha256"] == inputs[archived["path"]]
        pair_row = json.loads(pair_file.splitlines()[archived["line"] - 1])
        assert all(item[k] == pair_row[k] for k in ("A","B","A_fit_ids","B_fit_ids","fit_relation"))
        state = json_at(inv, item["state_pointer"])
        assert state["baseline"] == bs and state["decision"] == decision and state["target"] == item["target"]
        ex, cp, placed = check_prefix(state, frozen)
        actions = check_candidate(state, cp, item)
        source = next(x for x in src["baselines"] if x["baseline"] == bs)
        raw_task = ref(source["task_ref"])
        assert raw_task["task_id"] == ex["task"]["task_id"] == source["task_id"]
        n = len(raw_task["items"])
        assert n == len(ex["task"]["items"]) == 18
        order_volume = sum(prod(x["dimensions_mm"].values()) for x in ex["task"]["items"])
        order_mass = sum(Decimal(str(x["mass_kg"])) for x in ex["task"]["items"])
        assert source["original_order"] == item["original_order"] == state["original_order"] == "00100150"
        assert item["fit_relation"] == "B_STRICT_SUPERSET"
        planned_max = n - len(placed) - 1
        assert planned_max == 13
        selected.append({"baseline":bs,"decision":decision,"original_order":"00100150",
                         "component":item["component"],"task_id":source["task_id"],"actions":actions,
                         "strict_pair_pointer":f"/all_strict_pairs/{idx}", "state_pointer":item["state_pointer"],
                         "historical_target":state["target"],"frozen_target_phase":cp["phase"],"cursor":cp["cursor"],
                         "placed_history":placed,"whole_order":{"items":n,"volume_mm3":order_volume,"mass_kg":str(order_mass)},"pair_candidates_in_state":counts[(bs,decision)],
                         "slot_order":SEQUENCE,"max_per_slot":planned_max,"max_per_state":planned_max*4})
    return {"geometric_pairs":len(group),"active_sources":1,"independent_unseen_sources":0,
            "strict_directions":dict(directions),"state_counts":[{"baseline":k[0],"decision":k[1],"pairs":v} for k,v in sorted(counts.items())],
            "selected":selected,"planned_slots":8,"planned_pairs":4,"future_proposed_cap":sum(x["max_per_state"] for x in selected),
            "real_calls_authorized_now":0,"alternate_pairs_immediately_authorized":0}


if __name__ == "__main__":
    print(json.dumps({"past_result":result_check(),"scope":scope_check()},ensure_ascii=False,indent=2))

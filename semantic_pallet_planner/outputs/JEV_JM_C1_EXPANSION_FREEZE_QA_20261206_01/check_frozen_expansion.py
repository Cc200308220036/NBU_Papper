"""Check the delivered expansion plan against the saved originals and frozen first-pair policy."""
from hashlib import sha256
import json
from math import prod
from decimal import Decimal
from pathlib import Path
import re
import runpy
import sys
from zipfile import ZipFile

OUTPUT = Path("semantic_pallet_planner/outputs")
PLAN = OUTPUT / "JEV_JM_C1_EXPANSION_PLAN_FREEZE_20261206_01"
PARENT = OUTPUT / "JEV_JM_C1_EXPANSION_REVIEW_QA_20261206_01"
DOCS = Path("docs/02_阶段实施方案/Jev")
REPORT = DOCS / "Jev_JM-D1_C1两个D0004状态离线扩围冻结_20261206.md"
HEAD = "0730b756fb46037da5c6f406676411264cac67ba"
ZIP_SHA = "ddc10af66ec5a093a1110d2716d0b0610c2b3e5f9ebd73a33e80f53f6be9d568"
SLOTS = ("A_R1", "B_R1", "B_R2", "A_R2")
ZERO = ("actual_real_calls", "real_calls_authorized", "permits_issued")


def sha(raw):
    return sha256(raw).hexdigest()


def digest(data):
    return sha(json.dumps(data, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(",", ":")).encode())


def references(node):
    if isinstance(node, dict):
        if "path" in node and "sha256" in node:
            yield node
        else:
            for value in node.values():
                yield from references(value)
    elif isinstance(node, list):
        for value in node:
            yield from references(value)


def resolve(data, pointer):
    assert not pointer or pointer.startswith("/")
    for part in pointer.split("/")[1:]:
        key = part.replace("~1", "/").replace("~0", "~")
        data = data[int(key)] if isinstance(data, list) else data[key]
    return data


def deref(ref, original):
    data = original[ref["path"]]
    assert sha(data) == ref["sha256"]
    if "bytes" in ref:
        assert len(data) == ref["bytes"]
    if "pointer" not in ref:
        return data
    if "line" in ref:
        data = data.splitlines()[ref["line"] - 1]
    return resolve(json.loads(data), ref["pointer"])


def released(archive, snapshot):
    raw = archive.read_bytes()
    assert sha(raw) == ZIP_SHA
    allowed = {str(p) for p in (REPORT, DOCS/"README.md", PLAN/"handoff.json", PLAN/"matrix.json",
                               PLAN/"original_manifest.json", PLAN/"verification.json")}
    with ZipFile(archive) as z:
        assert len(z.namelist()) == len(allowed) and set(z.namelist()) == allowed
        files = {name: z.read(name) for name in z.namelist()}
    assert snapshot["head"] == HEAD and snapshot["branch"] == "cyw/sync-dev-jev-select"
    assert snapshot["host"] == "cyw-R7000P" and snapshot["root"] == "/home/cyw/orca/workspaces/NBU_Papper/lanternfish"
    assert {line[3:] for line in snapshot["changes"]} == allowed and len(snapshot["changes"]) == len(allowed)
    assert len(snapshot["files"]) == len(allowed)
    for row in snapshot["files"]:
        raw = files[row["path"]]
        assert sha(raw) == row["sha256"] and len(raw) == row["bytes"]
    return files


def check_policy(m, original):
    policy = m["common_policy"]
    first = deref(policy["reference"], original)
    assert first["configuration_values"] == policy["configuration_values"]
    assert {k:v for k,v in first["monitor"].items() if k != "config_evidence"} == policy["monitor"]
    assert deref(first["monitor"]["config_evidence"], original) == policy["monitor"]["kernel_config"]
    assert first["physical"] == policy["physical"]
    assert policy["followup"]["selector"] == "jev_no_memory" and policy["followup"]["memories"] == []
    assert policy["future_runtime_identity"] == "NOT_PREPARED"
    service = deref(policy["service_protocol"], original)
    for k,v in service["runtime_config"].items():
        assert policy["configuration_values"][k] == v
    assert service["runtime_config"]["max_retries"] == 0 and policy["service_model"] == "jev-1.14.0"


def check_state(state, expected, original):
    prefix, pool, source, select = (state[k] for k in ("prefix","pool","source","selection"))
    assert state["baseline"] == "baseline_" + str(expected["baseline"])
    assert state["decision"] == f"D{expected['decision']:04d}" == "D0004"
    assert source["task_id"] == expected["task_id"]
    assert source["original_order"] == expected["original_order"] == "00100150"
    assert source["component"] == expected["component"]
    assert source["historically_exposed"] is True and source["independent_unseen"] is False
    source_task = deref(source["task"], original)
    assert source_task["source_order_key"] == source["original_order"]
    archived_source = source["archived_source_order_id"]
    assert source_task["source_order_id"] == archived_source == "00114761"
    exposure = deref(source["exposure"], original)
    assert exposure["original_source"] == source["original_order"] and exposure["component"] == source["component"]
    assert archived_source in exposure["near_duplicate_and_alias"]["original_identities"]
    runtime_task = deref(source["runtime_task"], original)
    assert runtime_task["task_id"] == source_task["task_id"] and runtime_task["arrival_order"] == prefix["arrival_order"]
    assert digest(runtime_task) == prefix["runtime_task_digest"]
    m = sum(Decimal(str(x["mass_kg"])) for x in runtime_task["items"])
    order = {"items":len(runtime_task["items"]), "volume_mm3":sum(prod(x["dimensions_mm"].values()) for x in runtime_task["items"]),
             "mass_kg":str(m)}
    assert state["whole_order"] == expected["whole_order"] == order
    assert prefix["phase"] == "DECISION_READY" and prefix["cursor"] == expected["cursor"] == 7
    assert len(prefix["journal"]) == 28 and prefix["historical_target"] == prefix["journal"][-1] == expected["historical_target"]
    activation = deref(prefix["activation"], original)
    execution = activation["execution"]
    assert prefix["historical_execution_digest"] == digest(execution)
    cfg = deref(state["policy_evidence"]["historical_config"], original)
    assert state["policy_evidence"]["historical_config_digest"] == digest(cfg)
    assert cfg == execution["config"] and prefix["historical_runtime_identity"] == cfg["runtime_identity"]
    cp = deref(prefix["checkpoint"], original)
    assert cp["state"]["placed_count"] == 4 and cp["cursor"] == 7
    assert [p["object_id"] for p in prefix["buffer_slots"]] == [p["item"]["item_id"] for p in cp["state"]["pending_items"]]
    assert prefix["placed_item_ids"] == expected["placed_history"]
    assert [r["placed_item_id"] for r in prefix["inherited_stable_commits"]] == expected["placed_history"]
    for r in prefix["inherited_stable_commits"]:
        mon, commit, ready = (deref(r[k], original) for k in ("monitor","commit","ready"))
        assert mon["status"] == r["monitor_status"] == "STABLE" and commit["event"] == "PLACE"
        assert commit["monitor"] == mon and commit["after"] == ready
        assert commit["action"]["candidate_id"] == r["candidate_id"]
    candidates = deref(pool["private_pool"], original)
    mapping = deref(pool["private_mapping"], original)
    public_map = deref(pool["public_mapping"], original)
    assert 48 == len(candidates) == len(mapping) == len(public_map) == pool["count"]
    assert digest(candidates) == pool["ordered_pool_digest"] and digest(mapping) == pool["display_mapping_digest"]
    assert {label:(v["candidate_id"],v["candidate_digest"]) for label,v in mapping.items()} == {
        v["label"]:(v["candidate_id"],v["candidate_digest"]) for v in public_map}
    pair = deref(select["pair_record"], original)
    for side in ("A","B"):
        action = select["actions"][side]
        for k in ("candidate_id","display_id","fit_ids","pose"):
            assert action[k] == expected["actions"][side][k]
        raw_action = deref(action["original_action"], original)
        assert raw_action == next(c for c in candidates if c["candidate_id"] == action["candidate_id"])
        assert mapping[action["display_id"]]["candidate_digest"] == action["candidate_digest"] == digest(raw_action)
        assert pair[side] == action["candidate_id"] and pair[side+"_fit_ids"] == action["fit_ids"]
    assert select["relation"] == pair["fit_relation"] == "B_STRICT_SUPERSET"
    assert select["strict_pair_count"] == expected["pair_candidates_in_state"]
    raw_pairs = original[select["pair_record"]["path"]]
    rows = [json.loads(line) for line in raw_pairs.splitlines()]
    eligible = [r for r in rows if r["fit_relation"] in {"A_STRICT_SUPERSET","B_STRICT_SUPERSET"}]
    assert len(rows) == select["saved_pair_count"] == 1128
    assert len(eligible) == select["strict_pair_count"] and min(eligible,key=lambda r:(r["A"],r["B"])) == pair


def check_matrix(m, h, v):
    for key in ("real_calls_authorized","actual_real_calls","permits_issued"):
        assert m["budget"][key] == h["budget"][key] == v[key] == 0
    assert m["execution_admission"] == h["future_live_execution"] == "NOT_READY"
    assert m["research_result"] == h["research_result"] == "NOT_RUN"
    assert m["freeze_status"] == "OFFLINE_FROZEN" and m["original_order_count"] == 1
    assert m["independent_unseen_sources"] == 0
    assert m["GP6"] == h["GP6"] == "PAUSED" and m["PLAN_01"] == h["PLAN_01"] == "BLOCKED"
    assert v["prior_live_root_metrics_recheck"] != "PASS"
    assert m["denominators"] == h["denominators"] == {
        "planned_states":2,"planned_slots":8,"planned_comparisons":4,
        "frozen_states":2,"registered_slots":8,"registered_comparisons":4}
    assert m["comparison"]["order"] == ["stable_complete_tier","whole_order_placed_volume_ratio"]
    assert m["comparison"]["delta"] == "B_MINUS_A" and m["comparison"]["volume_ratio_equivalence_tolerance"] == 1e-9
    assert m["budget"] == h["budget"]
    assert (m["budget"]["planned_per_slot_upper_bound"],m["budget"]["planned_per_state_upper_bound"],
            m["budget"]["planned_batch_total_upper_bound"]) == (13,52,104)
    assert len(m["states"]) == 2 and len(m["slots"]) == 8 and len(m["comparisons"]) == 4
    for s, hand in zip(m["states"], h["states"], strict=True):
        sid = s["state_id"]
        slots = [item for item in m["slots"] if item["state_id"] == sid]
        pairs = [item for item in m["comparisons"] if item["state_id"] == sid]
        assert tuple(r["slot"] for r in slots) == SLOTS
        assert [r["slot_id"] for r in slots] == s["slot_ids"] == hand["slot_ids"]
        assert [r["pair_id"] for r in pairs] == s["pair_ids"] == hand["pair_ids"]
        assert len(pairs) == 2 and s["planned_slots"] == 4 and s["planned_comparisons"] == 2
        cap = s["whole_order"]["items"] - len(s["prefix"]["inherited_stable_commits"]) - 1
        assert cap == 13 and s["proposed_send_upper_bound"] == sum(r["proposed_continuation_send_upper_bound"] for r in slots) == 52
        for r in slots:
            assert r["status"] == r["result"] == r["metrics"] == "NOT_RUN"
            assert r["real_calls_authorized"] == r["actual_real_calls"] == 0 and r["permit_status"] == "NOT_ISSUED"
            assert r["fixed_first_step_send_upper_bound"] == 0 and r["proposed_continuation_send_upper_bound"] == cap
            assert r["planned_binding"]["first_decision_id"] == r["planned_binding"]["decision_namespace"] + "0004"
            role = r["role"]
            assert r["candidate_id"] == s["selection"]["actions"][role]["candidate_id"]
            assert r["display_id"] == s["selection"]["actions"][role]["display_id"]
        for pair in pairs:
            assert pair["outcome"] == pair["validity"] == pair["delta_b_minus_a"] == "NOT_RUN"
            repeat = pair["repeat"]
            assert pair["a_slot_id"] == f"{sid}_A_{repeat}" and pair["b_slot_id"] == f"{sid}_B_{repeat}"
    for field in m["slots"][0]["planned_binding"]:
        assert len({s["planned_binding"][field] for s in m["slots"]}) == 8


def main():
    archive, snapshot_file = map(Path, sys.argv[1:])
    files = released(archive, json.loads(snapshot_file.read_bytes()))
    orig_listing, matrix, handoff, verification = (json.loads(files[str(PLAN / name)]) for name in
        ("original_manifest.json","matrix.json","handoff.json","verification.json"))
    original = {}
    for r in orig_listing["originals"]:
        path = Path(r["path"])
        assert not path.is_absolute() and ".." not in path.parts
        raw = path.read_bytes()
        assert len(raw) == r["bytes"] and sha(raw) == r["sha256"], path
        original[str(path)] = raw
    assert len(original) == len(orig_listing["originals"]) == orig_listing["total_files"] == 96
    for r in references(matrix):
        deref(r, original)
    for r in handoff["deliverables"].values():
        raw = files[r["path"]]
        if "sha256" in r:
            assert sha(raw) == r["sha256"] and len(raw) == r["bytes"]
        else:
            assert "## " + r["heading"] in raw.decode()
    for field in ("parent_qa","prior_formal_result"):
        r = handoff[field]
        assert sha(Path(r["path"]).read_bytes()) == r["sha256"]
    for link in re.findall(r"\]\(([^()]+)\)", files[str(REPORT)].decode()):
        target = REPORT.parent / link
        # Some links name ZIP members that are not yet tracked in Git.
        assert target.is_file() or Path(PLAN / target.name).as_posix() in files, link
    assert matrix["git_head"] == orig_listing["git_head"] == handoff["git"]["head_after_sync"] == HEAD
    check_matrix(matrix,handoff,verification)
    check_policy(matrix,original)

    independent = runpy.run_path(str(PARENT / "check_saved_expansion.py"))
    result = independent["result_check"]()
    selected = independent["scope_check"]()["selected"]
    for s, expected in zip(matrix["states"], selected, strict=True):
        check_state(s,expected,original)

    print("PASS ZIP and all six R7000P delivery bytes, plan/index/handoff links")
    print("PASS 96 original SHA-256 values and matrix reference resolution")
    print("PASS 2×28 historical stages, 4 STABLE per state, cursor 7, original 48 pools/mappings")
    print("PASS 2×1,128 saved pair rows, 42/63 strict pairs, archived IDs and exposure")
    print("PASS 8 isolated slots, 4 predesignated comparisons, computed 13/52/104, sends and permits 0")
    print("PASS v1 archived first result and policy pin; old live-root readback is pending next engineering verification")
    print(f"Reviewed matrix SHA-256 {sha(files[str(PLAN/'matrix.json')])}; first experiment archive sends {result['confirmed_calls']}")


if __name__ == "__main__":
    main()

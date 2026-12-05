"""Verify the archived C1 plan post-commit without touching the production runtime."""
from decimal import Decimal
from hashlib import sha256
import json
from math import prod
from pathlib import Path
import subprocess

out = Path("semantic_pallet_planner/outputs")
folder = out / "JEV_JM_C1_FIRST_PAIR_PLAN_FREEZE_20261205_01"
supplement = out / "JEV_JM_C1_SAVED_FIT_SUPPLEMENT_20261205_01"
reviewed = "797c4369163c3971c60ed71db13748c2e2b43561"
parent = "b946a5449eb8b51bb5e57143d21861c69e52f3c5"

def read(path):
    return json.loads(path.read_bytes())

def sha(raw):
    return sha256(raw).hexdigest()

def digest(value):
    return sha(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode())

def git(*args):
    return subprocess.check_output(["git", *args])

def pointed(ref):
    raw = Path(ref["path"]).read_bytes()
    assert sha(raw) == ref["sha256"]
    value = json.loads(raw.splitlines()[ref["line"] - 1] if "line" in ref else raw)
    for token in ref.get("pointer", "").split("/")[1:]:
        token = token.replace("~1", "/").replace("~0", "~")
        value = value[int(token)] if isinstance(value, list) else value[token]
    return value

manifest = read(folder / "manifest.json")
tracked = set(git("diff", "--name-only", "-z", parent, reviewed).decode().strip("\0").split("\0"))
assert len(tracked) == 11
assert {r["path"] for r in manifest["files"]} | {(folder / "manifest.json").as_posix()} == tracked
for row in manifest["files"]:
    use_git_blob = row["path"] in {
        "docs/02_阶段实施方案/Jev/README.md", "docs/03_阶段产出分析/Jev/README.md"
    }
    raw = git("show", f"{reviewed}:{row['path']}") if use_git_blob else Path(row["path"]).read_bytes()
    assert (len(raw), sha(raw)) == (row["bytes"], row["sha256"])
assert not git("diff", "--name-only", "3148e1e55", reviewed, "--", "semantic_pallet_planner/src")
print("final plan manifest 10 items; 11 committed paths including manifest; zero implementation drift")

p = read(folder / "four_slot_plan.json")
s = p["subject"]
c = pointed(s["target_stage"])
task = pointed(s["runtime_task"])
event = c["pending_event"]
assert c["phase"] == "DECISION_READY" and c["cursor"] == 6
assert c["state"]["arrived_ids"] == task["arrival_order"][:6]
assert event["before"] == c["state"] and event["after"] == c["state"]
assert all(event[k] is None for k in ("monitor", "action", "selection", "proposed_action"))
assert [i["item"]["item_id"] for i in c["state"]["pending_items"]] == ["item_01", "item_05", "item_06"]
pool = event["bundle"]["selectable_candidates"]
labels = event["context"]["display_mapping"]
assert len(pool) == len(labels) == 48
assert {digest(a) for a in pool} == {m["candidate_digest"] for m in labels.values()}
strict = read(supplement / "strict_pairs.json")["all_strict_pairs"]
ordered = sorted(strict, key=lambda r: (r["baseline"], r["decision"], r["A"], r["B"]))
assert ordered == strict and len(strict) == 315
first = ordered[0]
assert (first["baseline"], first["decision"], first["fit_relation"]) == (3, 3, "B_STRICT_SUPERSET")
assert set(first["A_fit_ids"]) < set(first["B_fit_ids"]) == {"item_05", "item_06"}
for role, expected_label in (("A", "C11"), ("B", "C25")):
    action = s["actions"][role]
    raw = pointed(action["original_pool_member"])
    assert raw == pointed(action["target_pool_member"])
    assert raw["candidate_id"] == action["candidate_id"] == first[role]
    assert pointed(action["original_mapping"]) == labels[expected_label]
    assert labels[expected_label]["candidate_id"] == action["candidate_id"]
    assert tuple(map(Decimal, raw["oriented_size_mm"])) == tuple(map(Decimal, action["oriented_size_mm"]))
    assert {k: Decimal(str(v)) for k, v in raw["pose"].items()} == {k: Decimal(v) for k, v in action["pose"].items()}
assert [i["item_id"] for i in c["state"]["placed_items"]] == ["item_02", "item_04", "item_03"]
history = s["history"]
assert history["count_in_full_order_metrics"] is True and history["count_in_new_ledger"] is False
for row, saved in zip(history["inherited_commits"], c["state"]["placed_items"], strict=True):
    monitor, commit, ready = (pointed(row[k]) for k in ("monitor", "commit", "ready_state"))
    assert monitor["status"] == "STABLE" and monitor["result_digest"] == digest(monitor["result"])
    assert commit["event"] == "PLACE" and commit["after"] == ready
    assert row["item_id"] == saved["item_id"] == ready["placed_items"][-1]["item_id"]
print("same 48-member original pool and prefix; first pair baseline_3/D0003 B_STRICT_SUPERSET; three stable historical commits")

n = len(task["items"])
v = sum(prod(i["dimensions_mm"].values()) for i in task["items"])
m = sum(Decimal(str(i["mass_kg"])) for i in task["items"])
assert (n, v, m) == (18, 849505750, Decimal("106.187"))
e = p["endpoint_rule"]
assert e["denominator"] == {"items": n, "volume_mm3": v, "mass_kg": str(m)}
assert e["primary_order"] == ["stable_complete", "placed_volume_ratio"]
assert e["delta"] == "B_MINUS_A" and e["ratio_tolerance"] == 1e-9
slots = p["slots"]
assert [s["slot"] for s in slots] == ["A_R1","B_R1","B_R2","A_R2"]
assert [{k: x[k] for k in ("repeat", "A", "B")} for x in p["repeat_pairs"]] == [
    {"repeat":"r1","A":"A_R1","B":"B_R1"}, {"repeat":"r2","A":"A_R2","B":"B_R2"}
]
for k in ("job_id","allocation_id","first_decision_id","first_request_id","job_root","ledger_root","ledger_id"):
    assert len({slot[k] for slot in slots}) == 4
for slot in slots:
    assert slot["status"] == "NOT_RUN" and slot["initial_event_ledger"] == []
    assert slot["authorized_sends"] == slot["actual_sends"] == slot["first_step_send_upper_bound"] == 0
    assert slot["continuation_send_upper_bound"] == n - c["state"]["placed_count"] - 1 == 14
budget = p["budget"]
assert budget["total_theoretical_send_upper_bound"] == sum(s["continuation_send_upper_bound"] for s in slots) == 56
assert budget["real_calls_authorized"] == budget["actual_sends"] == budget["permits_issued"] == 0
assert p["classification"] == "NON_EXECUTABLE" and p["execution_admission"] == "NOT_READY"
assert {"UNASSESSABLE","ERROR","UNKNOWN_SEND","COMMIT_FAILURE"} <= set(p["stopping_rules"]["technical_stop"])
cfg = p["common_policy"]
assert cfg["followup"]["selector"] == "jev_no_memory" and cfg["followup"]["memories"] == []
assert cfg["monitor"]["algorithm"] == "pct_exact_pose_network_v3" and cfg["monitor"]["enabled"] is True
assert cfg["configuration_values"]["max_retries"] == 0
assert p["GP6"] == "PAUSED" and p["PLAN_01"] == "BLOCKED"
print("four planned slots, two pairs, whole-order 18/849505750/106.187; B-minus-A; 14/56 theoretical, authorized zero")

"""Check the C1 live delivery and archived qualification receipts."""
from hashlib import sha256
import json
from pathlib import Path
import subprocess

out = Path("semantic_pallet_planner/outputs")
folder = out/"JEV_JM_C1_LIVE_PRESEND_20261205_01"
base = "253c30a8cd30b56a55d788a8e60a85fb71c74567"
commit = "10ad4fef9b9f9561ece697137326dba3874cf8b2"
index = "docs/03_阶段产出分析/Jev/README.md"

def read(path):
    return json.loads(path.read_bytes())

def git(*args):
    return subprocess.check_output(["git",*args])

def digest(raw):
    return sha256(raw).hexdigest()

def check(rows, revision=None):
    assert len({r["path"] for r in rows}) == len(rows)
    for row in rows:
        path = row["path"]
        raw = git("show",f"{revision}:{path}") if path == index and revision else Path(path).read_bytes()
        assert (len(raw),digest(raw)) == (row["bytes"],row["sha256"]), path
    return len(rows)

m = read(folder/"manifest.json")
assert check(m["files"],commit) == 24
assert check(m["inputs"]) == 7
changed = set(git("diff","--name-only","-z",base,commit).decode().strip("\0").split("\0"))
assert changed == {r["path"] for r in m["files"]} | {(folder/"manifest.json").as_posix()}
print("24 manifest entries + self; exact Git diff; seven pinned inputs unchanged")
for file in ("manifest","handoff","acceptance","prerequisite_gaps"):
    a = read(folder/f"{file}.json")
    assert a["execution_admission"] == "NOT_READY"
    assert a["real_calls"] == a["real_calls_authorized"] == a["credential_reads"] == a["permits_issued"] == 0
    assert set(a["formal_slots"].values()) == set(a["formal_repeat_pairs"].values()) == {"NOT_RUN"}
rec = read(folder/"operator_readback.json")
receipt = rec["receipt"]
assert rec["same_environment_cross_process"] and rec["environment"] == "CURRENT_LINUX_WORKSPACE"
assert rec["launch_present"] is False and rec["real_calls"] == rec["permits_issued"] == 0
assert receipt["status"] == "PRESEND_VALIDATED" and receipt["unsigned_schedule_authorized_calls"] == 0
assert receipt["identity"]["service"]["account_availability"] == "NOT_RUN"
assert len(receipt["slot_bindings"]) == 4 and receipt["proposed_max_sends"] == 56
assert all(x["max_sends"] == 14 and x["forced_sends"] == 0 for x in receipt["slot_bindings"])
print("developer operator receipt: Linux qualification only, zero permissions and all formal slots NOT_RUN")
log = (folder/"live_qualification.log").read_text()
for line in log.splitlines():
    if "{" in line:
        obj = json.loads(line[line.index("{"):])
        print("archived qualification record", list(obj))
assert "6 passed" in log

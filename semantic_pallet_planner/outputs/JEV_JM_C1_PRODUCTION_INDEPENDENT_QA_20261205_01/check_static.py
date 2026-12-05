"""Check the reviewed delivery, scopes, and saved qualification evidence."""
import hashlib
import json
from pathlib import Path
import re
import subprocess

out = Path("semantic_pallet_planner/outputs")
delivery = out / "JEV_JM_C1_PRODUCTION_VERIFICATION_20261205_01"
reviewed = "2687465199df7a8921d3374f7cf4b89ca47b23ba"
base = "a131484b663dac33f4e6a1ba937bbb6ef9c27c6a"
index = "docs/03_阶段产出分析/Jev/README.md"

def sha(raw):
    return hashlib.sha256(raw).hexdigest()

def read(path):
    return json.loads(Path(path).read_bytes())

def verify(rows, revision=None):
    assert len({r["path"] for r in rows}) == len(rows)
    for row in rows:
        path = row["path"]
        raw = subprocess.check_output(["git","show",f"{revision}:{path}"]) if path == index and revision else Path(path).read_bytes()
        assert (len(raw),sha(raw)) == (row["bytes"],row["sha256"]), path

manifest = read(delivery/"manifest.json")
verify(manifest["files"], reviewed)
verify(manifest["inputs"])
tracked_diff = set(subprocess.check_output(["git","diff","--name-only","-z",base,reviewed]).decode().strip("\0").split("\0"))
assert tracked_diff == {row["path"] for row in manifest["files"]} | {(delivery/"manifest.json").as_posix()}
assert len(tracked_diff) == 24
report = Path(manifest["report"])
links = re.findall(r"\]\(([^)]+)\)", report.read_text())
assert all((report.parent/link.split("#",1)[0]).is_file() for link in links)
print("24 paths within delivery scope; 23 manifest outputs and 7 inputs match; report links",len(links))
for name in ("handoff.json","acceptance.json","prerequisite_gaps.json"):
    data = read(delivery/name)
    assert data["execution_admission"] == "NOT_READY"
    assert data["real_calls_authorized"] == data["real_calls"] == data["permits_issued"] == 0
    assert len(data["formal_slots"]) == 4 and set(data["formal_slots"].values()) == {"NOT_RUN"}
    assert len(data["formal_repeat_pairs"]) == 2 and set(data["formal_repeat_pairs"].values()) == {"NOT_RUN"}
    assert data["GP6"] == "PAUSED"
rec = read(delivery/"operator_readback.json")
assert rec["identity"]["service"]["live_identity"] == "UNKNOWN"
assert rec["identity"]["service"]["live_authorization"] == "PENDING"
package = Path("semantic_pallet_planner/src/semantic_pallet_planner")
source = {p.relative_to(package).as_posix(): sha(p.read_bytes())
          for p in package.rglob("*") if p.is_file() and p.suffix in (".py", ".json")
          and not {"tests", "__pycache__"}.intersection(p.relative_to(package).parts)}
assert rec["identity"]["runtime"]["source"] == sha(json.dumps(source, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode())
assert rec["identity"]["metrics_sha256"] == sha(Path("semantic_pallet_planner/src/jev_d1_metrics/__init__.py").read_bytes())
assert len(rec["bindings"]) == 4 and rec["same_environment_cross_process_readback"] is True
print("recorded Linux operator identity is for zero-call verification; service unknown, permits zero and formal slots NOT_RUN")
entries = []
for line in (delivery/"qualification.log").read_text().splitlines():
    raw = line.find("{")
    if raw >= 0:
        entries.append(json.loads(line[raw:]))
data = {k:v for row in entries for k,v in row.items()}
for row in data["first_steps"]:
    assert row["monitor_calls"] == row["commit_calls"] == 1
    assert row["generate_calls"] == row["send_intents"] == 0
assert len(data["first_steps"]) == 4
assert data["whole_order"] == {"items":18,"volume_mm3":849505750,"mass_kg":106.187}
assert data["cross_process_batch"]["status"] == "COMPLETE"
for key,status in (("interrupted_fixture","STOP_TECHNICAL"),("unassessable_fixture","STOP_TECHNICAL"),("cancelled","CANCELLED")):
    batch = data[key]
    assert batch["status"] == status and batch["real_calls"] == 0
    assert [row["status"] for row in batch["slots"]] == [status,"NOT_RUN","NOT_RUN","NOT_RUN"]
assert [r["status"] for r in data["predicted_instability_fixture"]["slots"]] == ["TERMINATED","RUNNING","NOT_RUN","NOT_RUN"]
print("archived qualification: real monitor/commit witnesses, fixture recovery, cancellation, technical and policy stops")

"""Freeze C1 public identities and audit saved prefixes. No geometry imports."""
from collections import Counter
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import json
from pathlib import Path
import re
import subprocess

OUT = Path(__file__).resolve().parent.relative_to(Path.cwd())
BASE = OUT.parent
C1 = BASE / "JEV_JM1_C1_REAL_BASELINES_20261112_01"
B2 = BASE / "JEV_JM1_B2_FREEZE_CLOSURE_20261112_01"
REV1 = BASE / "JEV_JM_REV1_FS_ENGINEERING_20261116_01"
D0 = BASE / "JEV_JM_DESC_D0_20261116_01"
QA = BASE / "JEV_JM_D1_FOLLOWUP_FEASIBILITY_QA_20261205_01"
SRC = Path("semantic_pallet_planner/src/semantic_pallet_planner")
EXPECTED = {2: 8, 3: 7, 5: 10, 6: 5}
EXCLUDE = {(2, 3): "P02_f17e03ef6116", (5, 5): "P04_53bacc63aa29", (6, 3): "P05_392be366b95d"}
HEAD = "1935dabd1fdcf8bdfadd944ef5ecff152ec05c7d"
ACTION = ("candidate_id", "pick_item_id", "pose", "oriented_size_mm")
READS = {}
ARCHIVE = {}


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def digest(value):
    return sha(json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"),
                          allow_nan=False).encode())


def sealed(record):
    return record["record_digest"] == digest({k: v for k, v in record.items() if k != "record_digest"})


def read(path, expected=None, exact=False):
    raw = Path(path).read_bytes()
    actual = sha(raw)
    READS.setdefault(str(path), actual)
    assert READS[str(path)] == actual, f"CHANGED_DURING_READ {path}"
    for bound in (expected, ARCHIVE.get(str(path))):
        assert bound is None or actual == bound, f"ARCHIVE_SHA_CONFLICT {path}"
    return json.loads(raw, parse_float=Decimal if exact else float)


def ref(path, pointer=""):
    return dict(path=str(path), sha256=READS[str(path)], pointer=pointer)


def child(reference, pointer):
    return reference | {"pointer": pointer}


def write(name, data):
    with (OUT / name).open("x") as output:
        json.dump(data, output, indent=2, ensure_ascii=False, allow_nan=False)
        output.write("\n")


def git(*args, cwd=None):
    return subprocess.check_output(["git", *args], cwd=cwd).decode().strip()


def capture_preservation():
    # Git uses quoted paths for non-ASCII unless core.quotePath is disabled.
    paths = git("-c", "core.quotePath=false", "ls-files", "--", str(C1), str(B2),
                str(SRC), str(D0), str(REV1), str(QA), "AGENTS.md", "docs").splitlines()
    main = Path(git("worktree", "list", "--porcelain").splitlines()[0].removeprefix("worktree "))
    locks = git("ls-files", "--others", "--exclude-standard", cwd=main).splitlines()
    assert len(locks) == 10 and all(Path(path).name == ".writer.lock" for path in locks)
    assert not git("diff", "--name-only", cwd=main) and not git("diff", "--cached", "--name-only", cwd=main)
    return dict(repository_files={p: sha(Path(p).read_bytes()) for p in paths},
                main_root=str(main), main_untracked={p: sha((main / p).read_bytes()) for p in locks})


def ordinal(decision_id):
    return int(re.search(r"_D(\d+)$", decision_id).group(1))


def public_record(baseline, entry):
    directory = C1 / f"public/baseline_{baseline}"
    public_ref = entry["public_ref"]
    public_path = directory / public_ref["path"]
    assert public_path.parent.parent == directory and public_path.name == "public.json"
    public = read(public_path, public_ref["sha256"])
    decision_id = entry["decision_id"]
    assert public["decision_id"] == decision_id and public["decision_ordinal"] == ordinal(decision_id)
    paths = {key: directory / public[key + "_ref"]["path"] for key in ("prefix", "pool")}
    for key, path in paths.items():
        assert path == public_path.with_name(key + ".json")
        read(path, public[key + "_ref"]["sha256"])
    state = read(paths["prefix"], exact=True)
    pool = read(paths["pool"], exact=True)
    exact_public = read(public_path, exact=True)
    assert exact_public["public_state"] == state
    assert len(pool) == len(exact_public["pool"]) == entry["candidate_count"]
    for raw, projected in zip(pool, exact_public["pool"], strict=True):
        assert raw == projected["frozen_candidate"]
        assert all(raw[k] == projected[k] for k in ACTION)
    ids = [a["candidate_id"] for a in pool]
    assert len(ids) == len(set(ids)), "DUPLICATE_CANDIDATE_ID"
    return dict(public=ref(public_path), prefix=ref(paths["prefix"]), pool=ref(paths["pool"]),
                candidate_ids=sorted(ids), task_id=public["task_id"], source_group=public["source_group"])


def freeze():
    assert git("rev-parse", "HEAD") == HEAD
    assert git("rev-parse", "dev/jev-select") == git("rev-parse", "origin/dev/jev-select") == HEAD
    preservation = capture_preservation()
    write("preservation_before.json", preservation)
    for package in (C1, B2, QA):
        for row in read(package / "delivery_manifest.json")["files"]:
            if row["path"] in ARCHIVE:
                assert ARCHIVE[row["path"]] == row["sha256"]
            ARCHIVE[row["path"]] = row["sha256"]
    c1 = read(C1 / "handoff.json")
    assert c1["frozen_parent"] == str(B2 / "handoff.json")
    b2 = read(B2 / "handoff.json")
    assert b2["source_manifest"] == "source_manifest.json"
    review = read(QA / "next_stage_admission.json")
    assert review["decision"] == "STOP_INSUFFICIENT_OTHER_STATE_MATERIAL"
    source = BASE / "JEV_JM_REV0_DESIGN_20261116_01/source_role_matrix.json"
    source_rows = read(source)["rows"]
    d0_inventory_path = REV1 / "saved_input_inventory.json"
    d0_inventory = read(d0_inventory_path)["points"]
    d0_points = {item["point_id"] for item in read(D0 / "diagnostic_summary.json")["states"]}
    d0_state_pool = {(p["state"]["sha256"], p["pool"]["sha256"]) for p in d0_inventory}
    d0_by_path = {p["state"]["path"]: (i, p) for i, p in enumerate(d0_inventory)}
    fork_plan = C1 / "fork_plan.json"
    point_decision = {p["point_id"]: (i, p["decision_id"]) for i, p in enumerate(read(fork_plan)["points"])}
    registered, skipped, gaps, duplicates = [], [], [], []
    seen_decisions, seen_state_pool = set(), set()
    for baseline, expected in EXPECTED.items():
        index = C1 / f"public/baseline_{baseline}/index.json"
        data = read(index)
        assert data["all_saved_context_decisions"] == len(data["decisions"])
        for j, entry in sorted(enumerate(data["decisions"]), key=lambda x: ordinal(x[1]["decision_id"])):
            decision_id = entry["decision_id"]
            decision = ordinal(decision_id)
            row = dict(baseline=baseline, decision=decision, decision_id=decision_id,
                       index=ref(index, f"/decisions/{j}"), index_status=entry["status"],
                       candidate_count=entry["candidate_count"])
            if entry["status"] != "PUBLIC_SAVED":
                skipped.append(row | {"reason": "INDEX_NOT_PUBLIC_SAVED"})
                continue
            try:
                row.update(public_record(baseline, entry))
                origin_index, origin = next((i, p) for i, p in enumerate(source_rows)
                                            if row["task_id"] in p["variants"] and p["source_group"] == row["source_group"])
                row["original_order"] = origin["original_source"]
                row["component"] = origin["component"]
                row["source"] = ref(source, f"/rows/{origin_index}")
                point = EXCLUDE.get((baseline, decision))
                identity = (row["prefix"]["sha256"], row["pool"]["sha256"])
                if point is not None:
                    d0_idx, old = d0_by_path[row["prefix"]["path"]]
                    assert old["point_id"] == point and point in d0_points
                    assert identity == (old["state"]["sha256"], old["pool"]["sha256"])
                    plan_index, historical_decision_id = point_decision[point]
                    assert historical_decision_id == decision_id
                    skipped.append(row | dict(reason="D0_IDENTITY_EXCLUSION", point_id=point,
                                              d0_inventory=ref(d0_inventory_path, f"/points/{d0_idx}"),
                                              d0_decision=ref(fork_plan, f"/points/{plan_index}/decision_id")))
                    continue
                if decision_id in seen_decisions or identity in seen_state_pool or identity in d0_state_pool:
                    duplicates.append(row)
                    raise AssertionError("REPEATED_DECISION_OR_STATE_POOL_IDENTITY")
                seen_decisions.add(decision_id)
                seen_state_pool.add(identity)
                row["geometry_material"] = "PUBLIC_FILES_BOUND"
            except (AssertionError, OSError, KeyError, StopIteration, ValueError) as exc:
                row["geometry_material"] = "MISSING" if isinstance(exc, FileNotFoundError) else "INVALID_INPUT"
                row["gap"] = f"{type(exc).__name__}: {exc}"
                gaps.append(row)
                if (baseline, decision) in EXCLUDE:
                    skipped.append(row | {"reason": "D0_EXCLUSION_IDENTITY_UNVERIFIED"})
                    continue
            registered.append(row)
        actual = sum(r["baseline"] == baseline for r in registered)
        if actual != expected:
            gaps.append(dict(baseline=baseline, status="INDEX_COUNT_MISMATCH", actual=actual, expected=expected))
    result = dict(version="jm_c1_saved_fit_freeze_v1", frozen_utc=datetime.now(timezone.utc).isoformat(),
                  head=HEAD, index_layout="C1/public/baseline_N/index.json",
                  top_level_public_index_present=(C1 / "public/index.json").exists(),
                  scope="PUBLIC_SAVED then three D0 state+decision exclusions",
                  order=["baseline numeric", "actual decision ordinal numeric", "candidate A ID", "candidate B ID"],
                  expected_states=EXPECTED, expected_eligible_states=22, expected_eligible_pairs=3392,
                  geometry=dict(mode="FULL_POOL", algorithm="jm_fs_floor_grid_neighbor_v1",
                                pair_contract="D0 §3.2–3.4", aggregate_pair_scope="30 archived states"),
                  registered=registered, excluded=skipped, gaps=gaps, duplicate_identities=duplicates,
                  source_roles=[dict(ref=ref(source, f"/rows/{i}"), row=row) for i, row in enumerate(source_rows)
                                if row["original_source"] in {x.get("original_order") for x in registered}],
                  frozen_files=READS.copy(), historical_file_receipts=ARCHIVE.copy())
    # Keep the archive hash lookup limited to the permitted public and private material.
    result["historical_file_receipts"] = {
        p: h for p, h in ARCHIVE.items() if p in READS or any(
            p.startswith(str(B2 / f"materials/future_runs/baseline_{i}") + "/") and
            (p.endswith("/activation.json") or "/stages/" in p or "/ledger/contexts/" in p)
            for i in EXPECTED)
    }
    write("freeze_manifest.json", result)
    write("freeze_receipt.json", dict(freeze_sha256=sha((OUT / "freeze_manifest.json").read_bytes()),
                                    time_utc=datetime.now(timezone.utc).isoformat(), fit_results_computed=0))
    print(json.dumps(dict(states=len(registered), exclusions=len(skipped), gaps=gaps), ensure_ascii=False))


if __name__ == "__main__":
    freeze()

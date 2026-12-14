"""Verify delivery from saved bytes without geometry or execution imports."""
import ast
from collections import Counter, defaultdict
from decimal import Decimal
from itertools import combinations
import json
from pathlib import Path

from audit import HEAD, OUT, digest, git, read, ref, sha, write

REPORT = Path("docs/03_阶段产出分析/Jev/Jev_JM-D1_C1保存状态与原候选池离线增补_20261205_01.md")
STRICT = ("A_STRICT_SUPERSET", "B_STRICT_SUPERSET")


def checked(reference):
    return read(reference["path"], reference["sha256"], exact=True)


def pointer(data, path):
    for token in path.split("/")[1:]:
        key = token.replace("~1", "/").replace("~0", "~")
        data = data[int(key)] if isinstance(data, list) else data[key]
    return data


def classify(a, b):
    ap, bp = a["pose"], b["pose"]
    if ap["z_base_mm"] != 0 or bp["z_base_mm"] != 0:
        return "OUT_OF_SCOPE_NONFLOOR"
    if a["pick_item_id"] != b["pick_item_id"]:
        return "OUT_OF_SCOPE_CROSS_BOX"
    if ap["yaw_deg"] != bp["yaw_deg"]:
        return "OUT_OF_SCOPE_YAW"
    assert a["oriented_size_mm"] == b["oriented_size_mm"]
    return "DUPLICATE_EXACT_ACTION" if ap == bp else "ELIGIBLE_FS_PAIR"


def verify_output():
    summary = read(OUT / "fit_summary.json")
    state_index = read(OUT / "state_inventory.json")
    records = state_index["states"]
    assert [r["decision_id"] for r in records] == [r["decision_id"] for r in summary["states"]]
    by_baseline = defaultdict(Counter)
    by_class, by_fit = Counter(), Counter()
    strict = []
    for index, (fit, state) in enumerate(zip(summary["states"], records, strict=True)):
        assert fit["geometry_result"] in ("VALUE", "NOT_APPLICABLE")
        assert state["geometry_material"] == "PUBLIC_FILES_BOUND"
        assert state["public_private_identity"] == "MATCH"
        assert state["prefix_evidence"] == "EVIDENCE_COMPLETE_PENDING_QA"
        origin_pool = checked(state["pool"])
        inp = checked(fit["input"])
        sem = read(fit["result"]["path"], fit["result"]["sha256"])["semantic"]
        assert sem["input_sha256"] == fit["input"]["sha256"]
        assert sem["semantic_digest"] == digest({k: v for k, v in sem.items()
                                                  if k not in ("semantic_digest", "input_sha256", "cost")})
        assert inp["provenance"] == dict(state_sha256=state["prefix"]["sha256"], pool_sha256=state["pool"]["sha256"])
        assert len(origin_pool) == len(inp["pool"]) == fit["candidate_count"]
        for raw, projected in zip(origin_pool, inp["pool"], strict=True):
            assert projected["candidate_id"] == raw["candidate_id"]
            assert projected["pick_item_id"] == raw["pick_item_id"]
            assert [Decimal(v) for v in projected["oriented_size_mm"]] == raw["oriented_size_mm"]
            assert {k: Decimal(v) for k, v in projected["pose"].items()} == raw["pose"]
        pool = {a["candidate_id"]: a for a in origin_pool}
        results = {a["candidate_id"]: a for a in sem["actions"]}
        assert sorted(pool) == state["candidate_ids"] == sem["descriptor_scope"]["action_ids"]
        assert pool.keys() == results.keys()
        pair_file = Path(fit["pairs"]["path"])
        lines = pair_file.read_bytes()
        assert sha(lines) == fit["pairs"]["sha256"]
        counts = by_baseline[state["baseline"]]
        counts["states"] += 1
        counts["actions"] += len(pool)
        counts["pairs"] += fit["pairs_written"]
        counts["inherited_place_instances"] += len(state["inherited_commits"])
        eligible_here = strict_here = False
        for offset, ((a, b), line) in enumerate(zip(combinations(sorted(pool), 2), lines.splitlines(), strict=True)):
            pair = json.loads(line)
            assert (a, b) == (pair["A"], pair["B"])
            label = classify(pool[a], pool[b])
            assert pair["classification"] == label
            by_class[label] += 1
            if label != "ELIGIBLE_FS_PAIR":
                assert pair["fit_relation"] is None
                continue
            eligible_here = True
            counts["eligible_pairs"] += 1
            for role, cid, src, res in zip(("A", "B"), (a, b), pair["input_pointers"], pair["result_pointers"], strict=True):
                assert pointer(inp, src)["candidate_id"] == cid == pointer({"semantic": sem}, res)["candidate_id"]
                assert results[cid]["status"] == "VALUE"
                assert pair[role + "_fit_ids"] == results[cid]["fit_ids"]
                assert set(results[cid]["fit_ids"]) <= {x["item_id"] for x in inp["state"]["buffer"]} - {pool[cid]["pick_item_id"]}
            fa, fb = set(pair["A_fit_ids"]), set(pair["B_fit_ids"])
            relation = ("A_STRICT_SUPERSET" if fa > fb else "B_STRICT_SUPERSET" if fb > fa
                        else "TRADEOFF" if fa != fb else "NO_DIRECTION")
            assert pair["fit_relation"] == relation
            by_fit[relation] += 1
            counts[relation] += 1
            if relation in STRICT:
                strict_here = True
                strict.append(dict(baseline=state["baseline"], decision=state["decision"],
                                   decision_id=state["decision_id"], original_order=state["original_order"],
                                   component=state["component"], A=a, B=b, fit_relation=relation,
                                   A_fit_ids=pair["A_fit_ids"], B_fit_ids=pair["B_fit_ids"],
                                   pair_record=fit["pairs"] | {"line": offset + 1},
                                   state_pointer=f"/states/{index}", prefix_evidence=state["prefix_evidence"],
                                   stage_sequence=state["stage_sequence"], target=state["target"],
                                   original_actions=[state["pool"] | {"pointer": f"/{i}"}
                                                     for cid in (a, b) for i, action in enumerate(origin_pool)
                                                     if action["candidate_id"] == cid],
                                   projected_actions=[pointer(inp, p) for p in pair["input_pointers"]]))
        counts["eligible_states"] += int(eligible_here)
        counts["strict_states"] += int(strict_here)
    assert all(by_class[k] == v for k, v in summary["classifications"].items())
    assert all(by_fit[k] == v for k, v in summary["eligible_fit_relations"].items())
    assert sum(by_class.values()) == summary["all_pairs"] == summary["pairs_written"]
    assert by_class["ELIGIBLE_FS_PAIR"] == 3392 and sum(c["eligible_states"] for c in by_baseline.values()) == 22
    assert [x["states"] for x in by_baseline.values()] == [8, 7, 10, 5]
    assert len(set(x["original_order"] for x in records)) == 3
    assert len(set(x["component"] for x in records)) == 2
    source = read(OUT / "source_inventory.json")
    for row in source["baselines"]:
        raw = checked(row["source_register"])
        register = pointer(raw, row["source_register"]["pointer"])
        assert register["id"] == row["task_id"] if "id" in register else register["existing_id"] == row["task_id"]
    assert len({(r["prefix"]["sha256"], r["pool"]["sha256"]) for r in records}) == 30
    candidate = next((r for r in strict if r["prefix_evidence"] == "EVIDENCE_COMPLETE_PENDING_QA"), None)
    summary_check = dict(version="jm_c1_delivery_check_v1", head=HEAD, by_baseline=by_baseline,
                         all_pairs=sum(by_class.values()), eligible_pairs=sum(by_fit.values()),
                         eligible_states=sum(c["eligible_states"] for c in by_baseline.values()),
                         strict_pairs=len(strict), strict_states=sum(c["strict_states"] for c in by_baseline.values()),
                         unknown_pairs=by_class["UNKNOWN"] + by_fit["UNKNOWN"], unidentified_pair_slots=0,
                         pair_classes=dict(by_class), fit_relations=dict(by_fit),
                         prefix_evidence_complete=len(records), source_register_rows_checked=len(source["baselines"]))
    return strict, candidate, summary_check


def preservation():
    start = read(OUT / "preservation_before.json")
    main = Path(start["main_root"])
    tracked = {p: sha(Path(p).read_bytes()) for p in start["repository_files"]}
    locks = {p: sha((main / p).read_bytes()) for p in start["main_untracked"]}
    changed = [p for p, h in tracked.items() if h != start["repository_files"][p]]
    assert not changed and locks == start["main_untracked"]
    assert git("rev-parse", "HEAD") == git("rev-parse", "HEAD", cwd=main) == HEAD
    assert git("rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}", cwd=main) == "origin/dev/jev-select"
    assert git("symbolic-ref", "--short", "HEAD", cwd=main) == "dev/jev-select"
    assert not git("diff", "--name-only", cwd=main) and not git("diff", "--cached", "--name-only", cwd=main)
    assert not git("diff", "--name-only") and not git("diff", "--cached", "--name-only")
    assert set(git("ls-files", "--others", "--exclude-standard", cwd=main).splitlines()) == set(locks)
    assert not git("diff", "--check")
    for script in OUT.glob("*.py"):
        ast.parse(script.read_text())
    return dict(version="jm_c1_source_preservation_v1", before_ref=ref(OUT / "preservation_before.json"),
                tracked_rechecked=len(tracked), digest_of_tracked_hashes=digest(tracked), changed=changed,
                main_worktree_untracked_lock_hashes=locks, main_worktree_tracked_status="CLEAN",
                delivery_worktree_tracked_status="CLEAN", staged_status="CLEAN_BOTH",
                actual_head=HEAD, git_diff_check="PASS")


def close():
    strict, candidate, checks = verify_output()
    print(json.dumps(dict(checks=checks, first=candidate), ensure_ascii=False))
    write("strict_pairs.json", dict(version="jm_c1_strict_pairs_v1", order="freeze order",
                                    first_evidence_complete=candidate, all_strict_pairs=strict))
    write("verification.json", checks)
    write("preservation_receipt.json", preservation())


if __name__ == "__main__":
    close()

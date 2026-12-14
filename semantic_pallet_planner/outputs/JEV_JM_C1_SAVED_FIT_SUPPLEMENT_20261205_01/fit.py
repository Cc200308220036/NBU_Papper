"""Project frozen public inputs, then evaluate the original full-pool Fit."""
import argparse
from collections import Counter
from datetime import datetime, timezone
import importlib.util
import itertools
import json
from math import comb
from pathlib import Path
import platform

from audit import D0, OUT, read, sha, write
from semantic_pallet_planner.jev_select import packaging_fs_geometry as geometry


def load_d0():
    spec = importlib.util.spec_from_file_location("archived_d0", D0 / "diagnose.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def bytes_at(reference):
    raw = Path(reference["path"]).read_bytes()
    if sha(raw) != reference["sha256"]:
        raise ValueError("FROZEN_PUBLIC_SHA_CONFLICT")
    return raw


def evidence(path, pointer=""):
    return dict(path=str(path), sha256=sha(path.read_bytes()), pointer=pointer)


def state_dir(row):
    return OUT / f'baseline_{row["baseline"]}/D{row["decision"]:04d}'


def check_freeze():
    frozen = OUT / "freeze_manifest.json"
    receipt = read(OUT / "freeze_receipt.json")
    assert sha(frozen.read_bytes()) == receipt["freeze_sha256"] and receipt["fit_results_computed"] == 0
    return receipt


def prepare():
    receipt = check_freeze()
    frozen = read(OUT / "freeze_manifest.json")
    d0 = load_d0()
    states = []
    for row in frozen["registered"]:
        r = {k: row[k] for k in ("baseline", "decision", "decision_id", "geometry_material", "candidate_count")}
        if row["geometry_material"] != "PUBLIC_FILES_BOUND":
            states.append(r | {"reason": row.get("gap"), "theoretical_pairs": comb(row["candidate_count"], 2)})
            continue
        r.update(prefix=row["prefix"], pool=row["pool"], candidate_ids=row["candidate_ids"])
        directory = state_dir(r)
        directory.mkdir(parents=True)
        try:
            raw, input_hash = geometry.from_saved_public(bytes_at(r["prefix"]), bytes_at(r["pool"]),
                                                         state_sha256=r["prefix"]["sha256"],
                                                         pool_sha256=r["pool"]["sha256"], mode="FULL_POOL")
            projected = json.loads(raw)
            actions = {a["candidate_id"]: a for a in projected["pool"]}
            assert sorted(actions) == r["candidate_ids"]
            r["preflight_classification"] = dict(Counter(
                d0.classify(actions[a], actions[b]) for a, b in itertools.combinations(sorted(actions), 2)))
            path = directory / "full_pool_input.json"
            with path.open("xb") as stream:
                stream.write(raw)
            r["input"] = evidence(path)
            assert r["input"]["sha256"] == input_hash
        except (ValueError, OSError, KeyError, AssertionError) as exc:
            r["reason"] = str(exc)
            r["geometry_material"] = "MISSING" if isinstance(exc, FileNotFoundError) else "INVALID_INPUT"
        r["theoretical_pairs"] = comb(r["candidate_count"], 2)
        states.append(r)
    eligible = [r.get("preflight_classification", {}).get("ELIGIBLE_FS_PAIR", 0) for r in states]
    write("geometry_scope.json", dict(version="jm_c1_public_geometry_scope_v1", frozen_utc=datetime.now(timezone.utc).isoformat(),
                                     freeze_sha256=receipt["freeze_sha256"], states=states,
                                     eligible_states=sum(n > 0 for n in eligible), eligible_pairs=sum(eligible),
                                     all_pairs=sum(r["theoretical_pairs"] for r in states),
                                     algorithm=geometry.JM_FS_ALGORITHM, budget=geometry.BUDGET,
                                     fit_results_computed=0))
    write("pre_fit_receipt.json", dict(geometry_scope=evidence(OUT / "geometry_scope.json"),
                                     time_utc=datetime.now(timezone.utc).isoformat(),
                                     original_freeze=receipt["freeze_sha256"], fit_results_computed=0))
    print(dict(states=len(states), eligible_states=sum(n > 0 for n in eligible), eligible_pairs=sum(eligible)))


def evaluate():
    receipt = read(OUT / "pre_fit_receipt.json")
    check_freeze()
    scope = json.loads(bytes_at(receipt["geometry_scope"]))
    assert scope["fit_results_computed"] == 0
    assert scope["budget"] == geometry.BUDGET and scope["algorithm"] == geometry.JM_FS_ALGORITHM
    d0 = load_d0()
    total_class, total_fit, total_area = Counter(), Counter(), Counter()
    summaries = []
    evaluations = 0
    for row in scope["states"]:
        r = dict(row)
        directory = state_dir(row)
        directory.mkdir(parents=True, exist_ok=True)
        pairs = []
        if "input" in row:
            raw = bytes_at(row["input"])
            inp = json.loads(raw)
            result = geometry.evaluate(raw, expected_sha256=row["input"]["sha256"])
            evaluations += 1
            d = directory.relative_to(OUT)
            write(d / "full_pool_result.json", result)
            result_path = directory / "full_pool_result.json"
            r["result"] = evidence(result_path)
            sem = result["semantic"]
            r.update(geometry_result=sem["status"], geometry_reason=sem["reason"])
            try:
                actions, descriptors = d0.validate_saved(inp, result, sha(raw))
            except d0.Invalid as exc:
                r["result_validation_gap"] = str(exc)
                r["geometry_result"] = "INVALID_INPUT"
                actions, descriptors = {}, {}
            pairs = d0.inventory(inp, actions, descriptors)
            assert dict(Counter(p["classification"] for p in pairs)) == r["preflight_classification"]
            action_indexes = {a["candidate_id"]: i for i, a in enumerate(inp["pool"])}
            result_indexes = {a["candidate_id"]: i for i, a in enumerate(sem["actions"])}
            for pair in pairs:
                pair["input_pointers"] = [f'/pool/{action_indexes[pair[role]]}' for role in ("A", "B")]
                pair["result_pointers"] = [f'/semantic/actions/{result_indexes[pair[role]]}'
                                           if pair[role] in result_indexes else None for role in ("A", "B")]
                if pair["fit_relation"] == "UNKNOWN":
                    pair["reason"] = r.get("result_validation_gap", sem["reason"])
        else:
            r.update(geometry_result=row["geometry_material"], geometry_reason=row.get("reason"))
            for a, b in itertools.combinations(row.get("candidate_ids", []), 2):
                pairs.append(dict(A=a, B=b, classification="UNKNOWN", fit_relation="UNKNOWN",
                                  reason=r["geometry_result"], area_status="NOT_APPLICABLE"))
        with (directory / "pairs.jsonl").open("x") as stream:
            for pair in pairs:
                stream.write(json.dumps(pair, ensure_ascii=False, separators=(",", ":")) + "\n")
        r["pairs"] = evidence(directory / "pairs.jsonl")
        r["pairs_written"] = len(pairs)
        r["unidentified_pair_slots"] = row["theoretical_pairs"] - len(pairs)
        assert r["unidentified_pair_slots"] >= 0
        classes = Counter(p["classification"] for p in pairs)
        relations = Counter(p["fit_relation"] for p in pairs if p["classification"] == "ELIGIBLE_FS_PAIR")
        areas = Counter(p["area_status"] for p in pairs if p["fit_relation"] == "NO_DIRECTION")
        r["classifications"] = dict(classes)
        r["eligible_fit_relations"] = dict(relations)
        r["equal_fit_areas"] = dict(areas)
        total_class.update(classes)
        total_fit.update(relations)
        total_area.update(areas)
        summaries.append(r)
    write("fit_summary.json", dict(version="jm_c1_saved_fit_summary_v1", python=platform.python_version(),
                                  geometry_scope=receipt["geometry_scope"], geometry_evaluations=evaluations,
                                  classifications={k: total_class[k] for k in d0.CLASSES},
                                  eligible_fit_relations={k: total_fit[k] for k in d0.RELATIONS},
                                  equal_fit_areas={k: total_area[k] for k in
                                                   ("EQUAL_FIT_AREA_DIFF", "EQUAL_FIT_AREA_EQUAL", "UNKNOWN")},
                                  pairs_written=sum(r["pairs_written"] for r in summaries),
                                  unidentified_pair_slots=sum(r["unidentified_pair_slots"] for r in summaries),
                                  all_pairs=scope["all_pairs"], states=summaries))
    print(dict(evaluations=evaluations, classifications=total_class, fit=total_fit, equal_fit=total_area))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("prepare", "evaluate"))
    args = parser.parse_args()
    {"prepare": prepare, "evaluate": evaluate}[args.action]()

"""Run E4e offline against the sealed Pool-2 inputs and M0 receipts."""
from pathlib import Path

from semantic_pallet_planner.jev_select.config import generator_config_for
from semantic_pallet_planner.jev_select.tier_e import (
    M5Policy, collect_runtime_env, file_sha256, pool1_isolation_guard, write_json, write_text,
)
from semantic_pallet_planner.jev_select.tier_e.m5_policy import ONE, TWO
from semantic_pallet_planner.o4.extensions.e2.candidates import _cached_generation

from e4e_archive import ARCHIVES, START_PLAN_SHA, archives
from e4e_branch import BranchAudit, summarize
from e4e_data import OUTPUTS, POOL_SHA, REFERENCE_SHA, PoolBoundary, inputs, reference, require
from e4e_replay import CAP, INPUT_FACTOR, OUTPUT_RESERVE, RAW_CAP, audit_wire, compare_e4d, play, policy_adapter
from e4e_report import render

OUTPUT = OUTPUTS / "EXP_TIER_E_20261213_E4E_M5_PROD_AND_R22_OFFLINE"


def replay_order(cid, task, config, saved, *, measure):
    generator = generator_config_for(config)
    rows, wire = [], None
    _cached_generation.cache_clear()
    for arm in (ONE, TWO):
        choice = policy_adapter(M5Policy(arm, generator))
        result = play(task, config, choice)
        rows.append(compare_e4d(result, choice.audits, saved[(cid, arm)]))
        if arm == TWO and measure:
            wire = audit_wire(result)
    return rows, wire


def run_matrix(repo, boundary):
    frozen, saved = reference(repo)
    cids = sorted(frozen["task_digests"])
    receipts = archives(repo, set(cids))
    equivalence, wire, pairs = [], {}, []
    for cid, task, config in inputs(repo, boundary, frozen):
        rows, wire[cid] = replay_order(cid, task, config, saved, measure=True)
        equivalence.extend(rows)
        audit = BranchAudit(task, config)
        for receipt in receipts:
            if receipt.cid == cid:
                pairs.append(audit.compare(receipt))
        print(f"{cid}: E4d {rows[0]['placed_items']}/{rows[1]['placed_items']}, "
              f"{len(audit.targets)} M0 prefixes and {len(audit.outcomes)} distinct fork actions", flush=True)
    require(len(equivalence) == 24 and set(wire) == set(cids) and len(pairs) == len(receipts),
            "Incomplete E4e matrix")
    return {
        "frozen_config": frozen, "equivalence": equivalence, "wire_by_order": wire, "m0_slots": pairs,
        "prior": summarize(pairs, cids),
    }


def main():
    repo = Path.cwd()
    output = repo / OUTPUT
    require((output / "exp_card.md").is_file(), "Missing E4e experiment card")
    runtime = collect_runtime_env(repo)
    require(runtime["git_head"] != "UNKNOWN", "Git baseline unavailable")
    with PoolBoundary(repo).protect() as boundary, pool1_isolation_guard() as guard:
        metrics = run_matrix(repo, boundary)
        require(boundary.opens == len(boundary.decoded) == 12 and not boundary.blocked
                and not any(guard.values()), "Isolation or decoding denominator changed")
        script_root = Path(__file__).resolve().parent
        production = repo / "semantic_pallet_planner/src/semantic_pallet_planner/jev_select/tier_e"
        sources = [*script_root.glob("e4e_*.py"), *production.glob("m5_*.py"), production / "__init__.py",
                   *repo.glob("semantic_pallet_planner/tests/unit/test_e4e_*.py"), output / "exp_card.md"]
        metrics.update({
            "scope": "EXPOSED_EXPLORATION", "runtime": runtime,
            "pool_sha256": POOL_SHA, "e4d_metrics_sha256": REFERENCE_SHA,
            "m0_plan_sha256": START_PLAN_SHA,
            "m0_results_sha256": {key: value[1] for key, value in ARCHIVES.items()},
            "source_sha256": {str(path.relative_to(repo)): file_sha256(path) for path in sorted(sources)},
            "model_api_calls": 0, "wire_limits": {"raw_bytes": RAW_CAP, "joint_tokens": CAP,
                                                "input_factor": str(INPUT_FACTOR), "reserve": OUTPUT_RESERVE},
            "isolation": dict(guard, pool2_raw_opens=boundary.opens, pool2_decoded_keys=boundary.decoded,
                              blocked_tier_p_or_corpus=boundary.blocked),
        })
        metrics["isolation"]["blocked_sensitive_file"] = metrics["isolation"].pop("blocked_credentials")
        summary = render(metrics)
        write_json(output / "metrics.json", metrics)
        write_text(output / "summary.md", summary)


if __name__ == "__main__":
    main()

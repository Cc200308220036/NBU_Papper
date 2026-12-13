"""Audit archived E4b decisions and execute the isolated E4c matrix."""
from pathlib import Path

from semantic_pallet_planner.jev_select.config import generator_config_for
from semantic_pallet_planner.jev_select.tier_e import file_sha256, pool1_isolation_guard, read_git_head, write_json, write_text
from semantic_pallet_planner.o4.extensions.e2.candidates import _cached_generation

from e4b_data import BASELINE_SHA, POOL_SHA, PoolBoundary, baseline_archive, inputs, require
from e4b_run import run_arm
from e4c_audit import ARCHIVE_SHA, SIZE_STOP, audit_targets, byte_audit, replay_target, support_audit
from e4c_policy import (
    ONE, TWO, COVERAGE_WEIGHT, MARGIN_TARGET, MARGIN_WEIGHT, RATIO_WEIGHT,
    SUCCESSOR_LIMIT, SUCCESSOR_WEIGHT, SUPPORT_TARGET, Policy,
)
from e4c_report import aggregate, render

OUTPUT = Path("semantic_pallet_planner/outputs/EXP_TIER_E_20261213_E4C_M5_SUPPORT_ROBUST_OFFLINE")
RULES = {
    "support_target": SUPPORT_TARGET, "margin_target": MARGIN_TARGET,
    "support_weight": RATIO_WEIGHT, "margin_weight": MARGIN_WEIGHT,
    "successor_weight": SUCCESSOR_WEIGHT, "successor_limit": SUCCESSOR_LIMIT,
    "coverage_weight": COVERAGE_WEIGHT,
}


def run_matrix(repo, head, boundary):
    baseline, frozen = baseline_archive(repo, head)
    targets = audit_targets(repo, frozen)
    rows, reports, payload = list(baseline.values()), [], None
    for cid, task, config in inputs(repo, boundary, frozen, baseline):
        generator = generator_config_for(config)
        require(generator == frozen["generator"], "Generator differs from baseline")
        _cached_generation.cache_clear()
        for saved in (r for r in targets if r["cid"] == cid):
            print(f"{cid} E4b audit {saved['arm']}", flush=True)
            terminal = replay_target(task, config, saved)
            if saved["stop"] == SIZE_STOP:
                payload = byte_audit(saved, terminal, task, config)
                print(f"E4b raw {payload['raw_bytes']} B / compact {payload['compact_bytes']} B", flush=True)
            else:
                reports.append(support_audit(saved, terminal))
        for arm in (ONE, TWO):
            row = run_arm(cid, task, config, Policy(arm, generator))
            row["timing_origin"] = "E4c measured"
            rows.append(row)
            print(f"{cid} {arm}: {row['placed_items']}, {row['stop']}, P95 {row['timing']['p95_ms']}", flush=True)
    require(len({(r["cid"], r["arm"]) for r in rows}) == len(rows) == 36, "Incomplete matrix")
    require(len(reports) == 5 and payload is not None, "Incomplete E4b audit")
    return rows, frozen, {"support": reports, "bytes": payload}


def main():
    repo = Path.cwd()
    head = read_git_head(repo)
    with PoolBoundary(repo).protect() as boundary, pool1_isolation_guard() as guard:
        rows, config, replay = run_matrix(repo, head, boundary)
        require(boundary.opens == len(boundary.decoded) == len(set(boundary.decoded)) == 12
                and not boundary.blocked and not any(guard.values()), "Unexpected data access or denominator")
        audit = dict(guard)
        audit["blocked_sensitive_file"] = audit.pop("blocked_credentials")
        audit.update(pool2_raw_opens=boundary.opens, pool2_decoded_keys=boundary.decoded,
                     blocked_data_access=boundary.blocked)
        files = [*Path(__file__).parent.glob("e4c_*.py"), *Path(__file__).parent.glob("e4b_*.py")]
        metrics = {
            "scope": "EXPOSED_EXPLORATION", "base_git_head": head, "pool_sha256": POOL_SHA,
            "baseline_sha256": BASELINE_SHA, "e4b_archive_sha256": ARCHIVE_SHA,
            "source_sha256": {p.name: file_sha256(p) for p in files},
            "config": config, "rules": RULES, "isolation": audit, "model_api_calls": 0,
            "rows": rows, "e4b_replays": replay,
        }
        metrics["aggregates"], metrics["go"] = aggregate(metrics)
        report = render(metrics)
        write_json(repo / OUTPUT / "metrics.json", metrics)
        write_text(repo / OUTPUT / "summary.md", report)


if __name__ == "__main__":
    main()

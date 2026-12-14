"""Execute E4d with the existing isolated offline episode harness."""
from pathlib import Path

from semantic_pallet_planner.jev_select.config import generator_config_for
from semantic_pallet_planner.jev_select.tier_e import file_sha256, pool1_isolation_guard, read_git_head, write_json, write_text
from semantic_pallet_planner.o4.extensions.e2.candidates import _cached_generation

from e4b_data import BASELINE_SHA, POOL_SHA, PoolBoundary, baseline_archive, inputs, require
from e4b_run import run_arm
from e4c_run import RULES
from e4d_audit import ARCHIVE_SHA, inspect, targets
from e4d_policy import ONE, TWO, Policy
from e4d_report import aggregate, render

OUTPUT = Path("semantic_pallet_planner/outputs/EXP_TIER_E_20261213_E4D_M5_TOPDOWN_CLEARANCE_OFFLINE")


def run_matrix(repo, head, boundary):
    baseline, frozen = baseline_archive(repo, head)
    audits, e4c_rules = targets(repo, frozen)
    require(RULES == e4c_rules, "E4c weights no longer match the archive")
    rows, replays = list(baseline.values()), []
    for cid, task, config in inputs(repo, boundary, frozen, baseline):
        generator = generator_config_for(config)
        require(generator == frozen["generator"], "Generator differs from baseline")
        _cached_generation.cache_clear()
        for saved in (r for r in audits if r["cid"] == cid):
            replay = inspect(task, config, saved)
            replays.append(replay)
            print(f"{cid} audit {saved['arm']}: {replay['monitor_reason']}, blocked={replay['occluded']}", flush=True)
        for arm in (ONE, TWO):
            row = run_arm(cid, task, config, Policy(arm, generator))
            row["timing_origin"] = "E4d measured"
            rows.append(row)
            print(f"{cid} {arm}: {row['placed_items']}, {row['stop']}, P95 {row['timing']['p95_ms']}", flush=True)
    require(len({(r["cid"], r["arm"]) for r in rows}) == len(rows) == 36, "Incomplete matrix")
    require(len(replays) == 8, "Incomplete E4c audit")
    return rows, frozen, replays


def main():
    repo = Path.cwd()
    head = read_git_head(repo)
    with PoolBoundary(repo).protect() as boundary, pool1_isolation_guard() as guard:
        rows, config, replays = run_matrix(repo, head, boundary)
        require(boundary.opens == len(boundary.decoded) == len(set(boundary.decoded)) == 12
                and not boundary.blocked and not any(guard.values()), "Unexpected data access or denominator")
        audit = dict(guard)
        audit["blocked_sensitive_file"] = audit.pop("blocked_credentials")
        audit.update(pool2_raw_opens=boundary.opens, pool2_decoded_keys=boundary.decoded,
                     blocked_data_access=boundary.blocked)
        directory = Path(__file__).parent
        files = [path for stage in ("e4b", "e4c", "e4d") for path in directory.glob(f"{stage}_*.py")]
        metrics = {
            "scope": "EXPOSED_EXPLORATION", "base_git_head": head, "pool_sha256": POOL_SHA,
            "baseline_sha256": BASELINE_SHA, "e4c_archive_sha256": ARCHIVE_SHA,
            "source_sha256": {p.name: file_sha256(p) for p in files}, "config": config,
            "e4c_frozen_weights": RULES, "clearance_ranking": "lexicographic_occlusion_penalty",
            "isolation": audit, "model_api_calls": 0, "rows": rows, "e4c_replays": replays,
        }
        metrics["aggregates"], metrics["go"] = aggregate(metrics)
        report = render(metrics)
        write_json(repo / OUTPUT / "metrics.json", metrics)
        write_text(repo / OUTPUT / "summary.md", report)


if __name__ == "__main__":
    main()

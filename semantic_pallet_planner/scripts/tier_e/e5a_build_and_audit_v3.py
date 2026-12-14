"""Freeze E5a-v3 on sealed training roots and run the offline development campaign."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
import subprocess
import sys
from threading import Event
from time import monotonic

from semantic_pallet_planner.jev_select.contracts import digest
from semantic_pallet_planner.jev_select.ebank.pool_train import PoolBoundary, allocate, metadata_guard, read, require
from semantic_pallet_planner.jev_select.tier_e.datasets import file_sha256
from semantic_pallet_planner.jev_select.tier_e.guards import collect_runtime_env, pool1_isolation_guard
from semantic_pallet_planner.jev_select.tier_e.reporting import write_json, write_text

from e5a_runtime import ROOT, archived_e4e, task_inputs
from e5a_v2_evidence import verified_training
from e5a_v3_report import metrics_for, render
from e5a_v3_scale import GENERATOR, freeze_scale, snapshot_from_archive

OUT = ROOT / "EXP_TIER_E_20261214_E5A3_SCALE_MATCHING"
SCALE = OUT / "frozen_scale_receipt.json"
BASE = "94692a9f36c8f5421b1e2302b85987f41a708011"


def worker(cid, identity, scale_sha):
    from e5a_v3_eval import evaluate

    with metadata_guard() as meta:
        require(file_sha256(SCALE) == scale_sha, "Frozen scale file differs")
        scale = read(SCALE)
        _, dev = allocate(Path.cwd())
        snapshot = snapshot_from_archive()
        require(digest(snapshot) == scale["snapshot_digest"] and campaign_id(dev, scale_sha) == identity,
                "Development worker input differs")
        archive = archived_e4e()
        require(archive["frozen_config"]["generator"] == GENERATOR and not any(meta.values()),
                "Unexpected worker metadata access or generator change")
    started = monotonic()
    boundary = PoolBoundary(Path.cwd(), dev, "dev")
    with boundary.protect(), pool1_isolation_guard() as guard:
        task, config = task_inputs(Path.cwd(), dev, "dev", cid, archive["frozen_config"], boundary)
        result = evaluate(task, config, boundary.entries[cid], snapshot["cards"], archive, scale["parameters"]["gamma"])
        require(not any(guard.values()) and boundary.opens == 1 and boundary.decoded == [cid],
                f"Worker isolation accounting differs: {cid}, {guard}, {boundary.opens}")
        counts = {("blocked_sensitive_file" if k == "blocked_credentials" else k): v for k, v in guard.items()}
        path = OUT / "dev_evidence" / f"{cid}.json"
        write_json(path.with_suffix(".tmp"), {"cid": cid, "identity": identity, "result": result,
                                               "guard": counts, "scale_sha256": scale_sha,
                                               "authorized_raw_decode": [cid], "wall_seconds": monotonic() - started})
        path.with_suffix(".tmp").replace(path)
    print(f"Pool-2 {cid} complete in {monotonic() - started:.1f} s", flush=True)


def execute(dev, identity, scale_sha, jobs):
    ids = [entry["component_id"] for entry in dev["orders"]]
    commands = {cid: (sys.executable, __file__, "--worker", cid, identity, scale_sha) for cid in ids}
    failed = Event()

    def dispatch(cid):
        if failed.is_set():
            return None
        try:
            subprocess.run(commands[cid], check=True)
            row = read(OUT / "dev_evidence" / f"{cid}.json")
            require(row["cid"] == cid and row["identity"] == identity and row["scale_sha256"] == scale_sha
                    and row["authorized_raw_decode"] == [cid] and not any(row["guard"].values()),
                    "Unexpected development receipt")
            return row
        except BaseException:
            failed.set()
            raise

    with metadata_guard(commands.values()) as guard, ThreadPoolExecutor(max_workers=jobs) as executor:
        result = list(executor.map(dispatch, ids))
        require(not any(guard.values()), "Unexpected campaign coordinator access")
    require([r["cid"] for r in result] == ids, "Incomplete development campaign")
    return result


def sources():
    root = Path("semantic_pallet_planner")
    ebank = root / "src/semantic_pallet_planner/jev_select/ebank"
    scripts = root / "scripts/tier_e"
    paths = [*ebank.glob("*.py"), *scripts.glob("e5a*.py"), OUT / "exp_card.md",
             root / "tests/unit/test_e5_ebank_v2.py"]
    return {str(path): file_sha256(path) for path in sorted(paths)}


def campaign_id(dev, scale_sha):
    return digest([BASE, dev, scale_sha])


def reuse_frozen_scale(manifest, source, expected_sha):
    require(file_sha256(SCALE) == expected_sha, "Requested frozen scale SHA-256 differs")
    scale = read(SCALE)
    old_sources = scale["fit_source_digests"]
    report_files = {"e5a_build_and_audit_v3.py", "e5a_v3_report.py"}
    require(source.keys() == old_sources.keys() and
            all(old_sources[path] == sha for path, sha in source.items() if Path(path).name not in report_files),
            "Fitting or scoring sources differ from frozen receipt")
    train, _, binding = verified_training(manifest)
    snapshot = snapshot_from_archive()
    require(binding == snapshot["training_binding"] == scale["training_binding"]
            and digest(snapshot) == scale["snapshot_digest"], "Frozen source archives changed")
    return scale, train, snapshot


def main(jobs, frozen_sha=None):
    started = monotonic()
    with metadata_guard() as guard:
        manifest, dev = allocate(Path.cwd())
        manifest |= {"container": dev["container"]}
        runtime = collect_runtime_env(Path.cwd())
        require(runtime["git_head"] == BASE, "Baseline differs")
        source = sources()
        if frozen_sha is None:
            require(not SCALE.exists(), "Scale already frozen")
            scale, train, snapshot = freeze_scale(manifest, source)
            scale["frozen_at_utc"] = datetime.now(timezone.utc).isoformat()
            write_json(SCALE, scale)
        else:
            scale, train, snapshot = reuse_frozen_scale(manifest, source, frozen_sha)
        scale_sha = file_sha256(SCALE)
        (OUT / "dev_evidence").mkdir(exist_ok=True)
        require(not any((OUT / "dev_evidence").iterdir()), "Campaign output directory already contains results")
        require(not any(guard.values()), "Unexpected training archive access")
    action = "Reusing" if frozen_sha else "Fit"
    print(f"{action} frozen training scale gamma={scale['parameters']['gamma']:.12g}, SHA-256 {scale_sha}.", flush=True)
    identity = campaign_id(dev, scale_sha)
    evaluated = execute(dev, identity, scale_sha, jobs)
    with metadata_guard() as guard:
        require(source == sources() and scale_sha == file_sha256(SCALE), "Frozen campaign inputs changed")
        metrics = metrics_for(train, evaluated, snapshot, scale)
        metrics |= {"scope": "EXPOSED_EXPLORATION", "api_sends": 0, "runtime": runtime, "sources": source,
                    "allocation": manifest["allocation_proof"], "wall_seconds": monotonic() - started,
                    "snapshot_sha256": scale["snapshot_sha256"], "scale_sha256": scale_sha,
                    "campaign_identity": identity, "guard": dict(guard)}
        require(not any(guard.values()), "Unexpected reporting access")
        write_json(OUT / "metrics.json", metrics)
        write_text(OUT / "summary.md", render(metrics))
    print(f"{metrics['recommendation']} {metrics['gates']} in {metrics['wall_seconds']:.1f} s", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--jobs", type=int, default=8)
    parser.add_argument("--frozen-scale-sha")
    parser.add_argument("--worker", nargs=3)
    args = parser.parse_args()
    if args.worker:
        worker(*args.worker)
    else:
        main(args.jobs, args.frozen_scale_sha)

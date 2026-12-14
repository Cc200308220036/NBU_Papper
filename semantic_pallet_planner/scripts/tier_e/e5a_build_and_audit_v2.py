"""Offline E5a-v2. Reuse sealed training evidence and execute only Pool-2."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import subprocess
import sys
from threading import Event
from time import monotonic

from semantic_pallet_planner.jev_select.contracts import digest
from semantic_pallet_planner.jev_select.ebank.bank_v2 import build_bank
from semantic_pallet_planner.jev_select.ebank.pool_train import PoolBoundary, allocate, metadata_guard, read, require
from semantic_pallet_planner.jev_select.tier_e.datasets import file_sha256
from semantic_pallet_planner.jev_select.tier_e.guards import collect_runtime_env, pool1_isolation_guard
from semantic_pallet_planner.jev_select.tier_e.reporting import write_json, write_text

from e5a_runtime import ROOT, archived_e4e, task_inputs
from e5a_v2_evidence import verified_training
from e5a_v2_metrics import build_metrics, render

OUT = ROOT / "EXP_TIER_E_20261214_E5A2_EBANK_CALIBRATION_FIX"
BASE = "6bbd55a8aa174ab47ea54d6ed07f460a71ab5970"


def worker(cid, identity):
    with metadata_guard() as meta:
        _, dev = allocate(Path.cwd())
        archive = archived_e4e()
        snapshot = read(OUT / "ebank_v2_snapshot.json")
        require(not any(meta.values()), "Unexpected worker metadata access")
    started = monotonic()
    boundary = PoolBoundary(Path.cwd(), dev, "dev")
    from e5a_v2_eval import evaluate

    with boundary.protect(), pool1_isolation_guard() as guard:
        task, config = task_inputs(Path.cwd(), dev, "dev", cid, archive["frozen_config"], boundary)
        result = evaluate(task, config, boundary.entries[cid], snapshot["cards"], archive)
        require(not any(guard.values()) and boundary.opens == 1 and boundary.decoded == [cid],
                f"Worker isolation accounting differs: {cid}, {guard}, {boundary.opens}")
        counts = {("blocked_sensitive_file" if k == "blocked_credentials" else k): v for k, v in guard.items()}
        path = OUT / "dev_evidence" / f"{cid}.json"
        write_json(path.with_suffix(".tmp"), {"cid": cid, "identity": identity, "result": result,
                                               "guard": counts, "authorized_raw_decode": [cid],
                                               "wall_seconds": monotonic() - started})
        path.with_suffix(".tmp").replace(path)
    print(f"Pool-2 {cid} complete in {monotonic() - started:.1f} s", flush=True)


def execute(dev, identity, jobs):
    ids = [entry["component_id"] for entry in dev["orders"]]
    commands = {cid: (sys.executable, __file__, "--worker", cid, identity) for cid in ids}
    failed = Event()

    def dispatch(cid):
        if failed.is_set():
            return None
        try:
            subprocess.run(commands[cid], check=True)
            row = read(OUT / "dev_evidence" / f"{cid}.json")
            require(row["cid"] == cid and row["identity"] == identity and row["authorized_raw_decode"] == [cid]
                    and not any(row["guard"].values()), "Unexpected development receipt")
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


def main(jobs):
    started = monotonic()
    with metadata_guard() as guard:
        manifest, dev = allocate(Path.cwd())
        manifest |= {"container": dev["container"]}
        runtime = collect_runtime_env(Path.cwd())
        require(runtime["git_head"] == BASE, "Unexpected E5a-v2 baseline")
        source = sources()
        train, forks, binding = verified_training(manifest)
        snapshot = build_bank(forks, {r["component_id"] for r in manifest["orders"]})
        snapshot |= {"training_binding": binding, "exp_card_sha256": source[str(OUT / "exp_card.md")]}
        write_json(OUT / "ebank_v2_snapshot.json", snapshot)
        (OUT / "dev_evidence").mkdir(exist_ok=True)
        require(not any(guard.values()), "Unexpected archive validation access")
    print(f"Verified {binding['roots']} training roots / {binding['pairs']} pairs. Launching 12 Pool-2 orders.", flush=True)
    evaluated = execute(dev, digest([BASE, dev, source, snapshot]), jobs)
    with metadata_guard() as guard:
        require(source == sources(), "Frozen sources changed during development campaign")
        metrics = build_metrics(train, evaluated, snapshot)
        metrics |= {"scope": "EXPOSED_EXPLORATION", "api_sends": 0, "runtime": runtime, "sources": source,
                    "training_binding": binding, "allocation": manifest["allocation_proof"],
                    "snapshot_digest": digest(snapshot), "wall_seconds": monotonic() - started}
        require(not any(guard.values()), "Unexpected reporting access")
        write_json(OUT / "metrics.json", metrics)
        write_text(OUT / "summary.md", render(metrics, snapshot))
    print(f"{metrics['recommendation']} {metrics['gates']} in {metrics['wall_seconds']:.1f} s", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--jobs", type=int, default=8)
    parser.add_argument("--worker", nargs=2)
    args = parser.parse_args()
    if args.worker:
        worker(*args.worker)
    else:
        main(args.jobs)

"""Guarded CPU workers, deterministic collection and frozen E5a matrix."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import subprocess
import sys
from threading import Event
from time import monotonic

from semantic_pallet_planner.jev_select.contracts import digest
from semantic_pallet_planner.jev_select.ebank import freeze
from semantic_pallet_planner.jev_select.ebank.pool_train import allocate, metadata_guard, read, require
from semantic_pallet_planner.jev_select.tier_e.datasets import file_sha256
from semantic_pallet_planner.jev_select.tier_e.guards import collect_runtime_env
from semantic_pallet_planner.jev_select.tier_e.reporting import write_json, write_text

from e5a_mine import mine
from e5a_runtime import OUT, archived_e4e, task_inputs

WORK = OUT / "order_evidence"


def inputs():
    manifest, dev = allocate(Path.cwd())
    return manifest | {"container": dev["container"]}, dev


def worker(scope, cid, identity):
    from semantic_pallet_planner.jev_select.ebank.pool_train import PoolBoundary
    from semantic_pallet_planner.jev_select.tier_e.guards import pool1_isolation_guard

    with metadata_guard() as metadata:
        train, dev = inputs()
        archive = archived_e4e()
        require(not any(metadata.values()), "Unexpected access during metadata phase")
    manifest = train if scope == "train" else dev
    boundary = PoolBoundary(Path.cwd(), manifest, scope)
    started = monotonic()
    with boundary.protect(), pool1_isolation_guard() as guard:
        entry = boundary.entries[cid]
        task, config = task_inputs(Path.cwd(), manifest, scope, cid, archive["frozen_config"], boundary)
        if scope == "train":
            result = mine(task, config, entry, WORK / cid, identity)
        else:
            from e5a_eval import evaluate
            snapshot = read(OUT / "ebank_v2_snapshot.json")
            result = evaluate(task, config, entry, snapshot["cards"], archive)
        require(not any(guard.values()) and boundary.opens == 1 and boundary.decoded == [cid],
                f"Worker isolation accounting differs: {guard}, opens={boundary.opens}")
        counts = {("blocked_sensitive_file" if key == "blocked_credentials" else key): value
                  for key, value in guard.items()}
        write_json(WORK / f"{scope}_{cid}.json", {"identity": identity, "cid": cid, "scope": scope,
                   "result": result, "guard": counts, "authorized_raw_decode": [cid], "wall_seconds": monotonic() - started})
    print(f"{scope} {cid}: complete in {monotonic() - started:.1f}s", flush=True)


def run_scope(scope, manifest, identity, jobs):
    ids = [r["component_id"] for r in manifest["orders"]]
    commands = {cid: (sys.executable, __file__, "--worker", scope, cid, identity) for cid in ids}
    failed = Event()

    def spawn(cid):
        if failed.is_set():
            return None
        path = WORK / f"{scope}_{cid}.json"
        try:
            if path.exists():
                require(read(path)["identity"] == identity, "Saved order identity differs")
            else:
                subprocess.run(commands[cid], check=True, env=os.environ.copy())
            return read(path)
        except BaseException:
            failed.set()
            raise

    with metadata_guard(commands.values()) as guard, ThreadPoolExecutor(max_workers=jobs) as executor:
        rows = list(executor.map(spawn, ids))
        require(not any(guard.values()), "Unexpected coordinator access")
    require([r["cid"] for r in rows] == ids, "Incomplete order matrix")
    return rows


def sources():
    scripts = Path(__file__).parent
    src = Path("semantic_pallet_planner/src/semantic_pallet_planner/jev_select/ebank")
    test = Path("semantic_pallet_planner/tests/unit/test_e5_ebank_v2.py")
    paths = [*scripts.glob("e5a_*.py"), *src.glob("*.py"), test, OUT / "exp_card.md"]
    return {str(path.resolve().relative_to(Path.cwd())): file_sha256(path) for path in sorted(paths)}


def main(jobs):
    start = monotonic()
    WORK.mkdir(parents=True, exist_ok=True)
    with metadata_guard():
        train, dev = inputs()
        source = sources()
        runtime = collect_runtime_env(Path.cwd())
        require(runtime["git_head"].startswith("2354dc2a0"), "Git baseline changed")
        write_json(OUT / "pool_train_30_manifest.json", train)
    # Training identity binds the code and inputs that actually affect mining.
    training_source = {k: v for k, v in source.items() if "/ebank/" in k or
                       k.endswith(("exp_card.md", "e5a_runtime.py", "e5a_mine.py"))}
    train_id = digest([runtime["git_head"], train, training_source])
    print(f"Train 30 orders / {sum(r['items'] for r in train['orders'])} items, {jobs} workers;"
          " at most eight continuations per planned item across both baseline paths", flush=True)
    mined = run_scope("train", train, train_id, jobs)
    with metadata_guard():
        forks = [fork for order in mined for fork in order["result"]["fork_rows"]]
        snapshot = freeze(forks, {r["component_id"] for r in train["orders"]})
        snapshot |= {"train_manifest_digest": digest(train), "train_identity": train_id}
        require(source == sources(), "Experiment sources changed after training launch")
        write_json(OUT / "ebank_v2_snapshot.json", snapshot)
        source = sources()
    evaluated = run_scope("dev", dev, digest([runtime["git_head"], dev, source, snapshot]), jobs)
    with metadata_guard():
        from e5a_report import summarize, render
        metrics = summarize(mined, evaluated, snapshot)
        metrics |= {"scope": "EXPOSED_EXPLORATION", "api_sends": 0, "runtime": runtime, "sources": source,
                    "allocation": train["allocation_proof"], "train_identity": train_id,
                    "snapshot_digest": digest(snapshot), "wall_seconds": monotonic() - start}
        write_json(OUT / "metrics.json", metrics)
        write_text(OUT / "summary.md", render(metrics))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--jobs", type=int, default=6)
    parser.add_argument("--worker", nargs=3)
    args = parser.parse_args()
    if args.worker:
        worker(*args.worker)
    else:
        main(args.jobs)

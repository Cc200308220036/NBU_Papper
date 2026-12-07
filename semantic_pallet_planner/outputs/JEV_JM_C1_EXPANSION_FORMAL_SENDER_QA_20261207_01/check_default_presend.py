"""Independent default v3 presend on disposable roots. No live or physical effects."""
from contextlib import ExitStack
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from unittest.mock import patch

REPO = Path("/home/cyw/orca/workspaces/NBU_Papper/lanternfish")
SRC = REPO / "semantic_pallet_planner/src"
sys.path.insert(0, str(SRC))

from semantic_pallet_planner.jev_select import episode, execution, transport
from semantic_pallet_planner.jev_select import packaging_c1_expansion_live as live
from semantic_pallet_planner.jev_select.candidates import CandidateProvider
from semantic_pallet_planner.jev_select.contracts import JevSelectError
from semantic_pallet_planner.jev_select.dataset_j4 import offline_dataset_guard
from semantic_pallet_planner.jev_select.stability import balance_adapter, exact_adapter, monitor


def forbidden(*args, **kwargs):
    raise AssertionError("unexpected real transport, credential, order, or physical effect")


def fingerprint(root):
    return {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
            if p.is_file() else "directory" for p in root.rglob("*")}


def refused(root, expected, command):
    before = fingerprint(root)
    try:
        command()
    except JevSelectError as err:
        assert expected in err.code, err.code
    else:
        raise AssertionError(f"expected refusal: {expected}")
    assert fingerprint(root) == before, expected


def main():
    sender = SRC / "semantic_pallet_planner/jev_select/packaging_c1_expansion_live.py"
    expected_sha = "8be9c43e7194ade4d187a6ba4caa5864b021f4eb4184d655db4fbfaabd0ff524"
    assert hashlib.sha256(sender.read_bytes()).hexdigest() == expected_sha
    assert Path(sys.executable) == Path("/home/cyw/anaconda3/bin/python3")
    with ExitStack() as stack:
        folder = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="c1-v3-independent-presend-")))
        audit = stack.enter_context(offline_dataset_guard())
        for obj, name in ((episode, "run_episode"), (execution, "commit_physical"),
                          (CandidateProvider, "build"), (transport, "credential"),
                          (transport.JevTransport, "complete"), (monitor, "monitor_selected_action"),
                          (exact_adapter, "assess_candidate"), (exact_adapter, "solve_network"),
                          (balance_adapter, "assess_candidate")):
            stack.enter_context(patch.object(obj, name, forbidden))
        roots = []
        rows = []
        for state in live.prefix.STATES:
            root = folder / state
            schedule = live.prepare(root, state)
            roots.append(root)
            before = fingerprint(root)
            receipt = live.preflight(root)
            assert receipt["status"] == "UNSIGNED_PRESEND_VALIDATED"
            assert receipt["real_calls_authorized"] == receipt["permits_issued"] == 0
            assert receipt["launch_digest"] is None and receipt["proposed_max_sends"] == 52
            _, batch, saved = live.read_live(root)
            assert [r["status"] for r in batch["slots"]] == ["NOT_RUN"] * 4
            ids = set()
            for ex, persisted, binding in zip(schedule["executions"], saved, receipt["slot_bindings"], strict=True):
                cp = persisted["checkpoint"]
                event = cp["pending_event"]
                retained = ex["material"]["retained"]
                assert cp["phase"] == "SELECTED" and cp["cursor"] == 7
                assert len(ex["material"]["inherited_commits"]) == 4 and persisted["requests"] == []
                assert len(retained["bundle"]["selectable_candidates"]) == 48
                assert event["observation"] == retained["observation"]
                assert event["context"]["display_mapping"] == retained["context"]["display_mapping"]
                assert binding["first_request_id"] != event["observation"]["request_id"]
                assert binding["max_sends"] == 13 and binding["forced_sends"] == 0
                ids.add(binding["first_request_id"])
            assert len(ids) == 4 and fingerprint(root) == before
            refused(root, "authorization_required", lambda: live.run(root))
            moved = folder / (state + "-moved")
            shutil.copytree(root, moved)
            refused(moved, "schedule_root", lambda: live.preflight(moved))
            rows.append({"state": state, "slots": 4, "inherited_stable": 4, "cursor": 7,
                         "pool": 48, "permits": 0, "source_observation_preserved": True,
                         "default_unsigned_presend": "PASS", "unsigned_run_rejected": True,
                         "wrong_root_rejected": True, "file_tree_unchanged": True})
        aggregate = live.aggregate_metrics(roots)
        assert [aggregate[k] for k in ("planned_slots","planned_pairs","real_calls","real_calls_authorized")] == [8,4,0,0]
        assert [v["whole_order"]["items"] for v in aggregate["states"]] == [18,18]
        lock_root = roots[0]
        lock = lock_root / ".writer.lock"
        operations = [lambda: live.run(lock_root), lambda: live.preflight(lock_root), lambda: live.cancel(lock_root, "QA_FIXTURE")]
        lock_program = ("import fcntl,sys; lock=open(sys.argv[1],'rb'); fcntl.flock(lock,fcntl.LOCK_EX); "
                        "print('LOCKED',flush=True); sys.stdin.read(1)")
        with subprocess.Popen([sys.executable, "-B", "-c", lock_program, str(lock)],
                              env={"PATH":"/usr/bin:/bin","LC_ALL":"C.UTF-8"},
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as process:
            try:
                assert process.stdout.readline().strip() == "LOCKED"
                for op in operations:
                    refused(lock_root, "batch_locked", op)
            finally:
                _, error = process.communicate("x", timeout=10)
                assert process.returncode == 0 and not error
        lock_bytes = lock.read_bytes()
        lock.unlink()
        for op in operations:
            refused(lock_root, "missing_batch_lock", op)
        lock.write_bytes(lock_bytes)
        cancelled = live.cancel(lock_root, "QA_FIXTURE")
        assert [r["status"] for r in cancelled["slots"]] == ["CANCELLED","NOT_RUN","NOT_RUN","NOT_RUN"]
        post_cancel = live.aggregate_metrics(roots)
        assert post_cancel["planned_slots"] == 8 and post_cancel["planned_pairs"] == 4
        assert audit == {"credential_reads":0,"network_attempts":0}
    assert hashlib.sha256(sender.read_bytes()).hexdigest() == expected_sha
    print("C1_FORMAL_QA_DEFAULT", json.dumps({"source_sha256":expected_sha,"states":rows,
          "planned_slots":8,"planned_pairs":4,"whole_order_items":[18,18],
          "exclusive_busy_refusals":3,"missing_lock_refusals":3,"cancelled_slots":4,
          "actual_real_calls":0,"formal_permits_issued":0,**audit},separators=(",",":")))


if __name__ == "__main__":
    main()

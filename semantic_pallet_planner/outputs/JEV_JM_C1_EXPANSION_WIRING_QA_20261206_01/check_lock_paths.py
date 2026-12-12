"""Independent v2 lock checks. Prepare and cancel only isolated test-double roots."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

REPO = Path("/home/cyw/orca/workspaces/NBU_Papper/lanternfish")
sys.path.insert(0, str(REPO / "semantic_pallet_planner/src"))
from semantic_pallet_planner.jev_select import packaging_c1_expansion as c
from semantic_pallet_planner.jev_select.contracts import JevSelectError
from semantic_pallet_planner.jev_select.packaging_c1_expansion_prefix import STATES

SPEC = {"scope": "TEST_DOUBLE_ONLY", "mode": "EMPTY", "monitor_status": "STABLE"}
MODULE = REPO / "semantic_pallet_planner/src/semantic_pallet_planner/jev_select/packaging_c1_expansion.py"
NO_SECRETS_ENV = {"PATH": "/usr/bin:/bin", "LC_ALL": "C.UTF-8", "PYTHONDONTWRITEBYTECODE": "1"}


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def fingerprint(root):
    status = {}
    for path in sorted(root.rglob("*")):
        if path.is_file() and not path.is_symlink():
            status[path.relative_to(root).as_posix()] = sha(path)
        elif path.is_dir() and not path.is_symlink():
            status[path.relative_to(root).as_posix()] = "directory"
        elif path.is_symlink():
            status[path.relative_to(root).as_posix()] = "symlink to " + os.readlink(path)
    return status


def invoke(name, root):
    if name == "cancel":
        return c.cancel(root, "QA_CONSTRUCTED_LOCK")
    return c.run_verification(root, runtime=None)


def refused(name, root):
    before = fingerprint(root)
    try:
        invoke(name, root)
    except (JevSelectError, OSError) as error:
        code = getattr(error, "code", type(error).__name__)
    else:
        raise AssertionError(f"unexpected acceptance at {name}")
    after = fingerprint(root)
    assert before == after, (name, code, sorted(after.keys() - before.keys()))
    assert "lock" in code or code in ("FileNotFoundError", "IsADirectoryError", "OSError"), (name, code)
    return {"code": code, "tree_unchanged": True}


def main():
    evidence = {}
    start_source = sha(MODULE)
    with tempfile.TemporaryDirectory(prefix="nbu-c1-v2-lock-qa-") as tmp:
        p = Path(tmp)
        for name in ("run_verification", "cancel"):
            root = p / name
            c.prepare(root, STATES[0], test_double_spec=SPEC)
            (root / ".writer.lock").unlink()
            evidence["missing_" + name] = refused(name, root)
            assert not (root / ".writer.lock").exists()

        root = p / "busy"
        c.prepare(root, STATES[1], test_double_spec=SPEC)
        hold = ("import fcntl,sys;m=open(sys.argv[1],'rb');fcntl.flock(m,fcntl.LOCK_EX);"
                "print('LOCKED',flush=True);sys.stdin.read(1)")
        child = subprocess.Popen([sys.executable,"-B","-c",hold,str(root/".writer.lock")],
                                 stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,
                                 text=True,env=NO_SECRETS_ENV)
        try:
            assert child.stdout.readline().strip() == "LOCKED"
            for name in ("run_verification", "cancel"):
                evidence["busy_" + name] = refused(name, root)
        finally:
            _, err = child.communicate("x", timeout=10)
            assert child.returncode == 0 and err == ""

        cancelled = c.cancel(root, "QA_CONSTRUCTED_AVAILABLE_LOCK")
        assert cancelled["status"] == "CANCELLED"
        assert [row["status"] for row in cancelled["slots"]] == ["CANCELLED","NOT_RUN","NOT_RUN","NOT_RUN"]
        assert cancelled["real_calls"] == 0
        evidence["valid_after_release"] = {"batch":cancelled["status"],"slots":[r["status"] for r in cancelled["slots"]]}
    assert sha(MODULE) == start_source
    evidence["source_sha256"] = start_source
    evidence["qa_live_calls"] = 0
    print("NBU_C1_WIRING_FIXED_PROBE",json.dumps(evidence,separators=(",",":")))


if __name__ == "__main__":
    main()

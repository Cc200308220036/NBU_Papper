"""Read-only on-host check of the exact unlaunched C1 batch and user approval."""
from base64 import b64encode
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import zlib

HOST = "cyw-R7000P"
REPO = Path("/home/cyw/NBU_Papper")
ROOT = Path("semantic_pallet_planner/outputs/JEV_JM_C1_FIRST_PAIR_FORMAL_RUN")
AUTH = Path("/home/cyw/.local/state/nbu-papper/JEV_JM_C1_FIRST_PAIR_FORMAL_RUN/authorization-4cabe7ab.json")
AUTH_SHA = "68d902768f8cfbe3a0381b9dae077218919bb20cdede036f93b52ac2cc2b2be7"
SCHEDULE_SHA = "f1ea746a9d05235c4e805f97645162b1976dd4d83ff12eade1dee3553faaf44d"
MODULE = ("/home/cyw/anaconda3/bin/python3", "-m", "semantic_pallet_planner.jev_select.packaging_c1_live")
ENV = {"PATH": "/usr/bin:/bin", "LC_ALL": "C.UTF-8", "PYTHONDONTWRITEBYTECODE": "1",
       "PYTHONPATH": "semantic_pallet_planner/src"}
STOP_FILES = ("launch.json", "stop.json", "stop_digest.json", "cancellation.json", "technical_stop.json")


def hash_file(path):
    return sha256(path.read_bytes()).hexdigest()


def inventory():
    files = {}
    for path in sorted(ROOT.rglob("*")):
        assert not path.is_symlink(), path
        if path.is_dir():
            continue
        assert path.is_file(), path
        assert re.fullmatch(r"schedule\.json|\.writer\.lock|binding\.json|head\.json|[0-9]{6}\.json", path.name), path
        files[path.relative_to(ROOT).as_posix()] = hash_file(path)
    assert files["schedule.json"] == SCHEDULE_SHA
    return files


def cli(*args):
    result = subprocess.run(MODULE + args, cwd=REPO, env=ENV, capture_output=True, check=True, timeout=90)
    assert result.stderr == b"", result.stderr
    return result.stdout.decode("utf-8")


def snapshot():
    flags = {name: os.path.lexists(ROOT / name) for name in STOP_FILES}
    assert not any(flags.values()), flags
    assert not AUTH.is_symlink() and AUTH.is_file() and AUTH.stat().st_mode & 0o777 == 0o600
    assert hash_file(AUTH) == AUTH_SHA
    return {"absent_launch_and_stop": flags, "files_sha256": inventory(), "authorization_sha256": AUTH_SHA}


def main():
    assert socket.gethostname() == HOST and Path.cwd() == REPO, (socket.gethostname(), Path.cwd())
    git = ("git", "-C", str(REPO))
    branch = subprocess.check_output(git + ("branch", "--show-current"), text=True).strip()
    head = subprocess.check_output(git + ("rev-parse", "HEAD"), text=True).strip()
    upstream = subprocess.check_output(git + ("rev-parse", "--abbrev-ref", "@{upstream}"), text=True).strip()
    assert branch == "dev/jev-select" and upstream == "origin/dev/jev-select", (branch, upstream)
    before = snapshot()
    readback = {
        "preflight.stdout.json": cli("preflight", str(ROOT), "--authorization", str(AUTH),
                                     "--authorization-sha256", AUTH_SHA),
        "metrics.stdout.json": cli("metrics", str(ROOT)),
    }
    after = snapshot()
    assert before == after
    readback["operator_readback.json"] = {
        "version": "jm_c1_operator_same_root_qa_readback_v1",
        "operator_host": HOST, "repo": str(REPO), "root": str(REPO / ROOT),
        "interpreter": MODULE[0], "branch": branch, "upstream": upstream, "head": head,
        "preflight_exit": 0, "metrics_exit": 0, "run_executed": False, "resume_executed": False,
        "root_before": before, "root_after": after,
    }
    frame = json.dumps(readback, sort_keys=True).encode("utf-8")
    payload = b64encode(zlib.compress(frame, 9)).decode("ascii")
    print(f"NBU_C1_READBACK_SHA256:{sha256(frame).hexdigest()}")
    for index, offset in enumerate(range(0, len(payload), 60)):
        print(f"NBU_C1_READBACK_PART:{index:03d}:{payload[offset:offset + 60]}")
    print(f"NBU_C1_READBACK_END:{len(payload)}")


if __name__ == "__main__":
    main()

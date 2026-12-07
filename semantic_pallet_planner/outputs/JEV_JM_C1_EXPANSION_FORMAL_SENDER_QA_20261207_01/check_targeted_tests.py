"""Re-run selected formal v3 fixture tests on the verified operator worktree."""
import hashlib
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

base = Path("/home/cyw/orca/workspaces/NBU_Papper/lanternfish")
src = Path("semantic_pallet_planner/src")
module = src / "semantic_pallet_planner/jev_select/packaging_c1_expansion_live.py"
test = src / "semantic_pallet_planner/jev_select/tests/test_c1_expansion_live.py"
expected = {
    module: "8be9c43e7194ade4d187a6ba4caa5864b021f4eb4184d655db4fbfaabd0ff524",
    test: "94f47ae8354321ad11af797434e579360d93433bdaf88257f5b68365adc61df9",
}
def identity():
    return {path: hashlib.sha256((base / path).read_bytes()).hexdigest() for path in expected}

assert identity() == expected
with TemporaryDirectory(prefix="nbu-c1-formal-v3-qa-pytest-") as scratch:
    env = {"PATH":"/home/cyw/anaconda3/bin:/usr/bin:/bin", "LC_ALL":"C.UTF-8",
           "PYTHONDONTWRITEBYTECODE":"1", "PYTEST_DISABLE_PLUGIN_AUTOLOAD":"1", "PYTHONPATH":str(src)}
    selection = ("missing_wrong_approval or initial_binding_tamper or public_route or thirteen_registered "
                 "or two_state_recovery or (recovery_stages_no_repeated_effects and (MONITORED or COMMITTED))")
    args = [sys.executable,"-B","-m","pytest","-q","-s","-x","-p","no:cacheprovider",
            "--basetemp",str(Path(scratch)/"pytest"),str(test),"-k",selection]
    result = subprocess.run(args, cwd=base, env=env, capture_output=True, text=True, timeout=470)
assert identity() == expected
print("C1_FORMAL_QA_PYTEST", json.dumps({"argv":args,"exit_code":result.returncode,"stdout":result.stdout,
      "stderr":result.stderr,"source_sha256":expected[module],"fixture_sha256":expected[test],
      "source_unchanged":True},separators=(",",":")))

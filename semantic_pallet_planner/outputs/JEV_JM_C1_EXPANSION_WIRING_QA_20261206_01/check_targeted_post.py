from hashlib import sha256
import json,subprocess,tempfile
from pathlib import Path
repo=Path("/home/cyw/orca/workspaces/NBU_Papper/lanternfish")
module=repo/"semantic_pallet_planner/src/semantic_pallet_planner/jev_select/packaging_c1_expansion.py"
raw=module.read_bytes()
expected="74d232071abb8c1520f398efae7c7d5973043b5d9d66168c7ba05aa7ce75c84d"
assert sha256(raw).hexdigest()==expected
env={"PATH":"/usr/bin:/bin","LC_ALL":"C.UTF-8","PYTHONPATH":"semantic_pallet_planner/src",
     "PYTHONDONTWRITEBYTECODE":"1","PYTEST_DISABLE_PLUGIN_AUTOLOAD":"1"}
source="semantic_pallet_planner/src/semantic_pallet_planner/jev_select/tests/test_c1_expansion.py"
with tempfile.TemporaryDirectory(prefix="nbu-c1-v2-post-fix-qa-") as tmp:
    argv=["/home/cyw/anaconda3/bin/python3","-m","pytest","-q","-p","no:cacheprovider","--basetemp",str(Path(tmp)/"pytest"),
          source,"-k","singleton_zero_sends_and_cancel or SENDING"]
    p=subprocess.run(argv,cwd=repo,env=env,capture_output=True,text=True,timeout=150)
    assert module.read_bytes()==raw
    print("NBU_C1_WIRING_QA_POST",json.dumps({"exit":p.returncode,"argv":argv,"stdout":p.stdout,"stderr":p.stderr,
            "source_sha256":expected,"same_source_after":True},ensure_ascii=False,separators=(",",":")))

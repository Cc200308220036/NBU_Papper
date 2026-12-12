import hashlib,json,subprocess
from pathlib import Path
repo=Path("/home/cyw/NBU_Papper")
root=repo/"semantic_pallet_planner/outputs/JEV_JM_C1_FIRST_PAIR_FORMAL_RUN"
base="7fcb9000dabf7ffcf8997ce7317589ec6863b1b2"
git=["git","-C",str(repo)]
head=subprocess.check_output(git+["rev-parse","HEAD"],text=True).strip()
subprocess.run(git+["diff","--exit-code",base,"--","semantic_pallet_planner/src"],check=True,capture_output=True)
env={"PATH":"/usr/bin:/bin","LC_ALL":"C.UTF-8","PYTHONDONTWRITEBYTECODE":"1","PYTHONPATH":"semantic_pallet_planner/src"}
read=subprocess.run(["/home/cyw/anaconda3/bin/python3","-m","semantic_pallet_planner.jev_select.packaging_c1_live",
                     "metrics",str(root)],cwd=repo,env=env,capture_output=True,check=True,timeout=120)
m=json.loads(read.stdout)
assert m["real_calls"]==12 and m["valid_pairs"]==2 and m["planned_slots"]==4 and not read.stderr
s=hashlib.sha256(read.stdout).hexdigest()
assert s=="5ddcafbf2d647a35e6810d5c5f7ee6576c1a019153e3b6b5e537282af372caeb"
print("NBU_C1_OLD_ROOT_READBACK",json.dumps({"head":head,"frozen_source_diff_empty":True,"exit":read.returncode,"sha256":s,
    "calls":m["real_calls"],"pairs":m["valid_pairs"],"slots":m["planned_slots"],"schedule":m["schedule_digest"],"launch":m["launch_digest"]},separators=(",",":")))

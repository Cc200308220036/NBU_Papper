"""Read the two archived controlled v3 recovery fixtures without extracting files."""
import hashlib
import json
from pathlib import Path
import zipfile

path = Path("/home/cyw/orca/workspaces/NBU_Papper/lanternfish/semantic_pallet_planner/outputs"
            "/JEV_JM_C1_EXPANSION_FORMAL_SENDER_20261207_01/controlled_fixture_evidence.zip")

def read(zipped, name):
    return json.loads(zipped.read(name))

def last(zipped, directory):
    head = read(zipped, directory + "/head.json")
    payload = read(zipped, f"{directory}/{head['sequence']:06}.json")
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",",":"), allow_nan=False).encode()
    assert hashlib.sha256(encoded).hexdigest() == head["digest"]
    return payload["payload"]

rows = []
with zipfile.ZipFile(path) as zipped:
    for path_name in sorted(n for n in zipped.namelist() if n.endswith("/batch/launch.json")):
        root = path_name.rsplit("/",1)[0]
        launch = read(zipped, path_name)
        assert launch["authorization"]["user_authorization_ref"] == "TEST_ONLY_NOT_USER_AUTHORIZATION"
        assert launch["authorization"]["independent_qa_ref"] == "TEST_ONLY_NOT_QA_APPROVAL"
        schedule = read(zipped, root+"/schedule.json")
        sequence = schedule["sequence"]
        first = root+"/slots/"+sequence[0]
        request = last(zipped,first+"/ledger/requests")["requests"]
        pending_states = [last(zipped,root+"/slots/"+slot+"/checkpoints")["phase"] for slot in sequence]
        other_root = root.removesuffix("/batch")+"/other"
        other = read(zipped, other_root+"/schedule.json")
        assert other_root+"/launch.json" not in zipped.namelist()
        other_requests = sum(len(last(zipped,other_root+"/slots/"+slot+"/ledger/requests")["requests"])
                             for slot in other["sequence"])
        assert other_requests==0
        rows.append({"archive_root":root,"state":schedule["state_id"],"fixture_authorization_only":True,
                     "first_slot_rows":[{"state":r["state"],"send_started":r["send_started"],
                                        "network_attempted":(r["transport"] or {}).get("network_attempted")} for r in request],
                     "checkpoint_phases":pending_states, "other_state":other["state_id"],"other_requests":other_requests,
                     "other_launch_present":False})
assert len(rows)==2
assert sorted(r["first_slot_rows"][0]["state"] for r in rows)==["SELECTION_SAVED","UNKNOWN_SEND"]
print("C1_FORMAL_QA_FIXTURE_SAMPLE",json.dumps(rows,ensure_ascii=False,separators=(",",":")))

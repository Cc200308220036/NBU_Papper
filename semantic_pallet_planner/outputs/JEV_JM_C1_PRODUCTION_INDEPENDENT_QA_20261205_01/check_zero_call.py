"""Exercise C1 filesystem and request-state guards without executing an episode."""
from contextlib import ExitStack
from copy import deepcopy
import json
from pathlib import Path
import socket
import subprocess
import sys
import time
from tempfile import TemporaryDirectory
from unittest.mock import patch

from jev_d1_metrics import _pair, read_c1_verification_metrics_v1
from semantic_pallet_planner.jev_select import candidates, episode, execution
from semantic_pallet_planner.jev_select import packaging_c1_production as c1
from semantic_pallet_planner.jev_select import packaging_d1_production as durable
from semantic_pallet_planner.jev_select import transport
from semantic_pallet_planner.jev_select.contracts import DecisionContext, JevSelectError, canonical, digest
from semantic_pallet_planner.jev_select.ledger import write
from semantic_pallet_planner.jev_select.selector import bind_decision
from semantic_pallet_planner.jev_select.stability import exact_adapter, monitor

def forbidden(*args, **kwargs):
    raise AssertionError("Dispatch, credential, network, solve, and physical commit are prohibited")

def rejects(action, expected):
    try:
        action()
    except (JevSelectError, ValueError) as exc:
        assert expected in str(exc), str(exc)
    else:
        raise AssertionError(f"expected {expected}")

def cli(cmd, root, exe=sys.executable):
    return subprocess.run([exe, "-m", c1.__name__, cmd, str(root)], capture_output=True, text=True, timeout=60)

def tree(root):
    return {str(p.relative_to(root)):p.read_bytes() for p in root.rglob("*.json")}

with TemporaryDirectory() as temp, ExitStack() as guards:
    root = Path(temp)/"verification"
    for module, name in ((episode,"run_episode"),(execution,"commit_physical"),(monitor,"monitor_selected_action"),
                         (exact_adapter,"solve_network"),(transport,"credential"),
                         (candidates.CandidateProvider,"build"),(socket.socket,"connect"),(socket.socket,"connect_ex"),
                         (durable,"_run_slot"),(c1.VerificationTransport,"complete")):
        guards.enter_context(patch.object(module,name,forbidden))
    a,b = cli("prepare",root),cli("validate",root)
    assert a.returncode == b.returncode == 0, a.stderr+b.stderr
    a,b = json.loads(a.stdout),json.loads(b.stdout)
    assert a.pop("status") == "PREPARED" and b.pop("status") == "VALIDATED" and a == b
    schedule,batch,saved = c1.read_verification(root)
    assert schedule["global_max_sends"] == 56
    assert schedule["real_calls_authorized"] == schedule["permits_issued"] == 0
    assert a["identity"]["service"]["live_identity"] == "UNKNOWN"
    ids = ["A_R1","B_R1","B_R2","A_R2"]
    assert schedule["sequence"] == ids and [s["status"] for s in batch["slots"]] == ["NOT_RUN"]*4
    states, pools, maps = set(),set(),set()
    for e,s,label in zip(schedule["executions"],saved,["C11","C25","C25","C11"],strict=True):
        cp = s["checkpoint"]
        event = cp["pending_event"]
        assert cp["phase"] == "SELECTED" and cp["cursor"] == 6 and cp["events"] == []
        assert cp["state"]["placed_count"] == 3 and len(s["requests"]) == 0
        assert event["selection"]["selected_display_id"] == label and event["selection"]["model_call_count"] == 0
        assert event["decision_id"] == e["first_decision_id"] and event["monitor"] is None and event["action"] is None
        states.add(digest(cp["state"]))
        pools.add(digest(event["bundle"]))
        maps.add(digest(event["context"]["display_mapping"]))
    assert len(states) == len(pools) == len(maps) == 1
    for k in ("job_id","ledger_id","first_decision_id","first_request_id","storage_root"):
        assert len({e[k] for e in schedule["executions"]}) == 4
    assert not list(root.rglob("permit.json"))
    metrics = read_c1_verification_metrics_v1(root)
    assert metrics["whole_order"] == {"items":18,"volume_mm3":849505750,"mass_kg":106.187}
    assert metrics["superset_role"] == "B" and metrics["valid_pairs"] == 0
    assert [p["verification_outcome"] for p in metrics["pairs"]] == ["NOT_RUN"]*2
    print("CLI cross-process readback; four SELECTED, same original pool, zero requests and permits, actual metrics keep NOT_RUN")

    exe = Path(temp)/"alternate-python"
    exe.symlink_to(sys.executable)
    drift = cli("validate",root,exe)
    assert drift.returncode == 1 and drift.stderr.strip() == "c1_production_operator_identity_changed",drift.stderr
    binding = root/"slots/B_R1/ledger/binding.json"
    original = binding.read_bytes()
    binding.write_bytes((root/"slots/A_R1/ledger/binding.json").read_bytes())
    rejects(lambda: c1.read_verification(root),"d1_permit_slot")
    binding.write_bytes(original)
    ex,snapshot = schedule["executions"][0],saved[0]
    ledger = snapshot["ledger"]
    rejects(lambda: ledger.bind_transport(ex,transport.JevTransport.__new__(transport.JevTransport)), "zero_call_transport_required")
    rejects(lambda: ledger._decision(ex["job_id"],ex["first_decision_id"]), "suffix_request_only")
    assert c1.read_verification(root)[1] == batch
    print("different interpreter path, cross-slot binding, native remote transport and first-decision request all rejected")

    # Inject a checksummed interruption state into an isolated request journal.
    # This checks the real ledger recovery branch in isolation, not an episode.
    old = snapshot["checkpoint"]["pending_event"]["context"]
    did = ex["job_id"]+"_D0004"
    context = bind_decision(DecisionContext.from_dict(old),ex["job_id"],did,config=ex["config"])
    write(ledger.root/"contexts"/f"{did}.json",context.data)
    row = {"attempt_id":"A000001","job_id":ex["job_id"],"decision_id":did,**ledger.identity(context,ex["job_id"],did),
           "origin":"test_double","model":ex["config"]["model"],"send_started":False,"state":"INTENT",
           "history":[],"transport":None,"transport_digest":None,"selection":None,"selection_digest":None}
    ledger.data["requests"].append(row)
    ledger._transition(row,"INTENT")
    row["send_started"] = True
    ledger._transition(row,"SENDING")
    durable._recover_sending(ex,{"ledger":ledger,"requests":[deepcopy(row)]})
    recorded = ledger._load()["requests"][0]
    assert recorded["state"] == "UNKNOWN_SEND" and recorded["transport"]["network_attempted"] is None
    original_head = ledger.head.copy()
    durable._recover_sending(ex,{"ledger":ledger,"requests":[deepcopy(recorded)]})
    assert ledger._load()["requests"][0] == recorded and ledger.head == original_head
    print("isolated SENDING journal recovery produced durable UNKNOWN_SEND without a transport or retry")

    # Start a fresh zero-work batch and verify both sides of the stop witness.
    cancelled_root = Path(temp)/"cancel"
    c1.prepare(cancelled_root)
    cancelled = c1.cancel(cancelled_root,"QA pre-start cancellation")
    assert [s["status"] for s in cancelled["slots"]] == ["CANCELLED","NOT_RUN","NOT_RUN","NOT_RUN"]
    original_tree = tree(cancelled_root)
    assert c1.run_verification(cancelled_root) == cancelled and tree(cancelled_root) == original_tree
    stop = cancelled_root/"stop.json"
    oldstop = stop.read_bytes()
    stop.unlink()
    interrupted_tree = tree(cancelled_root)
    rejects(lambda:c1.run_verification(cancelled_root),"stop_witness_conflict")
    assert tree(cancelled_root) == interrupted_tree
    stop.write_bytes(oldstop)
    witness = cancelled_root/"stop_digest.json"
    witness.unlink()
    assert c1.run_verification(cancelled_root) == cancelled and tree(cancelled_root) == original_tree
    print("pre-start cancellation durable; missing fact rejected, missing witness repaired; no dispatch")

    def slot(role,tier,vol):
        return {"slot":role,"category":"COMPLETE" if tier else "EMPTY_POOL",
                "stable_complete":tier,"valid_strategy_result":True,
                "diagnostics":{"loading":{"placed_volume_ratio":vol,"placed_item_ratio":vol,"placed_mass_ratio":vol},
                               "actual_height_mm":0,"envelope_utilization":0,"fixed_container_utilization":0}}
    a,b = slot("A_R1",False,0),slot("B_R1",False,1e-9)
    assert _pair("R1",a,b,superset="B")["primary_outcome"] == "EQUIVALENT"
    b["diagnostics"]["loading"]["placed_volume_ratio"] = 1.0001e-9
    out = _pair("R1",a,b,superset="B")
    assert out["primary_outcome"] == "B" and out["delta_superset_b_minus_a"] == out["delta_b_minus_a"]
    assert _pair("R1",slot("A_R1",True,0),b,superset="B")["primary_outcome"] == "A"
    b["valid_strategy_result"] = False
    assert _pair("R1",a,b,superset="B")["delta_b_minus_a"] == "UNKNOWN"
    print("metric threshold 1e-9, B-minus-A direction, tier priority and invalid-pair UNKNOWN verified")

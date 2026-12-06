"""Exercise pre-dispatch and isolated durable ledger guards with no episode/network."""
from contextlib import ExitStack
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

from jev_d1_metrics import _live_list_price, read_c1_live_metrics_v1
from semantic_pallet_planner.jev_select import candidates, episode, execution
from semantic_pallet_planner.jev_select import packaging_c1_live as live
from semantic_pallet_planner.jev_select import packaging_c1_production as verify
from semantic_pallet_planner.jev_select import packaging_d1_production as durable
from semantic_pallet_planner.jev_select import packaging_pair_driver as pair
from semantic_pallet_planner.jev_select import transport
from semantic_pallet_planner.jev_select.contracts import DecisionContext, JevSelectError, canonical, digest
from semantic_pallet_planner.jev_select.ledger import write
from semantic_pallet_planner.jev_select.selector import bind_decision
from semantic_pallet_planner.jev_select.stability import exact_adapter, monitor

def blocked(*args, **kwargs):
    raise AssertionError("unexpected episode, solve, candidate rebuild, credential or network access")

def check_error(fn, text):
    try:
        fn()
    except (JevSelectError,ValueError) as exc:
        assert text in str(exc),str(exc)
    else:
        raise AssertionError(f"missing expected rejection {text}")

def cli(command,root,exe=sys.executable):
    return subprocess.run([exe,"-m",live.__name__,command,str(root)],capture_output=True,text=True,timeout=60)

def contents(root):
    return {p.relative_to(root):p.read_bytes() for p in root.rglob("*") if p.is_file()}

with TemporaryDirectory() as temp, ExitStack() as guards:
    path = Path(temp)
    root = path/"readback"
    for obj,name in ((episode,"run_episode"),(execution,"commit_physical"),(monitor,"monitor_selected_action"),
                     (exact_adapter,"solve_network"),(candidates.CandidateProvider,"build"),(durable,"_run_slot"),
                     (verify,"_dispatch"),(transport,"credential"),(transport.JevTransport,"complete"),
                     (socket.socket,"connect"),(socket.socket,"connect_ex")):
        guards.enter_context(patch.object(obj,name,blocked))
    prepared = cli("prepare",root)
    checked = cli("validate",root)
    assert prepared.returncode == checked.returncode == 0, prepared.stderr+checked.stderr
    assert json.loads(prepared.stdout) == json.loads(checked.stdout)
    schedule,batch,snapshots = live.read_live(root)
    assert [s["status"] for s in batch["slots"]] == ["NOT_RUN"]*4
    assert [s["slot"] for s in batch["slots"]] == ["A_R1","B_R1","B_R2","A_R2"]
    for cp, label in zip(snapshots,["C11","C25","C25","C11"],strict=True):
        start = cp["checkpoint"]
        assert start["phase"] == "SELECTED" and start["cursor"] == 6 and start["state"]["placed_count"] == 3
        assert start["events"] == cp["requests"] == []
        assert len(start["pending_event"]["bundle"]["selectable_candidates"]) == 48
        assert start["pending_event"]["selection"]["selected_display_id"] == label
        assert start["pending_event"]["selection"]["model_call_count"] == 0
    metrics = read_c1_live_metrics_v1(root)
    assert metrics["whole_order"] == {"items":18,"volume_mm3":849505750,"mass_kg":106.187}
    assert metrics["superset_role"] == "B" and metrics["formal_metrics"] == metrics["actual_cost_usd"] == "NOT_RUN"
    assert metrics["real_calls"] == metrics["real_calls_authorized"] == 0
    alt = path/"alternate-python"; alt.symlink_to(sys.executable)
    drift = cli("validate",root,str(alt))
    assert drift.returncode == 1 and drift.stderr.strip() == "c1_live_operator_identity_changed"
    print("same-env CLI readback, four empty live ledgers and 18-item B-minus-A metrics; environment drift refused")

    # Disposable test object only; never exported, and impossible to dispatch under the guards.
    auth = live.record("authorization",decision="READY",pair_id=schedule["pair_id"],
        schedule_digest=digest(schedule),identity_digest=digest(schedule["identity"]),
        service_protocol_sha256=schedule["identity"]["service_protocol_sha256"],
        user_authorization_ref="QA_SYNTHETIC_FIXTURE_ONLY",independent_qa_ref="QA_SYNTHETIC_FIXTURE_ONLY",
        max_sends=56,permits=[live.record("permit",**live._slot_binding(e)) for e in schedule["executions"]])
    fixture = path/"synthetic.json"
    def put(value):
        fixture.write_text(canonical(value)+"\n")
        return sha256(fixture.read_bytes()).hexdigest()
    fixture_sha = put(auth)
    def args(arg=fixture_sha):
        return dict(authorization_path=fixture,authorization_sha256=arg)
    baseline = contents(root)
    assert live.preflight(root,**args())["batch_status"] == "IN_PROGRESS"
    check_error(lambda:live.run(root),"c1_live_authorization_required")
    check_error(lambda:live.run(root,authorization_path=path/"absent",authorization_sha256=fixture_sha),
                "c1_live_authorization_missing")
    check_error(lambda:live.run(root,**args("0"*64)),"c1_live_authorization_bytes_changed")
    for change,error in (
        (dict(permits=auth["permits"][:3]),"invalid_jm_c1_live_authorization_v1"),
        (dict(permits=list(reversed(auth["permits"]))),"c1_live_permit_slot"),
        (dict(schedule_digest="1"*64),"c1_live_authorization_batch"),
        (dict(max_sends=57),"invalid_jm_c1_live_authorization_v1"),
        (dict(permits=[pair.seal(dict(auth["permits"][0],max_sends=15)),*auth["permits"][1:]]),
         "invalid_jm_c1_live_permit_v1"),
    ):
        check_error(lambda:live.run(root,**args(put(pair.seal(dict(auth,**change))))),error)
    assert contents(root) == baseline and not (root/"launch.json").exists()
    assert put(auth) == fixture_sha
    print("preflight matches fixture bindings; absent, malformed, wrong-batch, cross-slot or over-limit authorization cannot dispatch")

    live.cancel(root,"QA_PRESTART_STOP")
    receipt = live.preflight(root,**args())
    assert (receipt["status"],receipt["batch_status"]) == ("PREFLIGHT_VALIDATED","CANCELLED")
    before = contents(root)
    check_error(lambda:live.run(root,**args()),"c1_live_initial_launch_state")
    assert contents(root) == before and not (root/"launch.json").exists()
    print("cancelled root: PREFLIGHT_VALIDATED + CANCELLED; start correctly rejects and writes nothing")

    # Test the send gate and SENDING recovery in a separate synthetic lab ledger.
    ledger_root = path/"ledger-lab"
    second = live.prepare(ledger_root)
    ex = second["executions"][0]
    lab_auth = live.record("authorization",decision="READY",pair_id=second["pair_id"],schedule_digest=digest(second),
        identity_digest=digest(second["identity"]),service_protocol_sha256=second["identity"]["service_protocol_sha256"],
        user_authorization_ref="QA_SYNTHETIC_FIXTURE_ONLY",independent_qa_ref="QA_SYNTHETIC_FIXTURE_ONLY",
        max_sends=56,permits=[live.record("permit",**live._slot_binding(e)) for e in second["executions"]])
    launch = live._authorize(fixture,put(lab_auth),second)
    write(ledger_root/"launch.json",launch)
    ledger = live.LiveLedger(ex)
    jid = ex["job_id"]
    check_error(lambda:ledger.admit_request(jid,jid+"_D0004"),"c1_live_dispatch_authorization_required")
    slot_token = live._ACTIVE.set(digest(ex))
    launch_token = live._LAUNCH.set(launch)
    try:
        row = dict(job_id=jid,decision_id=jid+"_D0017",state="INTENT",send_started=False)
        original = ledger.data["requests"]
        ledger.data["requests"] = [dict(state="SELECTION_SAVED",send_started=True,selection={"status":"selected"})]*13
        ledger.admit_send(row)
        ledger.data["requests"].append(deepcopy(ledger.data["requests"][0]))
        check_error(lambda:ledger.admit_send(row),"c1_live_permit_budget")
        ledger.data["requests"] = original
        check_error(lambda:ledger._decision(jid,ex["first_decision_id"]),"c1_production_suffix_request_only")
        good = transport.JevTransport(ex["config"],redact_response_credentials=True)
        ledger.bind_transport(ex,good)
        check_error(lambda:ledger.bind_transport(ex,verify.VerificationTransport()),"d1_real_transport_required")
        check_error(lambda:ledger.bind_transport(ex,transport.JevTransport(ex["config"])),"d1_real_transport_required")
    finally:
        live._LAUNCH.reset(launch_token)
        live._ACTIVE.reset(slot_token)
    did=jid+"_D0004"
    initial=live._checkpoints(ex).read()[0]
    context=bind_decision(DecisionContext.from_dict(initial["pending_event"]["context"]),jid,did,config=ex["config"])
    write(ledger.root/"contexts"/f"{did}.json",context.data)
    row={"attempt_id":"A000001","job_id":jid,"decision_id":did,**ledger.identity(context,jid,did),
         "origin":"jev","model":ex["config"]["model"],"send_started":False,"state":"INTENT","history":[],
         "transport":None,"transport_digest":None,"selection":None,"selection_digest":None}
    ledger.data["requests"].append(row)
    ledger._transition(row,"INTENT")
    row["send_started"]=True
    ledger._transition(row,"SENDING")
    durable._recover_sending(ex,{"ledger":ledger,"requests":[deepcopy(row)]})
    result=ledger._load()["requests"][0]
    assert result["state"]=="UNKNOWN_SEND" and result["transport"]["network_attempted"] is None
    head=ledger.head.copy()
    durable._recover_sending(ex,{"ledger":ledger,"requests":[deepcopy(result)]})
    assert ledger._load()["requests"][0]==result and ledger.head==head
    assert _live_list_price({"usage":"UNKNOWN"},result,schedule["identity"]["service"])=="UNKNOWN"
    print("synthetic ledger: actual send gate admits next send at 13, rejects at 14; recovery preserves UNKNOWN_SEND with no retry")

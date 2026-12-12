"""Check committed presend receipts and, optionally, the channel-confirmed approval."""
import hashlib
import json
from pathlib import Path, PurePosixPath
import sys

from semantic_pallet_planner.jev_select.contracts import digest, validate_schema

OUTPUTS = Path("semantic_pallet_planner/outputs")
PACKAGE = Path("semantic_pallet_planner/src/semantic_pallet_planner")
RECEIPTS = OUTPUTS / "JEV_JM_C1_FIRST_PAIR_FORMAL_PRESEND_20261206_01"
FROZEN = OUTPUTS / "JEV_JM_C1_FIRST_PAIR_PLAN_FREEZE_20261205_01/four_slot_plan.json"
PLAN_QA = OUTPUTS / "JEV_JM_C1_FIRST_PAIR_PLAN_INDEPENDENT_QA_20261205_01/next_stage_admission.json"
ENTRY_QA = OUTPUTS / "JEV_JM_C1_PRODUCTION_INDEPENDENT_QA_20261205_01/next_stage_admission.json"
SCHEDULE = "4cabe7ab50361b6c8d3a4758640510a2d53f8a96c69a1c3c1bb5813a005254c9"
SLOTS = ("A_R1", "B_R1", "B_R2", "A_R2")
COUNTERS = ("confirmed_network_attempts", "send_quota_used", "real_calls",
            "unconfirmed_send_count", "unknown_send_count")
SCOPE = "C1_FIRST_PAIR_LIVE"


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def read(path):
    return json.loads(path.read_bytes())


def by_ref(ref):
    path = Path(ref["path"])
    assert sha(path) == ref["sha256"], path
    return read(path)


def check_slots(prepare, receipt, readback, metrics, plan):
    bindings = prepare["slot_bindings"]
    assert bindings == receipt["slot_bindings"]
    assert tuple(slot["slot"] for slot in bindings) == SLOTS
    assert len({slot["execution_digest"] for slot in bindings}) == len(SLOTS)
    assert sum(slot["max_sends"] for slot in bindings) == 56
    assert tuple(slot["slot"] for slot in metrics["slots"]) == SLOTS
    assert receipt["slot_status"] == readback["slot_status"] == dict.fromkeys(SLOTS, "NOT_RUN")
    for slot, planned, row in zip(bindings, plan["slots"], metrics["slots"], strict=True):
        for key in ("slot", "allocation_id", "job_id", "first_decision_id", "first_request_id", "ledger_id"):
            assert slot[key] == planned[key], (slot["slot"], key)
        assert slot["pair_id"] == prepare["pair_id"]
        assert slot["decision_namespace"] == slot["job_id"] + "_D"
        assert slot["ledger_root"] == str(PurePosixPath(prepare["storage_root"]) / "slots" / slot["slot"] / "ledger")
        assert slot["max_sends"] == planned["continuation_send_upper_bound"] == 14
        assert slot["forced_sends"] == planned["first_step_send_upper_bound"] == 0
        anchor = {key: slot[key] for key in ("execution_digest", "ledger_id", "ledger_root",
                                             "first_decision_id", "first_request_id")}
        anchor.update(scope=SCOPE, version="jev_jm_c1_live_ledger_binding_v1", real_calls_authorized=0)
        assert digest(anchor) == slot["ledger_binding_digest"], slot["slot"]
        assert row["allocation_id"] == slot["allocation_id"] and row["status"] == "NOT_RUN"
        assert row["requests_digest"] == digest([]) and row["new_commits"] == 0
        assert row["inherited_commits"] == 3 and all(row[key] == 0 for key in COUNTERS)


def check_receipts():
    readback = read(RECEIPTS / "qa_readback.json")
    receipt = read(RECEIPTS / "unlaunched_receipt.json")
    prepare_path = RECEIPTS / "prepare.stdout.json"
    assert set(readback["files_sha256"]) == {
        prepare_path.name, "validate.stdout.json", "metrics.stdout.json", "unlaunched_receipt.json"
    }
    for filename, expected in readback["files_sha256"].items():
        assert sha(RECEIPTS / filename) == expected, filename
    assert prepare_path.read_bytes() == (RECEIPTS / "validate.stdout.json").read_bytes()
    for prefix in ("validate", "metrics"):
        expected = receipt[f"{prefix}_receipt"]["sha256"]
        assert expected == readback["files_sha256"][f"{prefix}.stdout.json"]

    prepare = read(prepare_path)
    metrics = read(RECEIPTS / "metrics.stdout.json")
    assert all(data["schedule_digest"] == SCHEDULE for data in (prepare, receipt, readback, metrics))
    identity = prepare["identity"]
    assert digest(identity) == prepare["identity_digest"] == receipt["identity_digest"] == readback["identity_digest"]
    assert identity["operation_environment"] == receipt["operation_environment"]
    assert identity["presend_qa_admission_sha256"] == sha(ENTRY_QA)
    assert identity["metrics_sha256"] == sha(PACKAGE.parent / "jev_d1_metrics/__init__.py")
    service_path = PACKAGE / "jev_select/configs/jm_c1_live_service_v1.json"
    service_sha = sha(service_path)
    assert identity["service"] == read(service_path)
    assert service_sha == identity["service_protocol_sha256"] == receipt["service_protocol_sha256"]
    assert service_sha == metrics["pricing_reference_sha256"]
    source_hashes = {
        p.relative_to(PACKAGE).as_posix(): sha(p)
        for p in PACKAGE.rglob("*")
        if p.is_file() and p.suffix in (".py", ".json")
        and not {"tests", "__pycache__"}.intersection(p.relative_to(PACKAGE).parts)
    }
    assert digest(source_hashes) == identity["runtime"]["source"]

    plan = read(FROZEN)
    subject = plan["subject"]
    original = by_ref(subject["target_stage"])["checkpoint"]
    by_ref(subject["registration"])
    inherited = subject["history"]["inherited_commits"]
    assert [row["item_id"] for row in inherited] == ["item_02", "item_04", "item_03"]
    for row in inherited:
        assert row["status"] == "STABLE"
        for key in ("monitor", "commit", "ready_state"):
            by_ref(row[key])
    evidence = {
        "plan_sha256": sha(FROZEN), "qa_admission_sha256": sha(PLAN_QA),
        "registration_sha256": subject["registration"]["sha256"],
        "original_record_digest": original["record_digest"],
        "inherited_commits": [{key: value for key, value in row.items() if key != "status"} for row in inherited],
    }
    assert plan["plan_id"] == prepare["plan_id"] == receipt["plan_id"]
    root = prepare["storage_root"]
    assert root == receipt["root"] == readback["root"]
    assert receipt["schedule"]["path"] == root + "/schedule.json"
    assert receipt["schedule"]["sha256"] == readback["schedule_file_sha256"]
    assert digest([root, evidence, identity]) == prepare["pair_id"] == receipt["pair_id"]
    assert subject["baseline"] == receipt["frozen_pair"]["baseline"] == "baseline_3"
    assert subject["candidate_count"] == 48 and subject["cursor"] == 6
    assert receipt["frozen_pair"] == {"baseline": "baseline_3", "decision": "D0003", "A": "C11", "B": "C25"}
    assert [subject["actions"][role]["original_label"] for role in ("A", "B")] == ["C11", "C25"]
    check_slots(prepare, receipt, readback, metrics, plan)

    assert prepare["status"] == "PRESEND_VALIDATED"
    assert prepare["unsigned_schedule_authorized_calls"] == prepare["permits_issued"] == 0
    assert prepare["proposed_max_sends"] == 56
    assert readback["batch_status"] == receipt["batch_status"] == metrics["batch_status"] == "IN_PROGRESS"
    assert receipt["launch_digest"] is readback["launch_digest"] is metrics["launch_digest"] is None
    assert receipt["launch_file_present"] is False
    assert readback["launch_file_check"] == {
        "path": root + "/launch.json", "lexists_before": False, "lexists_after": False
    }
    assert receipt["preflight"].startswith("NOT_RUN") and readback["preflight"] == "NOT_RUN"
    assert metrics["cancellation_digest"] is None and all(metrics[key] == 0 for key in COUNTERS)
    assert receipt["real_calls"] == readback["network_attempts"] == 0
    assert metrics["research_result"] == metrics["formal_metrics"] == "NOT_RUN"
    assert metrics["whole_order"]["items"] == 18 and metrics["planned_slots"] == 4
    assert metrics["planned_pairs"] == 2 and metrics["valid_pairs"] == 0
    assert all(pair["outcome"] == "NOT_RUN" and not pair["valid"] for pair in metrics["pairs"])
    assert metrics["GP6"] == "PAUSED"
    print("PASS archived SHA-256, frozen inputs, source, pair/ledger identities and initial four-slot state")
    print("NOT_RUN Linux same-root preflight and direct read of persisted schedule.json")
    return prepare


def check_approval(prepare, path, expected):
    assert sha(path) == expected
    approval = read(path)
    validate_schema("jev_jm_c1_live_authorization_v1", approval)
    assert approval["record_digest"] == digest({key: value for key, value in approval.items() if key != "record_digest"})
    for key in ("schedule_digest", "pair_id", "identity_digest"):
        assert approval[key] == prepare[key]
    assert approval["service_protocol_sha256"] == prepare["identity"]["service_protocol_sha256"]
    assert approval["user_authorization_ref"].strip() and approval["independent_qa_ref"].strip()
    assert approval["max_sends"] == 56 and len(approval["permits"]) == 4
    for permit, slot in zip(approval["permits"], prepare["slot_bindings"], strict=True):
        validate_schema("jev_jm_c1_live_permit_v1", permit)
        assert permit["record_digest"] == digest({key: value for key, value in permit.items() if key != "record_digest"})
        assert all(permit[key] == value for key, value in slot.items())
    print(f"PASS channel approval SHA-256 and four receipt-bound permit schemas: {expected}")


if __name__ == "__main__":
    receipt = check_receipts()
    if len(sys.argv) == 3:
        check_approval(receipt, Path(sys.argv[1]), sys.argv[2])
    elif len(sys.argv) != 1:
        raise SystemExit("Usage: check_receipt.py [authorization_path authorization_sha256]")

"""Read-only verification of the C1 offline plan and its saved evidence."""
from collections import Counter
from decimal import Decimal
from hashlib import sha256
from importlib import metadata
import json
from math import prod
from pathlib import Path
import platform
import re
import subprocess
from urllib.parse import unquote

OUT = Path(__file__).resolve().parent.relative_to(Path.cwd())
OUTPUTS = OUT.parent
QA = OUTPUTS / "JEV_JM_C1_PREFIX_INDEPENDENT_QA_20261205_01"
SUPPLEMENT = OUTPUTS / "JEV_JM_C1_SAVED_FIT_SUPPLEMENT_20261205_01"
STARTUP = OUTPUTS / "JEV_JM_C1_PREFIX_STARTUP_VALIDATION_20261205_01"


def read(path):
    return json.loads(Path(path).read_bytes())


def hexdigest(data):
    return sha256(data).hexdigest()


def digest(value):
    return hexdigest(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                separators=(",", ":"), allow_nan=False).encode())


def file_bytes(ref):
    raw = Path(ref["path"]).read_bytes()
    assert hexdigest(raw) == ref["sha256"], ref["path"]
    return raw


def point(ref):
    raw = file_bytes(ref)
    value = json.loads(raw.splitlines()[ref["line"] - 1] if "line" in ref else raw)
    pointer = ref.get("pointer", "")
    for token in pointer.split("/")[1:]:
        token = token.replace("~1", "/").replace("~0", "~")
        value = value[int(token)] if isinstance(value, list) else value[token]
    return value


def check_refs(value):
    if isinstance(value, dict):
        if {"path", "sha256"} <= value.keys():
            if "pointer" in value:
                point(value)
            else:
                file_bytes(value)
        for child in value.values():
            check_refs(child)
    if isinstance(value, list):
        for child in value:
            check_refs(child)


def check_manifest(manifest, revision=None, historical_index=False):
    for row in manifest["files"]:
        if historical_index and row["path"].endswith("/README.md") and row["path"].startswith("docs/"):
            raw = subprocess.check_output(["git", "show", f'{revision}:{row["path"]}'])
            assert hexdigest(raw) == row["sha256"], row["path"]
        else:
            raw = file_bytes(row)
        assert len(raw) == row["bytes"], row["path"]
    return len(manifest["files"])


def verify():
    plan = read(OUT / "four_slot_plan.json")
    gaps = read(OUT / "prerequisite_gaps.json")
    check_refs(plan)
    check_refs(gaps)

    subject = plan["subject"]
    originals = {r["path"]: r["sha256"] for r in subject["registered_originals"]}
    assert len(originals) == 32 and originals == point(subject["registration"])
    cp = point(subject["target_stage"])
    event = cp["pending_event"]
    state = point(subject["physical_state"])
    runtime = point(subject["runtime_task"])
    raw_task = point(subject["original_task"])
    assert digest(raw_task) == runtime["frozen_task_digest"]
    assert digest(runtime) == cp["task_digest"] == subject["runtime_task_digest"]
    assert cp["phase"] == subject["phase"] == "DECISION_READY"
    assert cp["cursor"] == subject["cursor"] == state["arrival_count"] == 6
    assert event["decision_id"] == subject["original_decision_id"]
    assert state["arrived_ids"] == runtime["arrival_order"][:6]
    assert state == event["before"] == event["after"]
    assert point(subject["original_observation"])["request_id"] == subject["original_observation_request_id"]
    assert all(event[k] is None for k in ("selection", "monitor", "action", "proposed_action"))
    assert subject["buffer"] == [{"slot": row["slot"], "item_id": row["item"]["item_id"],
                                  "arrival_index": row["arrival_index"]}
                                 for row in point(subject["pending_buffer"])]
    assert subject["buffer"] == [
        {"slot": 0, "item_id": "item_01", "arrival_index": 0},
        {"slot": 1, "item_id": "item_05", "arrival_index": 4},
        {"slot": 2, "item_id": "item_06", "arrival_index": 5},
    ]

    pool = point(subject["original_pool"])
    mapping = point(subject["display_mapping"])
    assert pool == point(subject["stage_pool"]) == [row["frozen_candidate"] for row in point(subject["public_pool"])]
    assert len(pool) == len(mapping) == subject["candidate_count"] == subject["mapping_count"] == 48
    public_mapping = {row["label"]: (row["candidate_id"], row["candidate_digest"])
                      for row in point(subject["public_mapping"])}
    assert mapping == point(subject["stage_mapping"])
    assert public_mapping == {label: (row["candidate_id"], row["candidate_digest"]) for label, row in mapping.items()}
    assert {row["candidate_id"]: digest(row) for row in pool} == {
        cid: d for cid, d in public_mapping.values()
    }

    history = subject["history"]
    assert history["count_in_full_order_metrics"] and not history["count_in_new_ledger"]
    assert len(point(history["history_ref"])) == 9
    placed = point(subject["area_load_ledger"])
    rows = history["inherited_commits"]
    assert [r["item_id"] for r in rows] == [r["item_id"] for r in placed] == ["item_02", "item_04", "item_03"]
    assert [Decimal(str(r["supported_load_kg"])) for r in placed] == [Decimal("6.236"), 0, 0]
    for idx, row in enumerate(rows):
        monitor, commit, ready = (point(row[k]) for k in ("monitor", "commit", "ready_state"))
        assert row["status"] == monitor["status"] == "STABLE"
        assert row["monitor_result_digest"] == monitor["result_digest"]
        assert digest(monitor["result"]) == monitor["result_digest"]
        assert commit["monitor"] == monitor and commit["event"] == "PLACE"
        assert commit["action"]["candidate_id"] == row["candidate_id"]
        assert commit["decision_id"] == row["decision_id"]
        assert commit["after"] == ready and ready["placed_items"][-1]["item_id"] == row["item_id"]
        assert tuple(Path(row[k]["path"]).stem for k in ("monitor", "commit", "ready_state")) == tuple(
            f"{n + 6 * idx:06d}" for n in (6, 7, 8))
    assert placed == point(rows[-1]["ready_state"])["placed_items"]

    basis = subject["selection_basis"]
    pairs = point(basis["strict_archive"])
    selected = point(basis["selected_record"])
    pair_line = point(basis["pair_jsonl"])
    assert basis["keys"] == point(basis["rule"]) == [
        "baseline numeric", "actual decision ordinal numeric", "candidate A ID", "candidate B ID"]
    keys = [(row["baseline"], row["decision"], row["A"], row["B"]) for row in pairs]
    assert sorted(keys) == keys and len(set(keys)) == len(pairs) == 315
    assert pairs[0] == selected and (selected["baseline"], selected["decision"]) == (3, 3)
    assert point(basis["state_inventory"])["decision_id"] == point(basis["registered_state"])["decision_id"] == event["decision_id"]
    scope = plan["source_scope"]
    assert {p["original_order"] for p in pairs} == {scope["original_order"]} == {"00100150"}
    counts = Counter((r["baseline"], r["decision"]) for r in pairs)
    assert len(counts) == scope["strict_states"] == 5
    assert counts == {(r["baseline"], r["decision"]): r["count"] for r in scope["strict_distribution"]}
    assert scope["archived_unregistered_strict_pairs"] == len(pairs) - scope["registered_pairs"] == 314

    archive = point(plan["identity"]["archived_startup"]["material"])
    assert archive["classification"] == plan["classification"] == "NON_EXECUTABLE"
    assert archive["record_digest"] == plan["identity"]["archived_startup"]["record_digest"]
    assert digest({k: v for k, v in archive.items() if k != "record_digest"}) == archive["record_digest"]
    assert archive["startup_config_digest"] == plan["identity"]["archived_startup"]["config_digest"]
    assert archive["inherited_commits"] == [{k: v for k, v in r.items() if k != "status"} for r in rows]
    assert subject["fit_relation"] == selected["fit_relation"] == pair_line["fit_relation"] == "B_STRICT_SUPERSET"
    for role, label, index, coords, fit in (
        ("A", "C11", 8, ("-175", "45"), []),
        ("B", "C25", 2, ("-275", "207.5"), ["item_05", "item_06"]),
    ):
        action = subject["actions"][role]
        candidate = point(action["original_pool_member"])
        assert candidate == pool[index] == point(action["target_pool_member"])
        assert candidate["candidate_id"] == action["candidate_id"] == selected[role] == mapping[label]["candidate_id"]
        assert action["original_label"] == label and point(action["original_mapping"]) == mapping[label]
        assert all(Decimal(str(candidate["pose"][k])) == Decimal(action["pose"][k]) == Decimal(v)
                   for k, v in zip(("x_mm", "y_mm", "yaw_deg", "z_base_mm"), (*coords, "90", "0"), strict=True))
        assert candidate["pick_item_id"] == action["pick_item_id"] == "item_01"
        assert candidate["oriented_size_mm"] == list(map(int, action["oriented_size_mm"])) == [390, 585, 115]
        assert action["fit_ids"] == selected[f"{role}_fit_ids"] == pair_line[f"{role}_fit_ids"] == fit
        start = archive["starts"][role]
        assert start["phase"] == "SELECTED" and start["cursor"] == 6 and start["state"] == state and start["events"] == []
        saved = start["pending_event"]
        assert saved["bundle"] == event["bundle"] and saved["context"]["display_mapping"] == mapping
        assert saved["monitor"] is None and saved["action"] is None
        selection = saved["selection"]
        assert selection["selected_display_id"] == label and selection["selected_candidate_id"] == action["candidate_id"]
        assert selection["model_call_count"] == 0 and selection["network_attempted"] is False

    assert point(gaps["qa_unchanged_archive_rejection"])["stderr"] == "c1_prefix_startup_material_changed"
    assert point(gaps["qa_local_readback"])["stdout"]["status"] == "STARTUP_VALIDATED"
    assert gaps["operator_recheck"] == "NOT_RUN"

    endpoints = plan["endpoint_rule"]
    denominator = endpoints["denominator"]
    assert denominator["items"] == len(runtime["items"]) == 18
    assert denominator["volume_mm3"] == sum(prod(i["dimensions_mm"].values()) for i in runtime["items"])
    assert Decimal(denominator["mass_kg"]) == sum(Decimal(str(i["mass_kg"])) for i in runtime["items"])
    assert endpoints["primary_order"] == ["stable_complete", "placed_volume_ratio"]
    assert endpoints["delta"] == "B_MINUS_A" and endpoints["ratio_tolerance"] == 1e-9
    assert plan["registered_repeat_pair_count"] == len(plan["repeat_pairs"]) == 2
    assert [(r["A"], r["B"], r["status"]) for r in plan["repeat_pairs"]] == [
        ("A_R1", "B_R1", "NOT_RUN"), ("A_R2", "B_R2", "NOT_RUN")]

    slots = plan["slots"]
    assert plan["registered_slot_count"] == len(slots) == 4
    assert [(r["order"], r["slot"]) for r in slots] == list(enumerate(("A_R1", "B_R1", "B_R2", "A_R2"), 1))
    for field in ("job_id", "allocation_id", "first_decision_id", "first_request_id", "job_root", "ledger_root", "ledger_id"):
        assert len({row[field] for row in slots}) == 4
    budget = plan["budget"]
    cap = len(runtime["items"]) - len(rows) - budget["forced_first_steps_per_slot"]
    assert cap == budget["continuation_send_upper_bound_per_slot"] == 14
    assert len(slots) * cap == budget["total_theoretical_send_upper_bound"] == 56
    assert budget["real_calls_authorized"] == budget["actual_sends"] == budget["permits_issued"] == 0
    for slot in slots:
        assert (slot["action_role"], slot["repeat"].upper()) == tuple(slot["slot"].split("_"))
        assert slot["status"] == slot["metrics"] == slot["result"] == "NOT_RUN"
        assert slot["initial_event_ledger"] == [] and slot["permit_status"] == "PENDING"
        assert not Path(slot["job_root"]).exists() and not Path(slot["ledger_root"]).exists()
        assert slot["first_step_send_upper_bound"] == slot["authorized_sends"] == slot["actual_sends"] == 0
        assert slot["continuation_send_upper_bound"] == cap

    policy = plan["common_policy"]
    conf = point(policy["configuration_basis"])
    assert all(conf[k] == v for k, v in policy["configuration_values"].items())
    assert policy["followup"]["selector"] == "jev_no_memory" and policy["followup"]["memories"] == []
    assert policy["monitor"]["enabled"] and policy["monitor"]["algorithm"] == "pct_exact_pose_network_v3"
    assert policy["monitor"]["kernel_config"] == point(policy["monitor"]["config_evidence"])
    stop = plan["stopping_rules"]
    assert stop["sequence"] == ["SELECTED", "MONITORED", "COMMITTED_OR_TERMINATED"]
    assert {"UNKNOWN_SEND", "UNASSESSABLE", "ERROR"} <= set(stop["technical_stop"])
    assert plan["execution_admission"] == gaps["execution_admission"] == "NOT_READY"
    assert plan["GP6"] == gaps["GP6"] == "PAUSED" and plan["stop"]

    source = plan["identity"]["source_candidate"]
    package = Path(source["package"])
    hashes = {p.relative_to(package).as_posix(): hexdigest(p.read_bytes())
              for p in package.rglob("*") if p.is_file() and p.suffix in (".py", ".json")
              and not {"tests", "__pycache__"}.intersection(p.relative_to(package).parts)}
    assert len(hashes) == source["file_count"] and digest(hashes) == source["source_manifest_digest"]
    baseline = plan["repository"]["synchronized_head"]
    assert subprocess.check_output(["git", "rev-parse", baseline], text=True).strip() == baseline
    permitted_changes = {
        "docs/02_阶段实施方案/Jev/README.md", "docs/03_阶段产出分析/Jev/README.md",
    }
    tracked_changes = subprocess.check_output(["git", "diff", "--name-only", "-z", baseline]).decode().split("\0")
    assert set(filter(None, tracked_changes)) <= permitted_changes
    manifests = {
        "supplement": check_manifest(read(SUPPLEMENT / "manifest.json")),
        "startup": check_manifest(read(STARTUP / "manifest.json")),
        "independent_qa": check_manifest(read(QA / "delivery_manifest.json"), baseline, historical_index=True),
    }
    manifest = OUT / "manifest.json"
    if manifest.is_file() and "files" in read(manifest):
        check_manifest(read(manifest))
        check_refs(read(manifest))
        check_refs(read(OUT / "handoff.json"))

    reports = Path("docs/03_阶段产出分析/Jev")
    drafts = Path("docs/02_阶段实施方案/Jev")
    docs = [drafts / "Jev_JM-D1_C1首对AB离线方案冻结_20261205.md",
            reports / "Jev_JM-D1_C1首对AB离线冻结验收_20261205_01.md"]
    links = 0
    for document in docs + [folder / "README.md" for folder in (drafts, reports)]:
        content = document.read_text(encoding="utf-8")
        if document.name == "README.md":
            content = "\n".join(line for line in content.splitlines() if "C1首对AB离线" in line)
            assert content
        for raw in re.findall(r"\]\(([^)]+)\)", content):
            path, _, anchor = unquote(raw).partition("#")
            target = document.parent / path
            assert target.is_file(), (document, raw)
            if anchor:
                headings = re.findall(r"^#{1,6} (.+)$", target.read_text(encoding="utf-8"), re.MULTILINE)
                slugs = {re.sub(r"[^\w\s-]", "", heading.lower()).replace(" ", "-") for heading in headings}
                assert anchor in slugs, (document, raw)
            links += 1
    dependencies = {}
    for name in ("jsonschema", "numpy", "scipy"):
        try:
            dependencies[name] = metadata.version(name)
        except metadata.PackageNotFoundError:
            dependencies[name] = "UNKNOWN"
    print(json.dumps({
        "status": "PASS", "scope": "只读 SHA-256、JSON 指针、原归档值、计划一致性与本地链接",
        "registered_originals": len(originals), "input_manifest_files": manifests,
        "saved_pool_members": len(pool), "display_mappings": len(mapping),
        "inherited_stable_commits": len(rows), "strict_pairs_registered": scope["registered_pairs"],
        "planned_slots": len(slots), "planned_repeat_pairs": len(plan["repeat_pairs"]),
        "links": links, "source_files": len(hashes),
        "local_metadata": {"platform": platform.platform(), "python": platform.python_version(),
                           "dependency_metadata": dependencies},
    }, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    verify()

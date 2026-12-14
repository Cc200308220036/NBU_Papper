"""Frozen finale scope and development-only asset loading."""
from contextlib import contextmanager
from pathlib import Path
import sys

from semantic_pallet_planner.jev_select.contracts import JevSelectError, digest
from semantic_pallet_planner.jev_select.ebank import calibration_v4
from semantic_pallet_planner.jev_select.ledger import read
from semantic_pallet_planner.jev_select.tier_e import (
    RAW_BEDBPP_REL, build_bedbpp_packaging_task, decode_authorized_bedbpp_order, load_pool_manifest,
)
from semantic_pallet_planner.jev_select.tier_e.datasets import file_sha256
from semantic_pallet_planner.jev_select.tier_e.guards import GuardPolicy, isolation_guard, read_git_head
from semantic_pallet_planner.jev_select.tier_e.m5_policy import TWO
from semantic_pallet_planner.jev_select.tier_p.runner import configuration

REPO = Path(__file__).resolve().parents[3]
BASE = "717d51452b69e751465a309ff22fcaae9a83a9e5"
OUTPUTS = Path("semantic_pallet_planner/outputs")
OLD = OUTPUTS / "EXP_TIER_E_20261214_E5C_EBANK_V2_LIVE_FASTFAIL"
CONT = OUTPUTS / "EXP_TIER_E_20261214_E5C2_CONT_REMAINING_SLOTS"
OUT = OUTPUTS / "EXP_TIER_E_20261214_E5C3_LONG_ORDER_FINAL"
SNAPSHOT = OUTPUTS / "EXP_TIER_E_20261214_E5A2_EBANK_CALIBRATION_FIX/ebank_v2_snapshot.json"
SNAPSHOT_SHA = "c0e9c478c9296febab1fd82fa679987356e5fc2400316196b97068d6ab90bca5"
POOL_SHA = "cd820c624f38ba53f43ad11ea9bc2d4b686a8aa157f1080f746cd5afa6ca0f0f"
ORDERS = {"00100555": 18, "00102102": 24, "00103924": 33}
FIRST, SECOND, THIRD = ORDERS
M0, M3, M4 = "M0_F0_N", "M3_Bank_Text", "M4_Bank_PoE_v4"
UNIFORM, M5F = "Uniform_Bank_PoE_v4", TWO
REMOTE = (M0, M3, M4)
ARMS = REMOTE + (UNIFORM, M5F)
OLD_RESERVED, HARD_CAP, TOTAL_CAP = 63, 162, 225
TIMEOUT = 90.0
TAU_EXP = 0.0505025208558
MODEL = "jev-1.14.0"
ENDPOINT = "https://api.typesafe.ai/v1/systemone"
CREDENTIAL_FILE = "typesafe_api_key.md"
TEST = ("PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=semantic_pallet_planner/src python -m unittest "
        "semantic_pallet_planner/tests/unit/test_e5c3_final.py")
COMMAND = ("PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=semantic_pallet_planner/src python "
           "semantic_pallet_planner/scripts/tier_e/e5c3_live.py")
DRY = COMMAND + " dry --unit-exit 0"
LIVE = COMMAND + " live --authorize-live-sends 162"


def need(condition, code):
    if not condition:
        raise JevSelectError(code)


def slot(cid, arm, *, fresh=False):
    prefix, suffix = ("E5C3", "_FRESH") if fresh else ("E5C", "")
    return {"id": f"{prefix}_{cid}__{arm}{suffix}", "component": cid, "arm": arm, "planned_items": ORDERS[cid]}


def matrix():
    return [slot(cid, arm) for cid in ORDERS for arm in ARMS]


def continuation():
    return ([slot(THIRD, arm) for arm in (M4, UNIFORM, M5F, M3)]
            + [slot(THIRD, M0, fresh=True), slot(SECOND, M3, fresh=True)])


def source_identity(repo=REPO):
    paths = sorted((repo / "semantic_pallet_planner/scripts/tier_e").glob("e5c3_*.py"))
    paths.append(repo / "semantic_pallet_planner/tests/unit/test_e5c3_final.py")
    return {str(path.relative_to(repo)): file_sha256(path) for path in paths}


def prepare(archive, repo=REPO):
    need(read_git_head(repo) == BASE, "E5C3_BASE_CHANGED")
    calibration = {"version": calibration_v4.VERSION, "tau": TAU_EXP, "smoothing": calibration_v4.SMOOTHING,
                   "prior_min": calibration_v4.PRIOR_MIN, "prior_max": calibration_v4.PRIOR_MAX}
    batch = archive["batch"]
    need(calibration == batch["calibration"] == {"version": "ebank_v2_calibration_v4", "tau": TAU_EXP,
         "smoothing": .10, "prior_min": .15, "prior_max": .65}, "E5C3_CALIBRATION_CHANGED")
    need(file_sha256(repo / SNAPSHOT) == batch["snapshot_sha256"] == SNAPSHOT_SHA, "E5C3_SNAPSHOT_CHANGED")
    cards = read(repo / SNAPSHOT)["cards"]
    need(len(cards) == len({c["card_id"] for c in cards}) == 19, "E5C3_CARD_COUNT_CHANGED")
    _, pool = load_pool_manifest(repo, expected_sha256=POOL_SHA)
    tasks, configs = {}, {}
    for cid, count in ORDERS.items():
        entry = pool[cid]
        need(entry["items"] == count and entry["representative_raw_key"] == cid, "E5C3_SCOPE_CHANGED")
        raw = decode_authorized_bedbpp_order(repo / RAW_BEDBPP_REL, entry, allowed_keys={cid})
        task = build_bedbpp_packaging_task(repo, entry, raw)
        need(len(task["items"]) == count and digest(task) == batch["task_digests"][cid], "E5C3_TASK_CHANGED")
        old = batch["configs"][cid]
        config = configuration(task, old["runtime_identity"]["data_identity"])
        need(config == old == archive["continuation_batch"]["configs"][cid] and config["timeout_s"] == 30.0, "E5C3_COMPARISON_CONFIG_CHANGED")
        tasks[cid], configs[cid] = task, config
    binding = {"kind": "EXPOSED_EXPLORATION", "commit": BASE, "sources": source_identity(repo),
               "slots": continuation(), "task_digests": batch["task_digests"], "configs": configs,
               "archive_tree_sha256": {name: info["sha"] for name, info in archive["archives"].items()}, "pool_sha256": POOL_SHA, "snapshot_sha256": SNAPSHOT_SHA,
               "cards": len(cards), "calibration": calibration, "model": MODEL, "endpoint": ENDPOINT,
               "capture_http_error_body": True, "redact_response_credentials": True, "max_retries": 0,
               "wire": "compact_ancestors_v1", "timeout_s": TIMEOUT,
               "timeout_scope": "actual_http_transport_only", "caps": {"old": OLD_RESERVED, "new": HARD_CAP, "combined": TOTAL_CAP},
               "official_record": str(OLD / "exp_card.md"), "official_docs": batch["official_docs"],
               "docs_accessed": batch["docs_accessed"]}
    return tasks, cards, binding


_ACTIVE_FORMAL_GUARDS = []


def _formal_audit(event, args):
    if not _ACTIVE_FORMAL_GUARDS or event not in {"open", "os.listdir", "os.scandir"} or not args:
        return
    path = args[0]
    if isinstance(path, bytes):
        path = path.decode(errors="replace")
    if not isinstance(path, (str, Path)):
        return
    parts = Path(path).parts + Path(path).resolve().parts
    if any(p.lower().startswith(("pool1", "exp_tier_p", "tp_")) for p in parts):
        for counter in _ACTIVE_FORMAL_GUARDS:
            counter["blocked_formal"] += 1
        raise PermissionError("E5C3_FORMAL_HOLDOUT_BLOCKED")


sys.addaudithook(_formal_audit)


@contextmanager
def guard(*, raw=False, live=False):
    probes = (("uname", "-p"), ("file", "-b", sys.executable),
              ("file", "-b", str(Path(sys.executable).resolve())))
    with isolation_guard(GuardPolicy(block_raw=not raw, block_credentials=not live, block_network=not live,
                                    allowed_subprocesses=probes)) as counters:
        counters["blocked_formal"] = 0
        _ACTIVE_FORMAL_GUARDS.append(counters)
        try:
            yield counters
        finally:
            _ACTIVE_FORMAL_GUARDS.pop()

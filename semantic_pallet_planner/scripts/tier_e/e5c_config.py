"""Frozen E5c inputs and runtime binding."""
from pathlib import Path

from semantic_pallet_planner.jev_select.contracts import JevSelectError, digest
from semantic_pallet_planner.jev_select.ebank import calibration_v4
from semantic_pallet_planner.jev_select.tier_e import (
    RAW_BEDBPP_REL, build_bedbpp_packaging_task, decode_authorized_bedbpp_order, load_pool_manifest,
)
from semantic_pallet_planner.jev_select.tier_e.datasets import file_sha256
from semantic_pallet_planner.jev_select.tier_e.guards import read_git_head
from semantic_pallet_planner.jev_select.tier_e.m5_policy import TWO
from semantic_pallet_planner.jev_select.ledger import read
from semantic_pallet_planner.jev_select.tier_p.runner import configuration

REPO = Path(__file__).resolve().parents[3]
BASE = "757eae232fd291e4e2a333d19c6d386d0cf5dcb7"
OUTPUTS = Path("semantic_pallet_planner/outputs")
OUT = OUTPUTS / "EXP_TIER_E_20261214_E5C_EBANK_V2_LIVE_FASTFAIL"
SNAPSHOT = OUTPUTS / "EXP_TIER_E_20261214_E5A2_EBANK_CALIBRATION_FIX/ebank_v2_snapshot.json"
SNAPSHOT_SHA = "c0e9c478c9296febab1fd82fa679987356e5fc2400316196b97068d6ab90bca5"
POOL_SHA = "cd820c624f38ba53f43ad11ea9bc2d4b686a8aa157f1080f746cd5afa6ca0f0f"
ORDERS = {"00100555": 18, "00102102": 24, "00103924": 33}
FIRST = next(iter(ORDERS))
M0, M3, M4 = "M0_F0_N", "M3_Bank_Text", "M4_Bank_PoE_v4"
UNIFORM, M5F = "Uniform_Bank_PoE_v4", TWO
REMOTE = (M0, M3, M4)
ARMS = REMOTE + (UNIFORM, M5F)
FIRST_CAP, HARD_CAP = 54, 225
TAU_EXP = 0.0505025208558
MODEL = "jev-1.14.0"
ENDPOINT = "https://api.typesafe.ai/v1/systemone"
CREDENTIAL_FILE = "typesafe_api_key.md"
API_DOCS = ("https://docs.typesafe.ai/introduction/quickstart", "https://docs.typesafe.ai/api/system-one.md",
            "https://docs.typesafe.ai/api/errors", "https://docs.typesafe.ai/models")


def need(condition, code):
    if not condition:
        raise JevSelectError(code)


def matrix():
    return [{"id": f"E5C_{cid}__{arm}", "component": cid, "arm": arm, "planned_items": count}
            for cid, count in ORDERS.items() for arm in ARMS]


def load_inputs(repo):
    need(read_git_head(repo) == BASE, "E5C_BASE_CHANGED")
    need((calibration_v4.VERSION, calibration_v4.SMOOTHING, calibration_v4.PRIOR_MIN, calibration_v4.PRIOR_MAX)
         == ("ebank_v2_calibration_v4", .10, .15, .65), "E5C_CALIBRATION_CHANGED")
    need(file_sha256(repo / SNAPSHOT) == SNAPSHOT_SHA, "E5C_SNAPSHOT_CHANGED")
    cards = read(repo / SNAPSHOT)["cards"]
    need(len(cards) == len({card["card_id"] for card in cards}) == 19, "E5C_CARD_COUNT_CHANGED")
    _, pool = load_pool_manifest(repo, expected_sha256=POOL_SHA)
    tasks = {}
    for cid, count in ORDERS.items():
        entry = pool[cid]
        need(entry["items"] == count and entry["representative_raw_key"] == cid, "E5C_SCOPE_CHANGED")
        raw = decode_authorized_bedbpp_order(repo / RAW_BEDBPP_REL, entry, allowed_keys={cid})
        need(len(raw["item_sequence"]) == count, "E5C_ORDER_COUNT_CHANGED")
        tasks[cid] = build_bedbpp_packaging_task(repo, entry, raw)
        need(len(tasks[cid]["items"]) == count, "E5C_TASK_COUNT_CHANGED")
    return tasks, cards


def source_identity(repo):
    paths = sorted(Path(__file__).parent.glob("e5c_*.py"))
    paths.append(repo / "semantic_pallet_planner/tests/unit/test_e5c_live_runner.py")
    return {path.name: file_sha256(path) for path in paths}


def prepare(repo):
    tasks, cards = load_inputs(repo)
    binding = {"kind": "EXPOSED_EXPLORATION", "commit": BASE, "sources": source_identity(repo), "slots": matrix(),
               "task_digests": {cid: digest(task) for cid, task in tasks.items()}, "pool_sha256": POOL_SHA,
               "snapshot_sha256": SNAPSHOT_SHA, "cards": len(cards), "model": MODEL, "endpoint": ENDPOINT,
               "credential_source": "existing project TypeSafe account file as in E3o",
               "capture_http_error_body": True, "redact_response_credentials": True, "max_retries": 0,
               "wire": "compact_ancestors_v1", "caps": {"first": FIRST_CAP, "batch": HARD_CAP, "joint_tokens": 32000},
               "calibration": {"version": calibration_v4.VERSION, "tau": TAU_EXP, "smoothing": .10,
                               "prior_min": .15, "prior_max": .65}}
    configs = {cid: configuration(task, digest(binding)) for cid, task in tasks.items()}
    for cfg in configs.values():
        need(cfg["model"] == MODEL and cfg["endpoint"] == ENDPOINT and cfg["api_key_env"] == "TYPESAFE_API_KEY"
             and cfg["max_retries"] == 0 and cfg["stability_monitor"]["enabled"], "E5C_PROTOCOL_CHANGED")
    binding["configs"] = configs
    return tasks, cards, binding

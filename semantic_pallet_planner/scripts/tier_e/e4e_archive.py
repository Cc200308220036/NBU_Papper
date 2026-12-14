"""Load only the planned Pool-2 M0 receipts and verify their raw response linkage."""
from dataclasses import dataclass, field
from math import isfinite

from semantic_pallet_planner.jev_select.contracts import digest
from semantic_pallet_planner.jev_select.selector import probability_sum_valid
from semantic_pallet_planner.jev_select.tier_e import COMPACT_ANCESTORS, file_sha256, render_wire_request

from e4e_data import OUTPUTS, read, require

M0 = "M0_F0_N"
MODEL = "jev-1.14.0"
ARCHIVES = {
    "E3I": ("20261210_E3I_POOL2_STEP_LIVE", "9d39acfd7ac49f20324af08d80e9731db3d5eff6932c39a4afe9a7404b08df21"),
    "E3K": ("20261211_E3K_M3V2_ABLATION_LIVE", "81e1f551fec9b18c7e0b4f4eb4bed92048e7452dd69035b13b24d5d10f75922a"),
    "E3M": ("20261211_E3M_M4_POOL2_CLOSED_LOOP_LIVE", "74807db742c2e6b2fb0b16c763f59226721a503da2d336c911bd6bb758a18336"),
    "E3O": ("20261211_E3O_M4_COMPACT_CLOSED_LOOP_LIVE", "41c8f2701863dba06dfb5a4926606cf4bdfa07ecac694b4eb1f2d806cdecb438"),
}
START_PLAN_SHA = "ab62a67cc776c5bf21b14d24a2932e7397925ea251c6aa0f1aff773c49384cde"


@dataclass(frozen=True)
class Binding:
    ordinal: int
    state: str
    pool: str
    mapping: str


@dataclass
class Receipt:
    archive: str
    slot: str
    cid: str
    repeat: int
    status: str
    binding: Binding | None = None
    prefix: dict = field(default_factory=dict)
    label: str | None = None
    candidate_id: str | None = None
    probabilities: dict = field(default_factory=dict)
    body: dict = field(default_factory=dict)
    response_sha: str | None = None
    response_json_digest: str | None = None

    def row(self):
        return {"archive": self.archive, "slot": self.slot, "cid": self.cid, "repeat": self.repeat,
                "status": self.status, "ordinal": self.binding.ordinal if self.binding else None,
                "state": self.binding.state if self.binding else None,
                "pool": self.binding.pool if self.binding else None,
                "mapping": self.binding.mapping if self.binding else None,
                "request_digest": digest(self.body) if self.body else None,
                "archived_http_response_sha256": self.response_sha,
                "archived_parsed_response_digest": self.response_json_digest}


def ordinal(decision_id):
    return int(decision_id.rsplit("_D", 1)[1])


def probability_valid(probs, label, criteria):
    return (probs.keys() == criteria.keys() and label in probs
            and all(type(p) in (int, float) and isfinite(p) and 0 <= p <= 1 for p in probs.values())
            and probability_sum_valid(probs, {"probability_tolerance": 1e-5,
                                             "probability_sum_validation": "strict_or_2dp_rounding_interval_v1"})
            and max(probs.values()) - probs[label] <= 1e-5)


def attach_raw(directory, receipt, expected_label, expected_candidate, expected_request=None):
    request = read(directory / "raw" / f"{receipt.slot}.request.json")
    response = read(directory / "raw" / f"{receipt.slot}.response.json")
    body, payload = request["request_body"], response["raw_response_json"]
    require(digest(body) == request["request_body_sha256"] == response["request_body_sha256"]
            and (expected_request is None or digest(body) == expected_request),
            f"Archived request differs: {receipt.slot}")
    raw_sha = response["raw_response_sha256"]
    require(isinstance(raw_sha, str) and len(raw_sha) == 64 and
            response["parse_status"] == "selected" and response["transport_status"] == "OK" and
            response["network_attempted"] is True and response["transport_origin"] == "jev" and
            response["http_status"] == 200 and payload["model"] == response["served_model"] == MODEL,
            f"Unverified archived response: {receipt.slot}")
    answer = payload["answers"]["next_action"]
    label, probabilities = answer["choice"], answer["probabilities"]
    require(body["model"] == MODEL and body["state"]["memories"] == [] and
            label == response["selected_display_id"] == expected_label and
            response["selected_candidate_id"] == expected_candidate and
            probabilities.get(label) == response["selected_probability"] and
            probability_valid(probabilities, label, body["questions"]["next_action"]["criteria"]),
            f"Archived argmax/pool validation failed: {receipt.slot}")
    receipt.label, receipt.candidate_id = label, expected_candidate
    receipt.probabilities, receipt.body = probabilities, body
    receipt.response_sha, receipt.response_json_digest = raw_sha, digest(payload)
    return receipt


def step_receipts(directory, source, data, starts, allowed):
    for slot in data["slots"]:
        cid = slot["task_id"].split("_")[-1]
        if slot["arm"] != M0 or cid not in allowed:
            continue
        start = starts[cid]
        binding = Binding(ordinal(start["decision_id"]), start["state_digest"], start["pool_digest"],
                          start["display_mapping_digest"])
        receipt = Receipt(source, slot["slot_id"], cid, slot["repeat"], slot["status"], binding)
        if slot["status"] == "selected":
            attach_raw(directory, receipt, slot["choice"], slot["candidate_id"])
            require(receipt.probabilities == slot["probabilities"], f"Archived vector differs: {receipt.slot}")
        yield receipt


def order_receipts(directory, source, data, start, cid):
    offset = ordinal(start["decision_id"])
    for order in data["orders"]:
        if order["arm"] != M0:
            continue
        if not order["executed"]:
            yield Receipt(source, f"{source}_R{order['repeat']:02d}__{M0}", cid, order["repeat"], order["termination"])
            continue
        prefix = {}
        for step in order["decisions"]:
            index = offset + ordinal(step["decision_id"])
            bound = Binding(index, step["state_digest"], step["pool_digest"], step["display_digest"])
            status = step.get("native_status") or step["route"]
            receipt = Receipt(source, step["decision_id"], cid, order["repeat"], status, bound, dict(prefix))
            if step.get("native_status") == "selected":
                attach_raw(directory, receipt, step["native_choice"], step["native_candidate_id"], step["request_digest"])
                if step["commit_action"] is not None:
                    prefix[index] = receipt
            yield receipt


def archives(repo, allowed):
    root = repo / OUTPUTS
    first = root / f"EXP_TIER_E_{ARCHIVES['E3I'][0]}" / "config.json"
    require(file_sha256(first) == START_PLAN_SHA, "E3i starting states changed")
    starts = {row["component_id"]: row for row in read(first)["plan"]["starts"].values()}
    require(set(starts) == {"00100555", "00101121", "00102102"} <= allowed, "Archive is outside Pool-2")
    rows = []
    for source, (name, sha) in ARCHIVES.items():
        directory = root / f"EXP_TIER_E_{name}"
        path = directory / "results.json"
        require(file_sha256(path) == sha, f"{source} results digest changed")
        data = read(path)
        if source in ("E3I", "E3K"):
            included = set(starts) if source == "E3I" else {"00100555"}
            rows.extend(step_receipts(directory, source, data, starts, included))
        else:
            rows.extend(order_receipts(directory, source, data, starts["00100555"], "00100555"))
    require(len({row.slot for row in rows}) == len(rows) == 34, "M0 archive denominator changed")
    return rows


def verify_binding(receipt, event):
    body = event["context"]["request_body"]
    view = render_wire_request(body, COMPACT_ANCESTORS) if receipt.archive == "E3O" else body
    # Historical prompts can differ. The input state and the label-to-action pool
    # are independently checked against both the archived wire and local binding.
    bound = receipt.binding
    require(event["route"] == "CHOICE_REQUIRED" and digest(event["before"]) == bound.state
            and event["bundle"]["selectable_digest"] == bound.pool
            and digest(event["context"]["display_mapping"]) == bound.mapping
            and event["context"]["display_mapping"][receipt.label]["candidate_id"] == receipt.candidate_id
            and view["state"] == receipt.body["state"]
            and view["questions"]["next_action"]["criteria"] == receipt.body["questions"]["next_action"]["criteria"],
            f"Archived public state, pool, or action mismatch: {receipt.slot}")

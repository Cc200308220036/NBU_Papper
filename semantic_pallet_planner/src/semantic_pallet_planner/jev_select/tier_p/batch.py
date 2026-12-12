"""Matrix, scoped authorization, batch pause and complete-denominator accounting."""
from pathlib import Path

from ..contracts import digest
from ..ledger import exclusive, read, write
from ..packaging_remote import RequestLedger
from ..tier_e import (
    RAW_BEDBPP_REL, build_bedbpp_packaging_task, decode_authorized_bedbpp_order, load_pool_manifest,
    pool1_isolation_guard,
)
from .manifest import POOL2_SHA, PROTOCOL, require
from .retrieval import Gate, load_cards
from .runner import DryTransport, NATURAL, TECHNICAL_FIRST, configuration, live_transport, record_exact, run_slot
from .wire import LOCAL, REMOTE


class PermitBudgetExhausted(RuntimeError):
    """Pause the batch before a send while keeping the slot resumable."""


class ScopedRequestLedger(RequestLedger):
    """Retain the manifest cap on disk and enforce the current permit per send."""

    def __init__(self, root, *, hard_cap, permit_cap):
        self.permit_cap = permit_cap
        super().__init__(root, max_sends=hard_cap)

    def _require_send_capacity(self):
        reserved = sum(row["send_started"] for row in self.data["requests"])
        if reserved >= self.permit_cap:
            raise PermitBudgetExhausted("TIER_P_PERMIT_BUDGET_EXHAUSTED")

    def admit_request(self, job_id, decision_id):
        self._require_send_capacity()

    def admit_send(self, row):
        self._require_send_capacity()


def matrix(entries):
    """Counterbalance remote ordering; deterministic arms occur once per order."""
    rows = []
    for index, entry in enumerate(entries):
        cid = entry["component_id"]
        order = [(arm, 1) for arm in LOCAL]
        for repeat in (1, 2, 3):
            shift = (index + repeat - 1) % len(REMOTE)
            order.extend((arm, repeat) for arm in REMOTE[shift:] + REMOTE[:shift])
        for arm, repeat in order:
            rows.append({"id": f"TP_{cid}__{arm}__R{repeat:02}", "component": cid, "arm": arm, "repeat": repeat,
                         "band": entry["band"], "cohort": entry["cohort"], "planned_items": entry["items"]})
    return rows


def authorize(manifest, permit, *, first_order):
    require(permit is not None and permit.get("phase") == "P2" and permit.get("owner_approval_ref")
            and permit.get("manifest_digest") == digest(manifest) and manifest.get("protocol") == PROTOCOL,
            "TIER_P_P2_AUTHORIZATION_REQUIRED")
    cap = permit.get("max_sends")
    hard = manifest["budget"]["Full-12"]["hard_cap"]
    require(type(cap) is int and 0 < cap <= hard and permit.get("max_retries") == 0, "TIER_P_INVALID_AUTHORIZED_CAP")
    require(permit.get("release") in {"FIRST_ORDER_ONLY", "FULL_RELEASE"}
            and (first_order or permit["release"] == "FULL_RELEASE"), "TIER_P_ORDER_RELEASE_REQUIRED")
    if permit["release"] == "FIRST_ORDER_ONLY":
        require(cap <= manifest["first_order"]["hard_cap"], "TIER_P_INVALID_AUTHORIZED_CAP")
    return cap


def source_tags(entry):
    keys = set(entry["component_member_raw_keys"])
    return keys | {f"SG_{key}" for key in keys} | {f"BEDBPP_COMPONENT_{entry['component_id']}"}


def development_entries(repo):
    manifest, entries = load_pool_manifest(repo, expected_sha256=POOL2_SHA)
    require(len(entries) == 12, "TIER_P_DEV_DENOMINATOR_CHANGED")
    return manifest, entries


def materialize(repo, entry, allowed, *, formal):
    order = decode_authorized_bedbpp_order(repo / RAW_BEDBPP_REL, entry, allowed_keys=allowed)
    require(len(order["item_sequence"]) == entry["items"], "TIER_P_MATERIALIZED_ITEMS_CHANGED")
    prefix, partition = ("TIER_P_", "test") if formal else ("E3H_DEV_", "dev")
    return build_bedbpp_packaging_task(repo, entry, order, task_prefix=prefix, partition=partition)


def dry_order(repo, cid=None):
    manifest, entries = development_entries(repo)
    cid = next(iter(entries)) if cid is None else cid
    require(cid in entries, "TIER_P_DRY_RUN_DEVELOPMENT_ONLY")
    entry = entries[cid]
    count = entry["items"]
    bounds = next(band["band"] for band in manifest["bands"] if band["band"][0] <= count <= band["band"][1])
    return manifest, entry | {"cohort": "Pool-2", "band": bounds}, set(entries)


def batch_rows(root, slots):
    rows = []
    for slot in slots:
        path = root / slot["id"] / "outcome.json"
        if path.is_file():
            observed = read(path)
            require(all(observed[key] == value for key, value in slot.items()), "TIER_P_OUTCOME_SLOT_MISMATCH")
            rows.append(observed)
        else:
            rows.append(slot | {"termination": "NOT_RUN"})
    return rows


def first_gate(rows, first, *, live=False):
    selected = [row for row in rows if row["component"] == first]
    return len(selected) == 14 and all(
        row["termination"] in TECHNICAL_FIRST
        and (not live or row["arm"] in LOCAL or bool(row.get("observed_input_tokens")))
        for row in selected
    )


def _run_batch(root, slots, make_task, identity, gate, *, live, ledger, first_order, max_new_slots):
    first = slots[0]["component"]
    existing = batch_rows(root, slots)
    remaining = max_new_slots
    materialized = {}
    pause = {}
    for slot, previous in zip(slots, existing):
        if previous["termination"] not in NATURAL | {"NOT_RUN"}:
            break
        if previous["termination"] != "NOT_RUN":
            continue
        if slot["component"] != first and (first_order or not first_gate(batch_rows(root, slots), first, live=live)):
            break
        if remaining == 0:
            break
        cid = slot["component"]
        if cid not in materialized:
            materialized[cid] = make_task(cid)
        task, tags = materialized[cid]
        transport = None
        if slot["arm"] in REMOTE:
            transport = live_transport(configuration(task, identity)) if live else DryTransport()
        try:
            row = run_slot(root / slot["id"], slot, task, identity, gate, tags, ledger, transport)
        except PermitBudgetExhausted as exc:
            pause = {"pause_reason": str(exc), "paused_slot": slot["id"]}
            break
        if row["termination"] not in NATURAL:
            break
        if remaining is not None:
            remaining -= 1
    rows = batch_rows(root, slots)
    stats = ledger.statistics()
    return {"rows": rows, "planned_slots": len(slots), "first_order": first,
            "first_order_gate_passed": first_gate(rows, first, live=live), "requests": {k: stats[k] for k in (
                "send_reservations", "model_calls", "unknown_sends", "failed_requests",
            )}, **pause}


def run_development(repo: Path, root: Path, *, component=None, max_new_slots=None):
    """Exclusive P1 dry-run entry. Raw lookup allowlist comes only from hashed Pool 2."""
    with pool1_isolation_guard(allow_raw=True) as guards:
        manifest, entry, allowed = dry_order(repo, component)
        gate = Gate(load_cards(repo))
        root.mkdir(parents=True, exist_ok=True)
        identity = digest(manifest)
        slots = matrix([entry])
        with exclusive(root):
            record_exact(root / "batch.json", {"kind": "P1_DRY_RUN", "identity": identity, "slots": slots,
                                               "gate_digest": digest(gate.cards)})
            ledger = RequestLedger(root / "requests", max_sends=12 * entry["items"])
            report = _run_batch(root, slots, lambda _: (materialize(repo, entry, allowed, formal=False), source_tags(entry)),
                                identity, gate, live=False, ledger=ledger, first_order=True,
                                max_new_slots=max_new_slots)
        return report | {"isolation": dict(guards)}


def run_formal(repo, root, manifest, permit, *, gate_first_order=True, max_new_slots=None):
    """Explicit P2-only execution entry. The authorization is checked before raw access."""
    permit_cap = authorize(manifest, permit, first_order=gate_first_order)
    hard_cap = manifest["budget"]["Full-12"]["hard_cap"]
    entries = {row["component_id"]: row for row in manifest["orders"]}
    require(len(entries) == 12, "TIER_P_FORMAL_DENOMINATOR_CHANGED")
    slots, identity, gate = matrix(manifest["orders"]), digest(manifest), Gate(load_cards(repo))
    require(permit.get("gate_digest") == digest(gate.cards), "TIER_P_AUTHORIZED_GATE_CHANGED")
    stage = {"identity": identity, "slots": slots, "hard_cap": hard_cap, "gate_digest": digest(gate.cards),
             "kind": "P2_FORMAL"}
    root.mkdir(parents=True, exist_ok=True)

    def make_task(cid):
        entry = entries[cid]
        return materialize(repo, entry, {cid}, formal=True), source_tags(entry)

    with exclusive(root):
        record_exact(root / "batch.json", stage)
        ledger = ScopedRequestLedger(root / "requests", hard_cap=hard_cap, permit_cap=permit_cap)
        write(root / "current_permit.json", {key: permit[key] for key in (
            "phase", "manifest_digest", "max_sends", "max_retries", "owner_approval_ref", "gate_digest", "release",
        )})
        result = _run_batch(root, slots, make_task, identity, gate, live=True, ledger=ledger,
                            first_order=gate_first_order, max_new_slots=max_new_slots)
        from .analysis import analyze
        write(root / "metrics.json", result | {"analysis": analyze(result["rows"])})
        return result

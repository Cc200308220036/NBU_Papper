"""Cross-check the finished C1 run from its immutable checkpoints and request journals."""
import base64
from collections import Counter
from decimal import Decimal
import fcntl
import hashlib
import io
import json
import math
from pathlib import Path
import socket
import subprocess
import zipfile
import zlib

REPO = Path("/home/cyw/NBU_Papper")
ROOT = Path("semantic_pallet_planner/outputs/JEV_JM_C1_FIRST_PAIR_FORMAL_RUN")
PYTHON = "/home/cyw/anaconda3/bin/python3"
ENV = {"PATH": "/usr/bin:/bin", "LC_ALL": "C.UTF-8", "PYTHONDONTWRITEBYTECODE": "1",
       "PYTHONPATH": "semantic_pallet_planner/src"}
SLOTS = ("A_R1", "B_R1", "B_R2", "A_R2")
SCHEDULE_SHA = "f1ea746a9d05235c4e805f97645162b1976dd4d83ff12eade1dee3553faaf44d"
SCHEDULE_DIGEST = "4cabe7ab50361b6c8d3a4758640510a2d53f8a96c69a1c3c1bb5813a005254c9"
AUTH_SHA = "68d902768f8cfbe3a0381b9dae077218919bb20cdede036f93b52ac2cc2b2be7"


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode()


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def digest(value):
    return sha(encode(value))


def read(path):
    return json.loads(path.read_bytes())


def sealed(value):
    assert value["record_digest"] == digest({k: v for k, v in value.items() if k != "record_digest"})
    return value


def journal(path, owner, kind):
    head = read(path / "head.json")
    previous = owner
    records = sorted(p for p in path.glob("*.json") if p.name != "head.json")
    assert len(records) == head["sequence"] + 1
    for index, p in enumerate(records):
        row = sealed(read(p))
        assert p.name == f"{index:06d}.json" and row["kind"] == kind
        assert row["sequence"] == index and row["owner"] == owner and row["previous_digest"] == previous
        previous = digest(row)
    assert head["digest"] == previous
    return row["payload"], head


def total(items, sizes):
    return {"items": len(items), "mass_kg": sum(x["mass_kg"] for x in items),
            "volume_mm3": sum(math.prod(sizes(x)) for x in items)}


def check_requests(rows, recorded, ex, cost, events, svc):
    assert len(rows) == len(cost["request_samples"])
    decisions = set()
    amount = Decimal(0)
    tokens = Counter()
    decision_events = {e["decision_id"]: e for e in events if e.get("decision_id") is not None}
    output = []
    first = ex["first_decision_id"]
    for row, sample in zip(rows, cost["request_samples"], strict=True):
        did = row["decision_id"]
        assert did not in decisions and did != first and did.startswith(ex["job_id"] + "_D")
        assert row["job_id"] == ex["job_id"] and row["model"] == svc["runtime_config"]["model"]
        assert row["origin"] == "jev" and row["state"] == "SELECTION_SAVED" and row["send_started"]
        states = [p["state"] for p in row["history"]]
        assert states[0] == "INTENT" and states[-1] == "SELECTION_SAVED" and states.count("SENDING") == 1
        decisions.add(did)
        saved_transport = row["transport"]
        assert saved_transport["network_attempted"] is True and saved_transport["status"] == "OK"
        assert 200 <= saved_transport["http_status"] < 300
        reply = base64.b64decode(saved_transport["raw_body_b64"], validate=True)
        assert sha(reply) == saved_transport["raw_sha256"] and digest(saved_transport) == row["transport_digest"]
        response = json.loads(reply)
        assert response["model"] == svc["runtime_config"]["model"]
        assert row["selection"] == decision_events[did]["selection"]
        usage = response.get("usage")
        timing = sealed(read(recorded / f"{did}.json"))
        assert timing["outcome_digest"] == row["transport_digest"] and timing["duration_s"] == sample["total_request_s"]
        if usage is not None:
            assert usage == sample["usage"] and set(usage) == {"input_tokens", "output_tokens"}
            tokens.update(usage)
            rate = svc["pricing_usd_per_million_tokens"]
            amount += (Decimal(rate["input"]) * usage["input_tokens"]
                       + Decimal(rate["output"]) * usage["output_tokens"]) / 1000000
            assert sample["list_price_estimate_usd"] != "UNKNOWN"
        else:
            amount = None
            assert sample["list_price_estimate_usd"] == "UNKNOWN"
        output.append({"decision_id": did, "attempt_id": row["attempt_id"], "network_attempted": True,
                       "http_status": saved_transport["http_status"], "raw_response_sha256": sha(reply),
                       "transport_digest": row["transport_digest"], "usage": usage or "UNKNOWN",
                       "total_request_s": timing["duration_s"], "request_states": states})
    assert len(decisions) == slot_counts(cost)
    return output, dict(tokens), str(amount) if amount is not None else "UNKNOWN"


def slot_counts(cost):
    values = {cost[k] for k in ("real_calls", "send_quota_used", "confirmed_network_attempts")}
    assert len(values) == 1
    count = values.pop()
    assert 0 <= count <= 14
    assert all(cost[k] == 0 for k in ("unknown_send_count", "unconfirmed_send_count", "failed_requests"))
    return count


def check_slot(ex, row, order, service):
    slot = ex["slot"]
    place = ROOT / "slots" / slot
    assert row["slot"] == slot and row["status"] == "TERMINATED"
    cp, head = journal(place / "checkpoints", digest(ex), "checkpoint")
    anchor = read(place / "ledger/binding.json")
    requests, req_head = journal(place / "ledger/requests", digest(anchor), "request")
    requests = sealed(requests)["requests"]
    start = sealed(read(place / "start.json"))
    end = sealed(read(place / "end.json"))
    episode = read(place / "episode.json")
    assert episode["checkpoint"] == cp and episode["final_state"] == cp["state"]
    assert cp["phase"] == "TERMINATED" and row["reason"] == cp["reason"]
    assert end["outcome_digest"] == row["checkpoint_digest"] == digest(cp)
    assert row["requests_digest"] == digest(requests)
    prefix = ex["material"]["retained"]["state"]["placed_items"]
    placed = cp["state"]["placed_items"]
    preserved = lambda item: (item["item_id"], item["pose"], item["oriented_size_mm"], item["mass_kg"])
    assert [preserved(item) for item in prefix] == [preserved(item) for item in placed[:3]]
    assert [item["item_id"] for item in prefix] == ["item_02", "item_04", "item_03"]
    assert len({item["item_id"] for item in placed}) == len(placed)
    events = cp["events"] + ([cp["pending_event"]] if cp["pending_event"] else [])
    commits = [e for e in events if e["event"] == "PLACE"]
    assert len(commits) == row["new_commits"] == len(placed) - 3
    assert all(e["monitor"]["status"] == "STABLE" for e in commits)
    first = events[0]
    fixed = ex["material"]["first_step"]
    assert first["decision_id"] == ex["first_decision_id"]
    assert first["selection"]["source"] == "FORCED_FROM_FROZEN_POOL"
    assert first["selection"]["model_call_count"] == 0
    assert first["selection"]["selected_display_id"] == fixed["selected_display_id"]
    assert first["selection"]["selected_candidate_id"] == fixed["candidate"]["candidate_id"]
    states = Counter(e["monitor"]["status"] for e in events if e.get("monitor"))
    diag = row["diagnostics"]
    assert diag["monitor_statuses"] == {key: states[key] for key in diag["monitor_statuses"]}
    assert diag["new_stable_commits"] == len(commits) and diag["inherited_stable_evidenced"]
    if cp["reason"] == "PREDICTED_STATIC_INSTABILITY":
        failed = [event for event in events if (event.get("monitor") or {}).get("status") == "UNSTABLE"]
        assert len(failed) == 1 and failed[0] == events[-1] and failed[0]["event"] != "PLACE"
        assert failed[0]["before"]["placed_items"] == placed
    totals = total(placed, lambda item: item["oriented_size_mm"])
    for key in totals:
        assert math.isclose(totals[key], diag["loading"]["placed_"+key], rel_tol=0, abs_tol=1e-9)
    volume_ratio = totals["volume_mm3"] / order["volume_mm3"]
    assert math.isclose(volume_ratio, diag["loading"]["placed_volume_ratio"], rel_tol=0, abs_tol=1e-12)
    height = max(item["pose"]["z_base_mm"] + item["oriented_size_mm"][2] for item in placed)
    assert height == diag["actual_height_mm"]
    container = cp["state"]["container"]
    area = container["length_mm"] * container["width_mm"]
    assert diag["fixed_container_utilization"] == totals["volume_mm3"]/(area*container["max_height_mm"])
    assert diag["envelope_utilization"] == totals["volume_mm3"]/(area*height)
    stable_complete = cp["reason"] == "ALL_ITEMS_PLACED" and len(placed) == order["items"]
    assert stable_complete is row["stable_complete"]
    logs, tokens, price = check_requests(requests, place / "ledger/timings", ex, row["cost"], events, service)
    if price != "UNKNOWN":
        assert math.isclose(float(price), row["cost"]["list_price_estimate_usd"], rel_tol=0, abs_tol=1e-12)
        assert tokens == row["cost"]["usage"]
    assert row["cost"]["actual_cost_usd"] == "UNKNOWN"
    return {"slot": slot, "reason": cp["reason"], "started_at": start["observed_at"], "ended_at": end["observed_at"],
            "wall_seconds": end["duration_s"], "checkpoint_head": head, "request_head": req_head,
            "first_candidate": first["selection"]["selected_display_id"], "first_decision": first["decision_id"],
            "first_monitor": first["monitor"]["status"], "monitor_statuses": dict(states),
            "placed": totals, "volume_ratio": volume_ratio, "height_mm": height,
            "placed_item_ids": [item["item_id"] for item in placed], "new_stable_commits": len(commits),
            "stable_complete": stable_complete, "requests": logs, "tokens": tokens, "list_price_estimate_usd": price}


def main():
    assert socket.gethostname() == "cyw-R7000P" and Path.cwd() == REPO
    with (ROOT/".writer.lock").open("rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        file = ROOT / "schedule.json"
        assert sha(file.read_bytes()) == SCHEDULE_SHA
        s = sealed(read(file))
        assert digest(s) == SCHEDULE_DIGEST
        launch = sealed(read(ROOT / "launch.json"))
        assert launch["schedule_digest"] == SCHEDULE_DIGEST and launch["authorization_sha256"] == AUTH_SHA
        auth = sealed(launch["authorization"])
        assert sha(encode(auth) + b"\n") == AUTH_SHA
        assert len(auth["permits"]) == 4 and auth["max_sends"] == 56
        assert [(p["slot"], p["max_sends"], p["forced_sends"]) for p in auth["permits"]] == [
            (slot, 14, 0) for slot in SLOTS]
        for name in ("stop.json", "stop_digest.json", "cancellation.json"):
            assert not (ROOT / name).exists()
        run = subprocess.run([PYTHON, "-m", "semantic_pallet_planner.jev_select.packaging_c1_live",
                              "metrics", str(ROOT)], cwd=REPO, env=ENV, capture_output=True, check=True, timeout=120)
        assert run.stderr == b""
        metrics = json.loads(run.stdout)
        assert metrics["schedule_digest"] == SCHEDULE_DIGEST and metrics["launch_digest"] == digest(launch)
        assert metrics["batch_status"] == "COMPLETE" and metrics["execution_admission"] == "AUTHORIZED_LAUNCH"
        assert metrics["planned_slots"] == 4 and metrics["planned_pairs"] == 2
        order = total(s["executions"][0]["task"]["items"], lambda item: item["dimensions_mm"].values())
        assert order == metrics["whole_order"] and order["items"] == 18
        service = s["identity"]["service"]
        slots = [check_slot(ex, row, order, service) for ex, row in zip(s["executions"], metrics["slots"], strict=True)]
        assert tuple(row["slot"] for row in slots) == SLOTS
        for previous, current in zip(slots, slots[1:]):
            assert previous["ended_at"] <= current["started_at"]
        requests = sum(len(slot["requests"]) for slot in slots)
        assert requests == metrics["send_quota_used"] == metrics["real_calls"] == metrics["confirmed_network_attempts"]
        assert requests <= metrics["real_calls_authorized"] == 56
        assert all(metrics[k] == 0 for k in ("failed_requests", "unknown_send_count", "unconfirmed_send_count"))
        assert all(p["valid"] for p in metrics["pairs"]) and metrics["valid_pairs"] == 2
        for a, b, pair in ((slots[0], slots[1], metrics["pairs"][0]), (slots[3], slots[2], metrics["pairs"][1])):
            stable_delta = int(b["stable_complete"]) - int(a["stable_complete"])
            volume_delta = b["volume_ratio"] - a["volume_ratio"]
            sign = stable_delta or (1 if volume_delta > 1e-9 else -1 if volume_delta < -1e-9 else 0)
            assert pair["slots"] == [a["slot"], b["slot"]]
            assert pair["delta_b_minus_a"]["stable_complete"] == stable_delta
            assert pair["delta_b_minus_a"]["placed_volume_ratio"] == volume_delta
            assert pair["outcome"] == {1: "SUPPORTS_B", -1: "REVERSE", 0: "NEUTRAL"}[sign]
        prices = [slot["list_price_estimate_usd"] for slot in slots]
        assert metrics["actual_cost_usd"] == "UNKNOWN"
        if "UNKNOWN" in prices:
            assert metrics["list_price_estimate_usd"] == "UNKNOWN"
        else:
            assert math.isclose(float(sum(map(Decimal, prices))), metrics["list_price_estimate_usd"],
                                rel_tol=0, abs_tol=1e-12)
        assert metrics["formal_metrics"] == "PRODUCTION_LEDGER" and metrics["GP6"] == "PAUSED"
        git_head = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
        result = {
            "metrics.stdout.json": run.stdout.decode("utf-8"),
            "independent_readback.json": {"host": socket.gethostname(), "git_head": git_head,
                "root": str(REPO / ROOT), "interpreter": PYTHON,
                "schedule_file_sha256": SCHEDULE_SHA, "schedule_digest": digest(s),
                "authorization_sha256": AUTH_SHA, "launch_digest": digest(launch),
                "no_stop_or_cancel": True, "read_lock_acquired": True, "metrics_exit_code": run.returncode,
                "whole_order": order, "slots": slots, "confirmed_network_attempts": requests,
                "body_contents_exported": False, "qa_real_calls": 0},
        }
    receipt_file = REPO.parent / (
        ".local/state/nbu-papper/JEV_JM_C1_FIRST_PAIR_FORMAL_RUN/"
        "first-launch-r22216z7/JEV_C1_first_launch_QA.zip"
    )
    zip_bytes = receipt_file.read_bytes()
    zip_sha = "f97ddddefad76723a1637817926c0b33046df9af4824eb53133dd10b1aa640a6"
    assert sha(zip_bytes) == zip_sha
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as receipt:
        selected = ("run.stdout.json", "operator_execution.json", "ledger_readback.json")
        assert set(receipt.namelist()) == set(selected) | {
            "run.stderr.txt", "metrics.stdout.json", "metrics.stderr.txt"}
        assert receipt.read("metrics.stdout.json") == run.stdout
        assert receipt.read("run.stderr.txt") == receipt.read("metrics.stderr.txt") == b""
        result["independent_readback.json"]["developer_receipt"] = {
            "original_zip": str(receipt_file), "sha256": zip_sha,
            "members_sha256": {name: sha(receipt.read(name)) for name in receipt.namelist()},
            "metrics_stdout_byte_identical": True,
        }
        for name in selected:
            result["developer_" + name] = receipt.read(name).decode("utf-8")
    raw = encode(result)
    payload = base64.b64encode(zlib.compress(raw, 9)).decode()
    print("NBU_C1_RESULT_SHA256:" + sha(raw))
    for n, i in enumerate(range(0, len(payload), 57)):
        print(f"NBU_C1_RESULT_PART:{n:03d}:{payload[i:i+57]}")
    print(f"NBU_C1_RESULT_END:{len(payload)}")


if __name__ == "__main__":
    main()

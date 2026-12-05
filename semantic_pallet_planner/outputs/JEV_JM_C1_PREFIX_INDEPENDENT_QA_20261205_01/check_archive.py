"""Audit saved C1 evidence from the repository root using only the standard library."""
import argparse
from collections import Counter
from copy import deepcopy
from decimal import Decimal
import hashlib
from itertools import combinations, zip_longest
import json
import subprocess
import tarfile
from pathlib import Path

OUT = Path("semantic_pallet_planner/outputs")
C1 = OUT / "JEV_JM1_C1_REAL_BASELINES_20261112_01"
B2 = OUT / "JEV_JM1_B2_FREEZE_CLOSURE_20261112_01"
SUP = OUT / "JEV_JM_C1_SAVED_FIT_SUPPLEMENT_20261205_01"
START = OUT / "JEV_JM_C1_PREFIX_STARTUP_VALIDATION_20261205_01"
QA = OUT / "JEV_JM_C1_SAVED_FIT_SUPPLEMENT_QA_20261205_01"
REG = Path("semantic_pallet_planner/src/semantic_pallet_planner/jev_select/configs/jm_c1_first_pair_registration_v1.json")
KEYS = ("baseline", "decision", "decision_id")


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def obj_hash(value):
    return sha(json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                          allow_nan=False).encode())


def verified(path, expected=None):
    raw = Path(path).read_bytes()
    if expected is not None:
        assert sha(raw) == expected, path
    return raw


def read(path, expected=None, *, exact=False):
    return json.loads(verified(path, expected), parse_float=Decimal if exact else float)


def pointer(value, location):
    for key in location.split("/")[1:]:
        value = value[int(key)] if isinstance(value, list) else value[key]
    return value


def reference(ref, *, exact=False):
    return pointer(read(ref["path"], ref["sha256"], exact=exact), ref.get("pointer", ""))


def identity(row):
    return tuple(row[k] for k in KEYS)


def check_seal(value, field="record_digest"):
    assert obj_hash({k: v for k, v in value.items() if k != field}) == value[field]


def enrollment(freeze, archived):
    rev = read(OUT / "JEV_JM_REV1_FS_ENGINEERING_20261116_01/saved_input_inventory.json")
    d0 = read(OUT / "JEV_JM_DESC_D0_20261116_01/diagnostic_summary.json")
    d0_ids = {row["point_id"] for row in d0["states"]}
    points = {p["point_id"]: (p["state"]["sha256"], p["pool"]["sha256"])
              for p in rev["points"] if p["point_id"] in d0_ids}
    fork = {p["point_id"]: p["decision_id"] for p in read(C1 / "fork_plan.json")["points"]}
    old = {fork[p]: (p, *hashes) for p, hashes in points.items()}
    registered, excluded, matched = {}, [], set()
    for baseline in (2, 3, 5, 6):
        root = C1 / f"public/baseline_{baseline}"
        index = root / "index.json"
        entries = read(index, archived[str(index)])["decisions"]
        for row in entries:
            did = row["decision_id"]
            key = (baseline, int(did.rsplit("_D", 1)[1]), did)
            if row["status"] != "PUBLIC_SAVED":
                assert row["status"] == "NO_SAVED_VALID_SELECTION"
                excluded.append((*key, row["status"]))
                continue
            path = root / row["public_ref"]["path"]
            public = read(path, archived[str(path)])
            assert archived[str(path)] == row["public_ref"]["sha256"]
            assert (public["decision_id"], public["decision_ordinal"]) == (did, key[1])
            refs = [public[f"{part}_ref"] for part in ("prefix", "pool")]
            state, pool = [read(root / ref["path"], ref["sha256"], exact=True) for ref in refs]
            for ref in refs:
                assert archived[str(root / ref["path"])] == ref["sha256"]
            hashes = tuple(ref["sha256"] for ref in refs)
            assert len(pool) == row["candidate_count"] == len({x["candidate_id"] for x in pool})
            if did in old:
                name, *d0_hashes = old[did]
                assert tuple(d0_hashes) == hashes
                excluded.append((*key, name))
            else:
                assert hashes not in set(points.values()) | matched and key not in registered
                matched.add(hashes)
                registered[key] = (state, pool, public, hashes)
    assert sorted(registered) == [identity(x) for x in freeze["registered"]]
    assert sorted(x[:3] for x in excluded) == [identity(x) for x in freeze["excluded"]]
    assert not freeze["duplicate_identities"] and not freeze["gaps"]
    return registered, excluded


def classify(a, b):
    if a["pose"]["z_base_mm"] != 0 or b["pose"]["z_base_mm"] != 0:
        return "OUT_OF_SCOPE_NONFLOOR"
    if a["pick_item_id"] != b["pick_item_id"]:
        return "OUT_OF_SCOPE_CROSS_BOX"
    if a["pose"]["yaw_deg"] != b["pose"]["yaw_deg"]:
        return "OUT_OF_SCOPE_YAW"
    assert a["oriented_size_mm"] == b["oriented_size_mm"]
    if a["pose"] == b["pose"]:
        return "DUPLICATE_EXACT_ACTION"
    return "ELIGIBLE_FS_PAIR"


def saved_fit(row, state, action, descriptors):
    if row["status"] != "VALUE":
        return None, None
    remaining = {item["item_id"]: item["size_mm"][2] for item in state["buffer"]
                 if item["item_id"] != action["pick_item_id"]}
    assert sorted(remaining) == sorted(member["item_id"] for member in row["members"])
    fit, areas = set(), {}
    for member in row["members"]:
        assert [x["yaw_deg"] for x in member["orientations"]] == [0, 90]
        item = member["item_id"]
        for variant in member["orientations"]:
            if variant["descriptor_key"] is not None:
                desc = descriptors[variant["descriptor_key"]]
                height = Decimal(desc["height_mm"])
                area = Decimal(desc["maximum_area_mm2"])
                assert height == remaining[item] and action["candidate_id"] in desc["action_ids"]
                assert areas.setdefault(height, area) == area
            assert (variant["witness"] is not None) == variant["fits"]
            if variant["fits"]:
                fit.add(item)
    assert sorted(fit) == row["fit_ids"]
    return fit, areas


def recount(registered, freeze, scope, summary, states):
    assert list(sorted(registered)) == [identity(x) for x in summary]
    assert [identity(x) for x in scope] == [identity(x) for x in summary] == [identity(x) for x in states]
    strict, by_base, classes, fits, areas, status = [], {}, Counter(), Counter(), Counter(), Counter()
    for frozen, ready, row, saved in zip(freeze, scope, summary, states):
        key = identity(row)
        state, original, _, hashes = registered[key]
        pool = {candidate["candidate_id"]: candidate for candidate in original}
        assert all(x["candidate_ids"] == sorted(pool) for x in (frozen, ready, row, saved))
        assert all((x["prefix"]["sha256"], x["pool"]["sha256"]) == hashes for x in (frozen, ready, row, saved))
        data = reference(row["input"])
        assert row["input"] == ready["input"]
        assert data["provenance"] == {"state_sha256": hashes[0], "pool_sha256": hashes[1]}
        assert set(data["state"]) == {"container", "buffer", "placed_objects"}
        container = ("length_mm", "width_mm", "max_height_mm")
        assert {k: Decimal(v) for k, v in data["state"]["container"].items()} == {
            k: state["container"][k] for k in container}
        for section in ("buffer", "placed_objects"):
            for original_item, projected in zip_longest(state[section], data["state"][section]):
                expected = {"item_id": original_item["item_id"], "size_mm": original_item["size_mm"]}
                if section == "placed_objects":
                    expected.update(pose=original_item["pose"], oriented_size_mm=original_item["oriented_size_mm"])
                exact = {k: list(map(Decimal, v)) if isinstance(v, list)
                         else {name: Decimal(n) for name, n in v.items()} if isinstance(v, dict)
                         else v for k, v in projected.items()}
                assert exact == expected
        for actual, projected in zip_longest(original, data["pool"]):
            assert set(projected) == {"candidate_id", "pick_item_id", "pose", "oriented_size_mm"}
            assert actual["candidate_id"] == projected["candidate_id"]
            assert actual["pick_item_id"] == projected["pick_item_id"]
            assert actual["oriented_size_mm"] == list(map(Decimal, projected["oriented_size_mm"]))
            assert actual["pose"] == {k: Decimal(v) for k, v in projected["pose"].items()}
        result = reference(row["result"])["semantic"]
        assert result["descriptor_scope"]["mode"] == "FULL_POOL"
        assert result["input_sha256"] == row["input"]["sha256"]
        assert result["semantic_digest"] == obj_hash({k: v for k, v in result.items()
                                                     if k not in {"semantic_digest", "input_sha256", "cost"}})
        descriptors = {x["key"]: x for x in result["descriptors"]}
        assert len(descriptors) == len(result["descriptors"])
        action_rows = result["actions"]
        result_ids = [a["candidate_id"] for a in action_rows]
        assert result_ids == sorted(pool)
        fit_data = {x["candidate_id"]: saved_fit(x, state, pool[x["candidate_id"]], descriptors)
                    for x in action_rows}
        assert result["status"] == row["geometry_result"]
        if result["status"] == "NOT_APPLICABLE":
            assert result["reason"] == "NO_FLOOR_ACTIONS"
        status[result["status"]] += 1
        raw = verified(row["pairs"]["path"], row["pairs"]["sha256"])
        totals = by_base.setdefault(key[0], Counter())
        totals.update(states=1, actions=len(pool), pairs=len(raw.splitlines()))
        local_classes, local_fits, local_areas = Counter(), Counter(), Counter()
        for n, ((a, b), line) in enumerate(zip_longest(combinations(sorted(pool), 2), raw.splitlines()), 1):
            pair = json.loads(line)
            kind = classify(pool[a], pool[b])
            assert (pair["A"], pair["B"], pair["classification"]) == (a, b, kind)
            assert [pointer(data, loc)["candidate_id"] for loc in pair["input_pointers"]] == [a, b]
            assert [pointer({"semantic": result}, loc)["candidate_id"] for loc in pair["result_pointers"]] == [a, b]
            local_classes[kind] += 1
            if kind != "ELIGIBLE_FS_PAIR":
                assert pair["fit_relation"] is None and pair["area_status"] == "NOT_APPLICABLE"
                assert pair["A_fit_ids"] is None and pair["B_fit_ids"] is None
                continue
            fa, aa = fit_data[a]
            fb, ab = fit_data[b]
            relation = ("UNKNOWN" if fa is None or fb is None else "A_STRICT_SUPERSET" if fa > fb
                        else "B_STRICT_SUPERSET" if fb > fa else "NO_DIRECTION" if fa == fb else "TRADEOFF")
            assert pair["fit_relation"] == relation
            assert pair["A_fit_ids"] == (sorted(fa) if fa is not None else None)
            assert pair["B_fit_ids"] == (sorted(fb) if fb is not None else None)
            local_fits[relation] += 1
            if relation in ("A_STRICT_SUPERSET", "B_STRICT_SUPERSET"):
                strict.append((key, pair, n, row["pairs"], saved["target"], saved["original_order"]))
            if relation == "NO_DIRECTION":
                assert aa.keys() == ab.keys()
                area_status = "EQUAL_FIT_AREA_EQUAL" if aa == ab else "EQUAL_FIT_AREA_DIFF"
                assert area_status == pair["area_status"]
                assert sorted(aa) == [Decimal(x["height_mm"]) for x in pair["area_vector"]]
                for area_record in pair["area_vector"]:
                    height = Decimal(area_record["height_mm"])
                    assert area_record["status"] == "VALUE"
                    assert (aa[height], ab[height], ab[height] - aa[height]) == tuple(
                        Decimal(area_record[k]) for k in ("A_mm2", "B_mm2", "delta_B_minus_A_mm2"))
                    for cid, ref, area in zip((a, b), area_record["descriptor_keys"], (aa[height], ab[height])):
                        descriptor = descriptors[ref]
                        assert cid in descriptor["action_ids"] and Decimal(descriptor["height_mm"]) == height
                        assert Decimal(descriptor["maximum_area_mm2"]) == area
                local_areas[area_status] += 1
        assert local_classes == ready["preflight_classification"] == row["classifications"]
        assert local_fits == row["eligible_fit_relations"] and local_areas == row["equal_fit_areas"]
        assert sum(local_classes.values()) == len(raw.splitlines()) == row["theoretical_pairs"] == row["pairs_written"]
        assert row["unidentified_pair_slots"] == 0
        eligible = local_classes["ELIGIBLE_FS_PAIR"]
        totals.update(eligible_states=int(eligible > 0), eligible=eligible, equal=local_fits["NO_DIRECTION"],
                      strict=local_fits["A_STRICT_SUPERSET"] + local_fits["B_STRICT_SUPERSET"])
        classes.update(local_classes)
        fits.update(local_fits)
        areas.update(local_areas)
    classes.update({"UNKNOWN": 0, "DUPLICATE_EXACT_ACTION": 0})
    fits.update({"UNKNOWN": 0, "TRADEOFF": 0})
    areas.update({"UNKNOWN": 0})
    return strict, dict(by_baseline=by_base, classes=classes, fit=fits, areas=areas, geometry_status=status)


def verify_strict(strict, delivered, registered):
    for actual, archived in zip_longest(strict, delivered):
        key, pair, n, file, target, source = actual
        assert identity(archived) == key and archived["original_order"] == source
        assert archived["target"] == target and archived["pair_record"] == dict(file, line=n)
        original = {a["candidate_id"]: a for a in registered[key][1]}
        for role, ref, projected in zip(("A", "B"), archived["original_actions"], archived["projected_actions"]):
            member = reference(ref, exact=True)
            assert member == original[pair[role]]
            assert projected["candidate_id"] == member["candidate_id"]
            assert projected["pick_item_id"] == member["pick_item_id"]
            assert list(map(Decimal, projected["oriented_size_mm"])) == member["oriented_size_mm"]
            assert {k: Decimal(v) for k, v in projected["pose"].items()} == member["pose"]
        for field in ("A", "B", "fit_relation", "A_fit_ids", "B_fit_ids"):
            assert archived[field] == pair[field]


def prefix_checks(registered, rows, archived):
    targets = {identity(row): row for row in rows}
    first_records = None
    distinct, instances, journal_n = 0, 0, 0
    for baseline in (2, 3, 5, 6):
        chain = B2 / f"materials/future_runs/baseline_{baseline}"
        path = chain / "activation.json"
        activation = prior = read(path, archived[str(path)])
        ex = activation["execution"]
        for record in (activation, ex, activation["initial_checkpoint"]):
            check_seal(record)
        task = ex["task"]
        indexed = {x["stage_sequence"]: x for x in rows if x["baseline"] == baseline}
        cps, commits = {}, []
        for seq in range(1, max(indexed) + 1):
            path = chain / f"stages/{seq:06d}.json"
            record = read(path, archived[str(path)])
            cp = record["checkpoint"]
            assert (record["sequence"], record["previous_digest"], record["execution_digest"]) == (
                seq, obj_hash(prior), obj_hash(ex))
            check_seal(record)
            check_seal(cp)
            assert cp["job_id"] == ex["job_id"] and cp["task_digest"] == obj_hash(task)
            assert cp["config_digest"] == obj_hash(ex["config"]) and cp["runtime_identity"] == ex["config"]["runtime_identity"]
            cps[seq] = cp
            if cp["phase"] == "READY" and seq > 2 and cps[seq - 1]["phase"] == "COMMITTED":
                mon_cp, committed = cps[seq - 2], cps[seq - 1]
                monitor = mon_cp["pending_event"]["monitor"]
                event = committed["pending_event"]
                assert mon_cp["phase"] == "MONITORED" and event["event"] == "PLACE"
                assert event["monitor"] == monitor and monitor["status"] == monitor["result"]["status"] == "STABLE"
                assert monitor["result_digest"] == obj_hash(monitor["result"])
                check_seal(monitor, "credential_digest")
                assert not monitor["result"]["diagnostics"].get("TEST_DOUBLE", False)
                assert mon_cp["state"] == event["before"] and cp["state"] == committed["state"] == event["after"]
                act = event["action"]
                chosen = [x for x in event["bundle"]["selectable_candidates"] if x["candidate_id"] == act["candidate_id"]]
                candidate, = chosen
                box = cp["state"]["placed_items"][-1]
                assert act == event["proposed_action"] == mon_cp["pending_event"]["proposed_action"]
                assert (box["item_id"], box["pose"], box["oriented_size_mm"]) == (
                    candidate["pick_item_id"], candidate["pose"], candidate["oriented_size_mm"])
                kept = [p for p in event["before"]["pending_items"] if p["item"]["item_id"] != box["item_id"]]
                assert cp["state"]["pending_items"] == kept
                assert cp["state"]["placed_count"] == event["before"]["placed_count"] + 1
                ready_event = cp["events"][-1]
                assert {k for k in event if ready_event[k] != event[k]} <= {"reference_after", "business_after", "timings"}
                commits.append((seq, event, box["item_id"]))
                distinct += 1
            if seq in indexed:
                row = indexed[seq]
                assert not row["inherited_gaps"]
                key = identity(row)
                _, _, public, _ = registered[key]
                pool = reference(row["pool"])
                event = cp["pending_event"]
                assert cp["phase"] == "DECISION_READY" and event["decision_id"] == key[2]
                assert row["target"]["path"] == str(path) and reference(row["target"]) == record
                assert event["before"] == event["after"] == cp["state"] == cps[seq-1]["state"]
                assert all(event[k] is None for k in ("selection", "proposed_action", "monitor", "action"))
                assert cp["state"]["arrived_ids"] == task["arrival_order"][:cp["cursor"]]
                assert cp["cursor"] == cp["state"]["arrival_count"] == row["binding"]["cursor"]
                assert pool == event["bundle"]["selectable_candidates"] == [x["frozen_candidate"] for x in public["pool"]]
                mapping = event["context"]["display_mapping"]
                assert event["context"] == reference(row["binding"]["ledger_context"])
                assert {x["label"]: (x["candidate_id"], x["candidate_digest"]) for x in public["display_mapping"]} == {
                    name: (x["candidate_id"], x["candidate_digest"]) for name, x in mapping.items()}
                assert {x["candidate_id"]: obj_hash(x) for x in event["bundle"]["selectable_candidates"]} == {
                    x["candidate_id"]: x["candidate_digest"] for x in mapping.values()}
                historical = [e for e in cp["events"] if e["event"] == "PLACE"]
                assert historical == [cps[ready]["events"][-1] for ready, _, _ in commits]
                prior_state = activation["initial_checkpoint"]["state"]
                for past in cp["events"]:
                    assert past["before"] == prior_state
                    prior_state = past["after"]
                assert prior_state == cp["state"]
                assert len(historical) == cp["state"]["placed_count"] == len(row["inherited_commits"])
                assert task["source_order_key"] == row["original_order"]
                instances += len(commits)
                del targets[key]
                if key[:2] == (3, 3):
                    first_records = (activation, cp, cps.copy(), list(commits), row)
            journal_n += 1
            prior = record
    assert not targets and first_records is not None
    return first_records, dict(activations=4, journal_records=journal_n, targets=len(rows),
                               unique_places=distinct, inherited_instances=instances)


def startup(material, first, registration):
    activation, cp, stages, commits, row = first
    ex, state, event = activation["execution"], cp["state"], cp["pending_event"]
    task = ex["task"]
    assignment = reference(row["assignment"])
    raw = reference(assignment["task_ref"])
    assert raw["arrival_order"] == task["arrival_order"] and obj_hash(raw) == task["frozen_task_digest"]
    assert ex == reference(assignment["execution_ref"])
    assert obj_hash(task) == assignment["runtime_task_digest"] == cp["task_digest"]
    assert assignment["arrival_digest"] == obj_hash(task["items"])
    order = task["arrival_order"][:6]
    assert order == state["arrived_ids"]
    assert state["attributes"] == {k: task["attributes"][k] for k in order}
    task_items = {item["item_id"]: item for item in task["items"]}
    for pending in state["pending_items"]:
        assert pending["item"] == task_items[order[pending["arrival_index"]]]
    assert set(order) == {p["item"]["item_id"] for p in state["pending_items"]} | {p["item_id"] for p in state["placed_items"]}
    assert cp["cursor"] == registration["cursor"] == 6 and len(event["context"]["display_mapping"]) == 48
    assert material["target"] == dict(path=row["target"]["path"], sha256=row["target"]["sha256"],
                                      stage=22, decision_id=event["decision_id"])
    assert material["preserved"] == dict(cursor=6, placed_count=3, state_digest=obj_hash(state),
                                         task_ref=assignment["task_ref"], runtime_task_digest=obj_hash(task),
                                         historical_runtime_identity_digest=obj_hash(cp["runtime_identity"]),
                                         historical_event_digest=obj_hash(cp["events"]))
    check_seal(material)
    assert (material["classification"], material["execution_admission"], material["real_calls_authorized"]) == (
        "NON_EXECUTABLE", "NOT_READY", 0)
    assert set(material["starts"]) == {"A", "B"}
    original_pool = {a["candidate_id"]: a for a in event["bundle"]["selectable_candidates"]}
    outputs = {}
    for role, start in material["starts"].items():
        check_seal(start)
        new = start["pending_event"]
        cid = registration["candidates"][role]
        selected = new["selection"]
        assert start["phase"] == "SELECTED" and start["events"] == [] and start["decision"] == 0 and start["cursor"] == 6
        assert new["observation"] == event["observation"] and new["bundle"] == event["bundle"]
        assert start["state"] == new["before"] == new["after"] == state
        assert new["monitor"] is None and new["action"] is None and selected["model_call_count"] == 0
        assert selected["source"] == "FORCED_FROM_FROZEN_POOL"
        assert start["task_digest"] == cp["task_digest"] and start["config_digest"] == material["startup_config_digest"]
        assert start["job_id"] != cp["job_id"] and new["decision_id"] == start["job_id"] + "_D0000"
        assert start["runtime_identity"] != cp["runtime_identity"]
        context = deepcopy(new["context"])
        binding = context["local_binding"]
        assert (binding["job_id"], binding["decision_id"], binding["config_digest"], binding["runtime_identity"]) == (
            start["job_id"], new["decision_id"], start["config_digest"], start["runtime_identity"])
        assert selected["local_binding_digest"] == obj_hash(binding)
        for field in ("job_id", "decision_id", "config_digest", "runtime_identity"):
            binding[field] = event["context"]["local_binding"][field]
        assert context == event["context"]
        assert context["model_state"]["memories"] == [] and context["request_body"]["state"]["memories"] == []
        label = selected["selected_display_id"]
        assert context["display_mapping"][label]["candidate_id"] == selected["selected_candidate_id"] == cid
        assert new["proposed_action"]["candidate_id"] == cid and selected["candidate_digest"] == obj_hash(original_pool[cid])
        outputs[role] = dict(label=label, candidate=original_pool[cid], job=start["job_id"], decision=new["decision_id"])
    assert outputs["A"]["job"] != outputs["B"]["job"]
    verified_commits = []
    for inherited, (ready, event, item) in zip_longest(material["inherited_commits"], commits):
        assert inherited["item_id"] == item and inherited["decision_id"] == event["decision_id"]
        assert inherited["candidate_id"] == event["action"]["candidate_id"]
        assert inherited["monitor_result_digest"] == event["monitor"]["result_digest"]
        for name, seq, expected in (("monitor", ready-2, event["monitor"]),
                                    ("commit", ready-1, event), ("ready_state", ready, stages[ready]["state"])):
            assert inherited[name]["path"].endswith(f"/stages/{seq:06d}.json")
            assert reference(inherited[name]) == expected
        verified_commits.append(dict(stages=[ready-2, ready-1, ready], **inherited))
    return dict(task=task["task_id"], source=task["source_order_key"], task_size=len(task["items"]),
                cursor=6, target=material["target"], arrival_ids=order,
                pending=[dict(id=p["item"]["item_id"], slot=p["slot"], arrival_index=p["arrival_index"])
                         for p in state["pending_items"]],
                area_load_ledger=[{k: box[k] for k in ("item_id", "supported_load_kg", "support_fractions",
                                                        "top_load_limit_kg_synthetic")} for box in state["placed_items"]],
                history_events=len(cp["events"]), startup_events=0, pool_count=48, original_mapping_count=48,
                inherited=verified_commits, starts=outputs, physical_observation_id=cp["pending_event"]["observation"]["request_id"],
                config_digest=material["startup_config_digest"], record_digest=material["record_digest"])


def difference_paths(old, new, path=""):
    if old == new:
        return
    if isinstance(old, dict) and isinstance(new, dict):
        for key in sorted(old.keys() | new.keys()):
            yield from difference_paths(old.get(key), new.get(key), path + "/" + key)
    else:
        yield path


def sources(rows):
    result = {}
    for row in rows["baselines"]:
        assignment = reference(row["assignment"])
        task, original = reference(row["task_ref"]), reference(row["source_register"])
        exposure, = [x for x in rows["exposure"] if x["row"]["original_source"] == task["source_order_key"]]
        assert reference(exposure["ref"]) == exposure["row"]
        assert assignment["ordinal"] == row["baseline"] and assignment["task_ref"] == row["task_ref"]
        historical = row["historical_exposure"]
        assert task["task_id"] == row["task_id"] == original["id"] == historical["existing_id"]
        assert task["source_order_key"] == original["source_order_key"]
        assert original["file_sha256"] == row["task_ref"]["sha256"]
        assert original["history"]["partition"] == "train" and original["feasibility"] == "UNKNOWN"
        assert original["near_duplicate_group"] == row["source_group"] == historical["related_group"]
        assert exposure["row"]["component"] == row["component"]
        assert exposure["row"]["JM_training_exposure"] == "EXPOSED_PER_FORMAL_RESERVATIONS_AND_C2_QA"
        assert not row["unseen"] and not historical["strict_unseen_eligible"]
        result[row["baseline"]] = dict(order=task["source_order_key"], component=row["component"],
                                       exposures=exposure["row"]["exposure"], task_id=row["task_id"])
    return result


def historical_source():
    recorded = read(SUP / "state_inventory.json")["historical_source"]
    snapshot = reference(recorded["ref"])
    package = "semantic_pallet_planner/src/semantic_pallet_planner/"
    with subprocess.Popen(["git", "archive", recorded["head"], "--", package], stdout=subprocess.PIPE) as proc:
        with tarfile.open(fileobj=proc.stdout, mode="r|") as tar:
            found = {}
            for member in tar:
                relative = member.name.removeprefix(package)
                if member.isfile() and relative in snapshot:
                    found[relative] = sha(tar.extractfile(member).read())
        assert proc.wait() == 0
    assert found == snapshot and len(found) == recorded["checked"]
    return dict(historical_head=recorded["head"], matched_files=len(found),
                historical_dependencies="ARCHIVED_DECLARATION_ONLY")


def main():
    args = argparse.ArgumentParser(description=__doc__)
    args.add_argument("--local-material", type=Path)
    options = args.parse_args()
    manifests = {}
    for folder in (SUP, START):
        entries = read(folder / "manifest.json")["files"]
        for entry in entries:
            assert len(verified(entry["path"], entry["sha256"])) == entry["bytes"]
        manifests[folder.name] = len(entries)
    archived = {}
    for folder in (C1, B2):
        for row in read(folder / "delivery_manifest.json")["files"]:
            assert archived.setdefault(row["path"], row["sha256"]) == row["sha256"]
    frozen_path = SUP / "freeze_manifest.json"
    frozen = read(frozen_path)
    freeze_receipt = read(SUP / "freeze_receipt.json")
    pre_fit = read(SUP / "pre_fit_receipt.json")
    scope = reference(pre_fit["geometry_scope"])
    assert sha(verified(frozen_path)) == freeze_receipt["freeze_sha256"] == pre_fit["original_freeze"] == scope["freeze_sha256"]
    assert frozen["frozen_utc"] <= freeze_receipt["time_utc"] < scope["frozen_utc"] <= pre_fit["time_utc"]
    assert freeze_receipt["fit_results_computed"] == pre_fit["fit_results_computed"] == scope["fit_results_computed"] == 0
    assert frozen["order"] == ["baseline numeric", "actual decision ordinal numeric", "candidate A ID", "candidate B ID"]
    registered, excluded = enrollment(frozen, archived)
    states = read(SUP / "state_inventory.json")["states"]
    summary = read(SUP / "fit_summary.json")
    strict, counters = recount(registered, frozen["registered"], scope["states"], summary["states"], states)
    assert summary["pairs_written"] == summary["all_pairs"] == scope["all_pairs"] == sum(counters["classes"].values())
    assert scope["eligible_pairs"] == sum(counters["fit"].values())
    strict_doc = read(SUP / "strict_pairs.json")
    verify_strict(strict, strict_doc["all_strict_pairs"], registered)
    assert strict_doc["first_evidence_complete"] == strict_doc["all_strict_pairs"][0]
    assert read(SUP / "handoff.json")["first_pair"] == strict_doc["first_evidence_complete"]
    source_rows = read(SUP / "source_inventory.json")
    exposure = sources(source_rows)
    assert source_rows["independent_unseen_sources"] == 0
    for state in states:
        assert state["original_order"] == exposure[state["baseline"]]["order"]
        assert state["component"] == exposure[state["baseline"]]["component"]
    prefixes, chain_counts = prefix_checks(registered, states, archived)
    registration = read(REG)
    task_ref = reference(prefixes[4]["assignment"])["task_ref"]
    for path, expected in registration["files"].items():
        source_hash = task_ref["sha256"] if path == task_ref["path"] else archived[path]
        assert expected == source_hash
        verified(path, expected)
    saved = read(START / "startup_material.json")
    assert saved["registration_sha256"] == sha(verified(REG))
    assert read(START / "startup_validation.json")["record_digest"] == saved["record_digest"]
    archived_start = startup(saved, prefixes, registration)
    first = strict_doc["first_evidence_complete"]
    assert (first["baseline"], first["decision"]) == (3, 3)
    assert {r: a["candidate"]["candidate_id"] for r, a in archived_start["starts"].items()} == {r: first[r] for r in ("A", "B")}
    old_qa = read(QA / "receipt.json")
    assert old_qa["delivery_manifest_sha256"] == sha(verified(SUP / "manifest.json"))
    assert old_qa["totals"]["all_pairs"] == sum(counters["classes"].values())
    assert old_qa["strict_unselected"] == len(strict) - 1
    result = dict(historical_source=historical_source(), manifests_checked=manifests, registered_originals=len(registration["files"]),
                  exclusions=excluded, states=len(registered), counts=counters, chain=chain_counts,
                  sources=exposure, independent_unseen_sources=0, strict_total=len(strict),
                  missing_states=len(frozen["gaps"]), missing_pairs=summary["unidentified_pair_slots"],
                  strict_states=Counter(f"{key[0]}/D{key[1]:04d}" for key, *_ in strict),
                  strict_orders=sorted({entry[-1] for entry in strict}), strict_unselected=len(strict)-1,
                  first_pair={k: first[k] for k in (*KEYS, "A", "B", "A_fit_ids", "B_fit_ids", "fit_relation", "pair_record")},
                  archived_start=archived_start)
    if options.local_material:
        local = read(options.local_material)
        result["local_start"] = startup(local, prefixes, registration)
        result["archived_vs_local_identity_diff_paths"] = list(difference_paths(saved, local))
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

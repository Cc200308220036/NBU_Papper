"""Read-only C1 QA from original archive and delivered bytes, with no planner imports."""
from collections import Counter
from decimal import Decimal as D
from itertools import combinations
from pathlib import Path
import hashlib
import json
import math
import subprocess

OUT = Path(__file__).resolve().parent.parent.relative_to(Path.cwd())
DELIVERY = OUT / "JEV_JM_C1_SAVED_FIT_SUPPLEMENT_20261205_01"
C1 = OUT / "JEV_JM1_C1_REAL_BASELINES_20261112_01"
B2 = OUT / "JEV_JM1_B2_FREEZE_CLOSURE_20261112_01"
EXCLUSIONS = {(2, 3): "P02_f17e03ef6116", (5, 5): "P04_53bacc63aa29", (6, 3): "P05_392be366b95d" }
ACTION_FIELDS = {"candidate_id", "pick_item_id", "pose", "oriented_size_mm"}
STRICT = {"A_STRICT_SUPERSET", "B_STRICT_SUPERSET"}
DIM = ("length", "width", "height")
CENTER = ("x_mm", "y_mm", "z_base_mm")
CONTAINER = ("length_mm", "width_mm", "max_height_mm")
HEAD = "1935dabd1fdcf8bdfadd944ef5ecff152ec05c7d"


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def digest(obj):
    return sha(json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode())


def unsealed(obj, seal):
    return digest({k: v for k, v in obj.items() if k != seal})


def read(path, exact=False, expected=None):
    raw = Path(path).read_bytes()
    if expected is not None:
        assert sha(raw) == expected, path
    return json.loads(raw, parse_float=D if exact else float)


def resolve(obj, pointer):
    for key in pointer.split("/")[1:]:
        obj = obj[int(key)] if isinstance(obj, list) else obj[key]
    return obj


def referenced(ref, exact=False):
    return resolve(read(ref["path"], exact, ref["sha256"]), ref["pointer"])


def compact(action):
    return {key: action[key] for key in ACTION_FIELDS}


def pair_kind(a, b):
    ap, bp = a["pose"], b["pose"]
    if 0 != ap["z_base_mm"] or 0 != bp["z_base_mm"]:
        return "OUT_OF_SCOPE_NONFLOOR"
    if a["pick_item_id"] != b["pick_item_id"]:
        return "OUT_OF_SCOPE_CROSS_BOX"
    if ap["yaw_deg"] != bp["yaw_deg"]:
        return "OUT_OF_SCOPE_YAW"
    assert a["oriented_size_mm"] == b["oriented_size_mm"]
    return "DUPLICATE_EXACT_ACTION" if ap == bp else "ELIGIBLE_FS_PAIR"


def box_digest_input(obj, pose):
    return dict(item_id=obj["item_id"], dimensions_mm=[obj["dimensions_mm"][k] for k in DIM],
                mass_kg=obj["mass_kg"], bottom_center_mm=[pose[k] for k in CENTER], yaw_deg=pose["yaw_deg"])


def inventory(archive):
    """Derive enrollment from original indexes and both original D0 identity bindings."""
    frozen = read(DELIVERY / "freeze_manifest.json")
    fork_index = {p["point_id"]: p["decision_id"] for p in read(C1 / "fork_plan.json")["points"]}
    d0 = read(OUT / "JEV_JM_REV1_FS_ENGINEERING_20261116_01/saved_input_inventory.json")
    old = {x["point_id"]: (x["state"]["sha256"], x["pool"]["sha256"]) for x in d0["points"]}
    excluded, seen_decisions, seen_state_pool, states = [], set(), set(), {}
    assert not (C1 / "public/index.json").exists()
    for baseline in (2, 3, 5, 6):
        root = C1 / f"public/baseline_{baseline}"
        idx = root / "index.json"
        entries = read(idx, expected=archive[str(idx)])["decisions"]
        for j, row in sorted(enumerate(entries), key=lambda pair: int(pair[1]["decision_id"].rsplit("_D", 1)[1])):
            decision = row["decision_id"]
            n = int(decision.rsplit("_D", 1)[1])
            key = (baseline, n)
            if row["status"] != "PUBLIC_SAVED":
                assert row["status"] == "NO_SAVED_VALID_SELECTION"
                excluded.append((key, "INDEX_NOT_PUBLIC_SAVED"))
                continue
            ref = row["public_ref"]
            assert archive[str(root / ref["path"])] == ref["sha256"]
            public = read(root / ref["path"], expected=ref["sha256"])
            src, handles = {}, {}
            for field in ("prefix", "pool"):
                link = public[field + "_ref"]
                path = root / link["path"]
                assert archive[str(path)] == link["sha256"]
                src[field] = read(path, exact=True, expected=link["sha256"])
                handles[field] = link["sha256"]
            state_pool = tuple(handles[k] for k in ("prefix", "pool"))
            assert decision == public["decision_id"] and n == public["decision_ordinal"]
            if key in EXCLUSIONS:
                pt = EXCLUSIONS[key]
                assert state_pool == old[pt] and decision == fork_index[pt]
                excluded.append((key, "D0_IDENTITY_EXCLUSION"))
                continue
            assert decision not in seen_decisions and state_pool not in seen_state_pool
            assert state_pool not in old.values()
            seen_decisions.add(decision)
            seen_state_pool.add(state_pool)
            pool = src["pool"]
            ids = sorted(a["candidate_id"] for a in pool)
            assert len(ids) == row["candidate_count"] == len(set(ids))
            states[key] = dict(decision=decision, ids=ids, hashes=handles, source=src, index_row=(idx, j),
                               public_path=root / ref["path"])
    assert Counter(b for b, _ in states) == {2: 8, 3: 7, 5: 10, 6: 5}
    assert list(states) == [(x["baseline"], x["decision"]) for x in frozen["registered"]]
    assert excluded == [((x["baseline"], x["decision"]), x["reason"]) for x in frozen["excluded"]]
    assert not frozen["gaps"] and not frozen["duplicate_identities"]
    for rec, expected in zip(frozen["registered"], states.values(), strict=True):
        assert rec["decision_id"] == expected["decision"] and rec["candidate_ids"] == expected["ids"]
        assert {k: rec[k]["sha256"] for k in ("prefix", "pool")} == expected["hashes"]
        assert referenced(rec["index"])["decision_id"] == expected["decision"]
    return states


def fit_rows(result, pool, source):
    """Check saved descriptor references, and aggregate per-orientation evidence by buffer identity."""
    descriptors = {r["key"]: r for r in result["descriptors"]}
    assert len(descriptors) == len(result["descriptors"])
    rows = {r["candidate_id"]: r for r in result["actions"]}
    assert sorted(rows) == sorted(pool) == result["descriptor_scope"]["action_ids"]
    assert len(rows) == len(result["actions"])
    buffer = {item["item_id"]: item["size_mm"] for item in source["buffer"]}
    assert len(buffer) == len(source["buffer"])
    heights = {}
    used_descriptors = {}
    for cid, candidate in pool.items():
        r = rows[cid]
        if candidate["pose"]["z_base_mm"] != 0:
            assert r["status"] == "NOT_APPLICABLE" and r["fit_ids"] is None and not r["members"]
            continue
        assert r["status"] == "VALUE"
        members = {m["item_id"]: m for m in r["members"]}
        assert set(members) == buffer.keys() - {candidate["pick_item_id"]}
        assert len(members) == len(r["members"])
        fit_ids, areas = set(), {}
        for item, detail in members.items():
            length, width, height = buffer[item]
            for yaw, dx, dy, variant in zip((0, 90), (length, width), (width, length), detail["orientations"], strict=True):
                assert variant["yaw_deg"] == yaw
                key = variant["descriptor_key"]
                if height > source["container"]["max_height_mm"]:
                    assert key is None and variant["witness"] is None and variant["fits"] is False
                    continue
                saved = descriptors[key]
                assert D(saved["height_mm"]) == height and cid in saved["action_ids"]
                used_descriptors.setdefault(key, set()).add(cid)
                area = D(saved["maximum_area_mm2"])
                assert areas.setdefault(height, (key, area)) == (key, area)
                witness = variant["witness"]
                # Check dimensions against already saved rectangles. No obstacles are generated or solved.
                expected = next((rect for rect in saved["maximal_rectangles"]
                                 if D(rect[1]) - D(rect[0]) >= dx and D(rect[3]) - D(rect[2]) >= dy), None)
                assert witness == expected and variant["fits"] is (witness is not None)
                if witness is not None:
                    fit_ids.add(item)
        assert r["fit_ids"] == sorted(fit_ids)
        heights[cid] = areas
    assert {k: set(v["action_ids"]) for k, v in descriptors.items()} == used_descriptors
    return rows, heights


def recount(states):
    document = read(DELIVERY / "fit_summary.json")
    assert document["unidentified_pair_slots"] == 0
    assert list(states) == [(r["baseline"], r["decision"]) for r in document["states"]]
    classes, relations, areas, statuses = Counter(), Counter(), Counter(), Counter()
    strict, by_base = [], {}
    for key, row in zip(states, document["states"], strict=True):
        original = states[key]
        inp = referenced(row["input"])
        result_object = referenced(row["result"])
        result = result_object["semantic"]
        assert result["semantic_digest"] == digest({k: v for k, v in result.items()
                                                    if k not in {"semantic_digest", "cost", "input_sha256"}})
        assert result["input_sha256"] == row["input"]["sha256"]
        assert result["budget_digest"] == digest(result["budget"])
        assert result["algorithm"] == "jm_fs_floor_grid_neighbor_v1"
        assert result["descriptor_scope"]["mode"] == "FULL_POOL" and result["descriptor_scope"]["contrast"] is None
        assert inp["provenance"] == {f"{k if k != 'prefix' else 'state'}_sha256": v for k, v in original["hashes"].items()}
        source = original["source"]["prefix"]
        assert set(inp["state"]) == {"container", "buffer", "placed_objects"}
        assert {k: D(v) for k, v in inp["state"]["container"].items()} == {k: source["container"][k] for k in CONTAINER}
        for section in ("buffer", "placed_objects"):
            for public, projected in zip(source[section], inp["state"][section], strict=True):
                expected = dict(item_id=public["item_id"], size_mm=public["size_mm"])
                if section == "placed_objects":
                    expected.update(pose=public["pose"], oriented_size_mm=public["oriented_size_mm"])
                numeric = {k: [D(x) for x in v] if isinstance(v, list)
                           else {p: D(x) for p, x in v.items()} if isinstance(v, dict) else v for k, v in projected.items()}
                assert numeric == expected
        original_pool = original["source"]["pool"]
        for saved, projected in zip(original_pool, inp["pool"], strict=True):
            assert set(projected) == ACTION_FIELDS
            clean = compact(projected)
            clean["oriented_size_mm"] = [D(x) for x in clean["oriented_size_mm"]]
            clean["pose"] = {k: D(v) for k, v in clean["pose"].items()}
            assert clean == compact(saved)
        sealed_input = {k: v for k, v in inp.items() if k != "provenance"}
        sealed_input["pool"] = sorted(sealed_input["pool"], key=lambda a: a["candidate_id"])
        sealed_input["state"] = sealed_input["state"] | {
            k: sorted(v, key=lambda a: a["item_id"]) for k, v in sealed_input["state"].items() if k != "container"
        }
        assert result["input_semantic_digest"] == digest(sealed_input)
        assert result["scope_digest"] == digest(dict(input=result["input_semantic_digest"], scope=result["descriptor_scope"],
                                                     algorithm=result["algorithm"], budget=result["budget"]))
        pool = {a["candidate_id"]: a for a in original_pool}
        rows, heights = fit_rows(result, pool, source)
        expected_status = "VALUE" if heights else "NOT_APPLICABLE"
        assert result["status"] == expected_status == row["geometry_result"]
        statuses[expected_status] += 1
        raw = Path(row["pairs"]["path"]).read_bytes()
        assert sha(raw) == row["pairs"]["sha256"]
        lines = raw.splitlines()
        assert len(lines) == row["pairs_written"] == math.comb(len(pool), 2)
        totals = by_base.setdefault(key[0], Counter())
        totals.update(states=1, actions=len(pool), pairs=len(lines))
        eligible = 0
        for line_no, ((a, b), line) in enumerate(zip(combinations(original["ids"], 2), lines, strict=True), 1):
            p = json.loads(line)
            assert (p["A"], p["B"]) == (a, b)
            kind = pair_kind(pool[a], pool[b])
            assert kind == p["classification"]
            classes[kind] += 1
            if kind != "ELIGIBLE_FS_PAIR":
                assert p["fit_relation"] is None and p["A_fit_ids"] is None and p["B_fit_ids"] is None
                continue
            eligible += 1
            fa, fb = set(rows[a]["fit_ids"]), set(rows[b]["fit_ids"])
            assert p["A_fit_ids"] == sorted(fa) and p["B_fit_ids"] == sorted(fb)
            for cid, ip, rp in zip((a, b), p["input_pointers"], p["result_pointers"], strict=True):
                assert resolve(inp, ip)["candidate_id"] == resolve(result_object, rp)["candidate_id"] == cid
            relation = ("NO_DIRECTION" if fa == fb else "A_STRICT_SUPERSET" if fb < fa
                        else "B_STRICT_SUPERSET" if fa < fb else "TRADEOFF")
            assert relation == p["fit_relation"]
            relations[relation] += 1
            totals[relation] += 1
            if relation in STRICT:
                strict.append(dict(baseline=key[0], decision=key[1], decision_id=original["decision"], A=a, B=b,
                                   fit_relation=relation, A_fit_ids=sorted(fa), B_fit_ids=sorted(fb), pair_line=line_no))
            if relation == "NO_DIRECTION":
                heights_a, heights_b = heights[a], heights[b]
                assert heights_a.keys() == heights_b.keys()
                assert [D(v["height_mm"]) for v in p["area_vector"]] == sorted(heights_a)
                different = False
                for vector in p["area_vector"]:
                    height = D(vector["height_mm"])
                    (ka, va), (kb, vb) = heights_a[height], heights_b[height]
                    assert vector["descriptor_keys"] == [ka, kb] and vector["status"] == "VALUE"
                    assert (D(vector["A_mm2"]), D(vector["B_mm2"]), D(vector["delta_B_minus_A_mm2"])) == (va, vb, vb-va)
                    different |= va != vb
                status = "EQUAL_FIT_AREA_DIFF" if different else "EQUAL_FIT_AREA_EQUAL"
                assert p["area_status"] == status
                areas[status] += 1
        totals.update(eligible_pairs=eligible, eligible_states=int(eligible > 0))
    for observed, field in ((classes, "classifications"), (relations, "eligible_fit_relations"), (areas, "equal_fit_areas")):
        assert observed == Counter(document[field])
    assert sum(classes.values()) == document["all_pairs"] == document["pairs_written"]
    return dict(by_baseline=by_base, classifications=classes, fit_relations=relations,
                equal_fit_areas=areas, full_pool_status=statuses), strict


def verify_commit(prior, saved, following, ex):
    assert [x["phase"] for x in (prior, saved, following)] == ["MONITORED", "COMMITTED", "READY"]
    p = prior["pending_event"]
    s = saved["pending_event"]
    monitor = p["monitor"]
    assert s["event"] == "PLACE"
    for field in ("decision_id", "bundle", "context", "before", "selection", "monitor", "proposed_action"):
        assert p[field] == s[field]
    assert s["action"] == p["proposed_action"]
    before, after = s["before"], s["after"]
    assert before == prior["state"] and after == saved["state"] == following["state"]
    assert any(all(ev[k] == s[k] for k in ("event", "decision_id", "before", "after", "action", "monitor"))
               for ev in following["events"])
    cid = s["action"]["candidate_id"]
    selection = s["selection"]
    mapping = s["context"]["display_mapping"]
    chosen = next(a for a in s["bundle"]["selectable_candidates"] if a["candidate_id"] == cid)
    assert selection["selected_candidate_id"] == cid == mapping[selection["selected_display_id"]]["candidate_id"]
    assert selection["local_binding_digest"] == digest(s["context"]["local_binding"])
    assert mapping[selection["selected_display_id"]]["candidate_digest"] == digest(chosen)
    records = dict(action=s["action"], bundle=s["bundle"], candidate=chosen, config=ex["config"],
                   context=s["context"], selection=selection, state=before)
    assert monitor["binding"] == {f"{key}_digest": digest(value) for key, value in records.items()} | dict(
        decision_id=s["decision_id"], runtime_identity=ex["config"]["runtime_identity"])
    result = monitor["result"]
    assert monitor["status"] == result["status"] == "STABLE"
    assert monitor["committed"] is False and monitor["attempted"] is True
    assert monitor["result_digest"] == digest(result) and monitor["credential_digest"] == unsealed(monitor, "credential_digest")
    cfg = ex["config"]["stability_monitor"]
    assert cfg["enabled"] and cfg["algorithm"] == "pct_exact_pose_network_v3"
    assert result["algorithm_identity"] == cfg["algorithm_identity"]
    assert result["config_digest"] == digest(cfg["kernel_config"])
    assert result["diagnostics"].get("TEST_DOUBLE") is not True
    assert result["diagnostics"]["evaluated_scope"] == "exact_pose_contact_network"
    item_id = chosen["pick_item_id"]
    picked = next(x["item"] for x in before["pending_items"] if x["item"]["item_id"] == item_id)
    state_payload = dict(container_mm=[before["container"][k] for k in CONTAINER],
                         placed=[box_digest_input(p, p["pose"]) for p in before["placed_items"]])
    assert result["state_digest"] == digest(state_payload)
    assert result["candidate_digest"] == digest(box_digest_input(picked, chosen["pose"]))
    assert result["candidate_id"] == result["evaluated_pose"]["item_id"] == item_id
    assert result["evaluated_pose"]["original_bottom_center_mm"] == [chosen["pose"][k] for k in CENTER]
    assert result["evaluated_pose"]["oriented_size_mm"] == chosen["oriented_size_mm"]
    placed = after["placed_items"][-1]
    assert placed["item_id"] == item_id and all(placed[k] == v for k, v in picked.items())
    assert all(placed[k] == chosen[k] for k in ("pose", "oriented_size_mm"))
    assert after["placed_count"] == before["placed_count"] + 1
    assert after["pending_items"] == [x for x in before["pending_items"] if x["item"]["item_id"] != item_id]
    assert after["arrived_ids"] == before["arrived_ids"]
    return dict(decision_id=s["decision_id"], item_id=item_id, candidate_id=cid, monitor_status="STABLE")


def verify_target(activation, cp, ready, source, context, commits):
    ex = activation["execution"]
    task = ex["task"]
    base = cp["state"]
    e = cp["pending_event"]
    assert base == ready == e["before"] == e["after"]
    assert all(e[k] is None for k in ("selection", "monitor", "action", "proposed_action"))
    assert cp["cursor"] == base["arrival_count"]
    arrived = task["arrival_order"][:cp["cursor"]]
    assert base["arrived_ids"] == arrived
    assert base["end_of_stream"] is False or cp["cursor"] == len(task["items"])
    items = {x["item_id"]: x for x in task["items"]}
    assert all(x["item"] == items[arrived[x["arrival_index"]]] for x in base["pending_items"])
    assert len({x["slot"] for x in base["pending_items"]}) == len(base["pending_items"])
    placed_ids = [x["item_id"] for x in base["placed_items"]]
    buffer_ids = [x["item"]["item_id"] for x in base["pending_items"]]
    assert Counter(arrived) == Counter(placed_ids + buffer_ids)
    assert [c["item_id"] for c in commits] == placed_ids
    assert len(commits) == base["placed_count"]
    retained = [x for x in cp["events"] if x["event"] == "PLACE"]
    assert [x["decision_id"] for x in retained] == [x["decision_id"] for x in commits]
    prev = activation["initial_checkpoint"]["state"]
    for event in cp["events"]:
        assert event["before"] == prev
        prev = event["after"]
    assert prev == base
    public = read(source["public_path"])
    prefix = read(source["public_path"].with_name("prefix.json"))
    assert public["public_state"] == prefix
    assert prefix["container"] == {k: base["container"][k] for k in prefix["container"]}
    for asset, archive_rows in (("buffer", [x["item"] for x in base["pending_items"]]),
                                ("placed_objects", base["placed_items"])):
        for visible, private in zip(prefix[asset], archive_rows, strict=True):
            assert visible["size_mm"] == [private["dimensions_mm"][k] for k in DIM]
            assert visible["max_top_load_kg"] == private["top_load_limit_kg_synthetic"]
            assert all(visible[k] == private[k] for k in ("item_id", "mass_kg", "stackable"))
            if asset == "placed_objects":
                assert all(visible[k] == private[k] for k in ("pose", "oriented_size_mm"))
                assert visible["area_current_top_load_kg"] == private["supported_load_kg"]
                assert visible["area_remaining_top_load_kg"] == private["top_load_limit_kg_synthetic"] - private["supported_load_kg"]
    bundle = e["bundle"]
    pool = bundle["selectable_candidates"]
    assert pool == read(source["public_path"].with_name("pool.json"))
    assert [p["frozen_candidate"] for p in public["pool"]] == pool
    assert all(compact(p) == compact(a) and p["candidate_digest"] == digest(a)
               for p, a in zip(public["pool"], pool, strict=True))
    assert context == e["context"]
    obs = e["observation"]
    obs_payload = {k: v for k, v in obs.items() if k not in ("request_id", "observation_digest")}
    assert obs["observation_digest"] == digest(obs_payload)
    state_keys = ("container", "placed_objects", "available_objects", "regions", "buffer_context",
                  "capability_version", "coordinate_convention", "placement_convention", "rendering_version",
                  "spatial_eps_mm", "sampling_grid_mm")
    assert obs["state_hash"] == digest({k: obs[k] for k in state_keys})
    local = context["local_binding"]
    assert local["decision_id"] == e["decision_id"] and local["job_id"] == cp["job_id"]
    assert local["state_hash"] == obs["state_hash"]
    assert local["observation_digest"] == obs["observation_digest"] == bundle["observation_digest"]
    assert [(x["object_id"], x["slot"], x["arrival_index"]) for x in obs["buffer_context"]["pending"]] == [
        (x["item"]["item_id"], x["slot"], x["arrival_index"]) for x in base["pending_items"]
    ]
    assert [x["object_id"] for x in obs["available_objects"]] == buffer_ids
    assert [x["object_id"] for x in obs["placed_objects"]] == placed_ids
    mapping = context["display_mapping"]
    assert local["mapping_digest"] == digest(mapping)
    assert len(mapping) == len(pool) == len(public["display_mapping"])
    labels = {x["label"]: (x["candidate_id"], x["candidate_digest"]) for x in public["display_mapping"]}
    assert labels == {label: (x["candidate_id"], x["candidate_digest"]) for label, x in mapping.items()}
    candidates = {a["candidate_id"]: a for a in pool}
    assert {x["candidate_id"] for x in mapping.values()} == set(candidates)
    for x in mapping.values():
        action = candidates[x["candidate_id"]]
        assert digest(action) == x["candidate_digest"] and action["pick_item_id"] == x["pick_item_id"]
    return dict(arrival_cursor=cp["cursor"], pending=buffer_ids, placed=placed_ids, inherited_commits=list(commits),
                pool_count=len(pool), pool_mapping_count=len(mapping), source_order=task["source_order_key"])


def prefixes(states, archive):
    assignment = read(B2 / "materials/training_plan.json")["assignments"]
    recorded = read(DELIVERY / "state_inventory.json")
    stage_input = {(r["baseline"], r["decision"]): r for r in recorded["states"]}
    assert list(stage_input) == list(states)
    history = read(B2 / "source_manifest.json")
    results = {}
    stage_count = distinct_places = inherited_places = 0
    for b in (2, 3, 5, 6):
        root = B2 / f"materials/future_runs/baseline_{b}"
        path = root / "activation.json"
        a = read(path, expected=archive[str(path)])
        ex = a["execution"]
        raw_assignment, = [x for x in assignment if x["ordinal"] == b]
        task = ex["task"]
        raw_task = referenced(raw_assignment["task_ref"])
        assert ex == referenced(raw_assignment["execution_ref"])
        assert task["frozen_task_digest"] == digest(raw_task)
        assert raw_assignment["runtime_task_digest"] == digest(task)
        assert raw_assignment["arrival_digest"] == digest(task["items"])
        assert task["arrival_order"] == raw_task["arrival_order"]
        assert ex["identity"]["source"] == digest(history)
        assert all(obj["record_digest"] == unsealed(obj, "record_digest") for obj in (a, ex, a["initial_checkpoint"]))
        previous = a
        recent = [a["initial_checkpoint"]]
        commits = []
        max_decision = max(d for baseline, d in states if baseline == b)
        for seq, stage in enumerate(sorted((root / "stages").glob("*.json")), 1):
            assert stage.name == f"{seq:06d}.json"
            record = read(stage, expected=archive[str(stage)])
            cp = record["checkpoint"]
            stage_count += 1
            assert record["sequence"] == seq and record["previous_digest"] == digest(previous)
            assert record["execution_digest"] == digest(ex)
            assert all(obj["record_digest"] == unsealed(obj, "record_digest") for obj in (record, cp))
            assert cp["job_id"] == ex["job_id"] and cp["task_digest"] == digest(task)
            assert cp["config_digest"] == digest(ex["config"])
            assert cp["runtime_identity"] == ex["config"]["runtime_identity"]
            if cp["phase"] == "READY" and recent[-1]["phase"] == "COMMITTED":
                commit = verify_commit(recent[-2], recent[-1], cp, ex)
                commits.append(commit | {"monitor_stage": seq - 2, "commit_stage": seq - 1, "ready_stage": seq})
                distinct_places += 1
            if cp["phase"] == "DECISION_READY":
                d = cp["decision"]
                key = (b, d)
                if key in states:
                    did = cp["pending_event"]["decision_id"]
                    assert did == states[key]["decision"] == f'{ex["job_id"]}_D{d:04d}'
                    ctx = root / f"ledger/contexts/{did}.json"
                    target = stage_input[key]
                    assert target["stage_sequence"] == seq and target["target"]["path"] == str(stage)
                    assert target["prefix_evidence"] == "EVIDENCE_COMPLETE_PENDING_QA"
                    assert target["target"]["sha256"] == archive[str(stage)]
                    assert recent[-1]["phase"] == "READY"
                    results[key] = verify_target(a, cp, recent[-1]["state"], states[key],
                                                 read(ctx, expected=archive[str(ctx)]), commits)
                    results[key].update(sequence=seq, path=str(stage), sha256=archive[str(stage)],
                                        phase=cp["phase"], decision_id=did)
                    assert [x["decision_id"] for x in target["inherited_commits"]] == [c["decision_id"] for c in commits]
                    inherited_places += len(commits)
                if d == max_decision:
                    break
            previous = record
            recent = (recent + [cp])[-2:]
    assert results.keys() == states.keys()
    return results, dict(activations=4, journal_records=stage_count, checked_targets=len(results),
                         unique_commits=distinct_places, inherited_commit_instances=inherited_places,
                         monitor_input_projection_binding="MATCH")


def main():
    assert subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip() == HEAD
    manifest_path = DELIVERY / "manifest.json"
    manifest = read(manifest_path)
    assert manifest["actual_head"] == HEAD
    for row in manifest["files"]:
        raw = Path(row["path"]).read_bytes()
        assert len(raw) == row["bytes"] and sha(raw) == row["sha256"]
    listed_paths = {row["path"] for row in manifest["files"]}
    assert len(listed_paths) == len(manifest["files"])
    assert listed_paths & {str(p) for p in DELIVERY.rglob("*")} == {
        str(p) for p in DELIVERY.rglob("*") if p.is_file() and p != manifest_path
    }
    archived = {}
    for package in (B2, C1):
        for row in read(package / "delivery_manifest.json")["files"]:
            assert archived.setdefault(row["path"], row["sha256"]) == row["sha256"]
    saved = read(DELIVERY / "freeze_receipt.json")
    pre = read(DELIVERY / "pre_fit_receipt.json")
    scope = referenced(pre["geometry_scope"])
    assert pre["original_freeze"] == saved["freeze_sha256"] == sha((DELIVERY / "freeze_manifest.json").read_bytes())
    assert saved["fit_results_computed"] == pre["fit_results_computed"] == scope["fit_results_computed"] == 0
    assert read(DELIVERY / "freeze_manifest.json")["frozen_utc"] <= saved["time_utc"] < scope["frozen_utc"] <= pre["time_utc"]
    states = inventory(archived)
    counts, strict = recount(states)
    assert [(r["baseline"], r["decision"]) for r in scope["states"]] == list(states)
    for row, expected in zip(scope["states"], states.values(), strict=True):
        assert row["decision_id"] == expected["decision"] and row["candidate_ids"] == expected["ids"]
        assert row["theoretical_pairs"] == math.comb(len(expected["ids"]), 2)
        assert sum(row["preflight_classification"].values()) == row["theoretical_pairs"]
    total_pairs = sum(counts["classifications"].values())
    eligible = sum(counts["fit_relations"].values())
    eligible_states = sum(x["eligible_states"] for x in counts["by_baseline"].values())
    assert (scope["all_pairs"], scope["eligible_pairs"], scope["eligible_states"]) == (
        total_pairs, eligible, eligible_states)
    assert (total_pairs, eligible, eligible_states) == (25976, 3392, 22)
    audited_prefixes, prefix_counts = prefixes(states, archived)
    strict_saved = read(DELIVERY / "strict_pairs.json")["all_strict_pairs"]
    assert len(strict) == len(strict_saved)
    for local, delivered in zip(strict, strict_saved, strict=True):
        assert all(delivered[k] == v for k, v in local.items() if k != "pair_line")
        assert local["pair_line"] == delivered["pair_record"]["line"]
    first = strict[0]
    key = (first["baseline"], first["decision"])
    handoff = read(DELIVERY / "handoff.json")
    for original in (handoff["first_pair"],
                     read(DELIVERY / "strict_pairs.json")["first_evidence_complete"]):
        assert all(original[k] == v for k, v in first.items() if k != "pair_line")
        assert original["pair_record"]["line"] == first["pair_line"]
        for cid, ref in zip((first["A"], first["B"]), original["original_actions"], strict=True):
            assert referenced(ref)["candidate_id"] == cid
        assert original["target"]["sha256"] == audited_prefixes[key]["sha256"]
    assert prefix_counts["journal_records"] == 190 and prefix_counts["unique_commits"] == 29
    before = read(DELIVERY / "preservation_before.json")
    for path, expected in before["repository_files"].items():
        assert sha(Path(path).read_bytes()) == expected, path
    for path, expected in before["main_untracked"].items():
        assert sha((Path(before["main_root"]) / path).read_bytes()) == expected, path
    assert subprocess.run(["git", "diff", "--quiet", "HEAD"], check=False).returncode == 0
    by_state = Counter(f'{x["baseline"]}/D{x["decision"]:04d}' for x in strict)
    order_total = len({p["source_order"] for p in audited_prefixes.values()})
    classification_unknown = counts["classifications"]["UNKNOWN"]
    fit_unknown = counts["fit_relations"]["UNKNOWN"]
    handoff_denominators = dict(states=len(states), eligible_states=eligible_states, strict_states=len(by_state),
                                original_orders=order_total, components=2, all_pairs=total_pairs,
                                eligible_fit_evaluable=eligible - fit_unknown, strict_pairs=len(strict),
                                unselected_all_pairs=total_pairs - 1, unselected_eligible_pairs=eligible - 1,
                                unselected_strict_pairs=len(strict) - 1,
                                strict_pairs_in_other_states=len(strict) - by_state[f"{key[0]}/D{key[1]:04d}"],
                                other_strict_states=len(by_state) - 1, missing_states=0,
                                unknown_pairs=classification_unknown + fit_unknown)
    assert handoff["denominators"] == handoff_denominators
    source_rows = read(DELIVERY / "source_inventory.json")["exposure"]
    assert order_total == len(source_rows) == 3
    assert len({x["row"]["component"] for x in source_rows}) == 2
    assert all(x["row"]["JM_training_exposure"] == "EXPOSED_PER_FORMAL_RESERVATIONS_AND_C2_QA" for x in source_rows)
    result = dict(version="jm_c1_saved_fit_independent_qa_v1", actual_head=HEAD,
                  disposition="PASS_OFFLINE_ARCHIVE_REVIEW", execution_admission="NOT_READY",
                  delivery_manifest_sha256=sha(manifest_path.read_bytes()), manifest_files_checked=len(listed_paths),
                  preservation=dict(tracked_files=len(before["repository_files"]), locks=len(before["main_untracked"])),
                  enrollment=dict(states=len(states), d0_exclusions=3, nonpublic_index_rows=4,
                                  sources=order_total, components=2, independent_unseen=0),
                  freeze=dict(receipt_and_order="MATCH", timestamp_scope="LOCAL_RECEIPTS_NOT_EXTERNAL_ATTESTATION"),
                  totals=handoff_denominators, denominators=counts, prefixes=prefix_counts, strict_pairs_by_state=by_state,
                  strict_unselected=len(strict)-1, first_pair=first, first_prefix=audited_prefixes[key],
                  limits=["saved Fit/rectangle checks only", "no candidate or stability execution",
                          "new archive-prefix import and new execution admission not exercised"],
                  counters=dict(real_requests=0, orders=0, forks=0, candidate_regenerations=0,
                                prefix_replays=0, stability_solves=0, new_fit_evaluations=0), stop=True)
    print(json.dumps(result, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()

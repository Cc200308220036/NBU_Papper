"""Enumerate all disagreement roots on both training baselines."""
from semantic_pallet_planner.jev_select.contracts import DecisionContext, digest
from semantic_pallet_planner.jev_select.ebank import FAMILIES, PublicAtoms
from semantic_pallet_planner.jev_select.ebank.atoms import CONDITIONS
from semantic_pallet_planner.jev_select.ebank.mining import contrast
from semantic_pallet_planner.jev_select.ebank.pool_train import read, require
from semantic_pallet_planner.jev_select.tier_e.reporting import write_json

from e5a_runtime import STUDENT, TEACHER, Continuations, decisions, start_key


def classify(context, student, teacher, generator):
    state, criteria = context["model_state"], context["criteria"]
    atoms = PublicAtoms(state, criteria, generator)
    conditions = atoms.conditions()
    differences = {family: atoms.utility(family, teacher) - atoms.utility(family, student)
                   for family in FAMILIES if CONDITIONS[family] in conditions}
    return atoms, differences


def roots_on_baselines(engine):
    baselines, roots = {}, {}
    for policy in (STUDENT, TEACHER):
        baseline, run, checkpoints = engine.baseline(policy)
        baselines[policy] = baseline
        for event in decisions(run):
            if event["route"] != "CHOICE_REQUIRED":
                continue
            context = DecisionContext.from_dict(event["context"])
            student, teacher = (engine.label(arm, context) for arm in (STUDENT, TEACHER))
            if student == teacher:
                continue
            key = start_key(event)
            if key not in roots:
                roots[key] = (event, checkpoints[key], student, teacher, [])
            roots[key][-1].append(policy)
    return baselines, roots


def fork(engine, cid, band, key, root):
    event, checkpoint, student, teacher, origins = root
    context = event["context"]
    atoms, diffs = classify(context, student, teacher, engine.generator)
    pairs, evidence = {}, {}
    for policy in (STUDENT, TEACHER):
        a = engine.branch(event, checkpoint, student, policy)
        b = engine.branch(event, checkpoint, teacher, policy)
        evidence[policy] = {"student": a, "teacher": b}
        pairs[policy] = contrast(a, b)
    criteria = context["criteria"]
    switch = "SAME_BOX_REPOSE" if criteria[student]["pick_object"] == criteria[teacher]["pick_object"] else "CROSS_BOX_SWITCH"
    return {"root": key, "cid": cid, "band": band, "origins": origins, "decision": event["decision_id"],
            "placed": atoms.count, "vector": atoms.vector(), "families": [f for f in diffs if diffs[f] > 1e-6],
            "utility_differences": diffs, "switch_type": switch, "student_label": student, "teacher_label": teacher,
            "state_digest": digest(event["before"]), "pool_digest": event["bundle"]["selectable_digest"],
            "mapping_digest": digest(context["display_mapping"]), "starting_public": {
                "model_state": context["model_state"], "criteria": criteria, "display_mapping": context["display_mapping"]},
            "pairs": pairs, "outcomes": evidence}


def mine(task, config, entry, directory, identity):
    cid, band = entry["component_id"], entry["band"]
    engine = Continuations(task, config)
    baselines, roots = roots_on_baselines(engine)
    print(f"{cid}: {len(roots)} unique disagreement roots, {sum(len(r[-1]) for r in roots.values())} appearances;"
          f" {4 * len(roots)} maximum continuation requests", flush=True)
    directory.mkdir(parents=True, exist_ok=True)
    rows, recovered = [], 0
    for key, root in roots.items():
        path = directory / f"{key}.json"
        if path.exists():
            saved = read(path)
            require(saved["identity"] == identity and saved["row"]["root"] == key,
                    "Fork checkpoint identity changed")
            rows.append(saved["row"])
            recovered += 1
            continue
        row = fork(engine, cid, band, key, root)
        temporary = path.with_suffix(".incomplete")
        write_json(temporary, {"identity": identity, "row": row})
        temporary.replace(path)
        rows.append(row)
    return {"baselines": baselines, "roots": len(roots), "fork_rows": rows, "recovered": recovered,
            "planned_items": entry["items"], "band": band, "executed": engine.executed, "reused": engine.reused}

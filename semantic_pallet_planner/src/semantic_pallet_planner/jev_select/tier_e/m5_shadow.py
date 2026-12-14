"""Visible-buffer shadows and deterministic successor pose proposals."""
from itertools import zip_longest

from semantic_pallet_planner.evaluation.geometry_oracle import TOL
from semantic_pallet_planner.evaluation.state import apply_candidate

from .m5_space import area

POSES_PER_BOX = 18
VALID_PER_BOX = 3


def item_record(obj):
    return {
        "item_id": obj["object_id"], "dimensions_mm": obj["dimensions_mm"],
        "mass_kg": obj["mass_kg"], "stackable": obj["stackable"],
        "top_load_limit_kg_synthetic": obj["max_top_load_kg"],
    }


def root_case(state):
    placed = [
        item_record(obj) | {
            "pose": obj["pose"], "oriented_size_mm": obj["oriented_size_mm"],
            "supported_load_kg": obj["current_top_load_kg"],
            "support_fractions": [
                {"item_id": edge["object_id"], "fraction": edge["fraction"]}
                for edge in obj["support_fractions"]
            ],
        }
        for obj in state["placed_objects"]
    ]
    return {"container": state["container"], "placed_items": placed,
            "available_items": [item_record(obj) for obj in state["available_objects"]]}


def shadow_case(case, criterion):
    root = {"pick_item_id": criterion["pick_object"], "pose": criterion["pose"],
            "oriented_size_mm": criterion["oriented_size_mm"]}
    return case | {"placed_items": apply_candidate(case, root),
                   "available_items": [obj for obj in case["available_items"] if obj["item_id"] != root["pick_item_id"]]}


def floor_anchors(space, length, width):
    for x0, x1, y0, y1 in space.empty_rectangles(0):
        if x1 - x0 < length or y1 - y0 < width:
            continue
        for x, y in ((x0, y0), (x1 - length, y1 - width), (x0, y1 - width), (x1 - length, y0)):
            yield x, y, 0.0


def top_anchors(placed, item, length, width, ceiling):
    eligible = [r for r in placed if r["item"]["stackable"]
                and r["item"]["top_load_limit_kg_synthetic"] > r["supported_load_kg"] + TOL
                and r["z1"] + item["dimensions"][2] <= ceiling]
    eligible.sort(key=lambda r: (r["z1"], -area((r["x0"], r["x1"], r["y0"], r["y1"])),
                                 r["x0"], r["y0"], r["item_id"]))
    # Sample centers across support faces before trying alignments of their edges.
    for r in eligible:
        yield (r["x0"] + r["x1"] - length) / 2, (r["y0"] + r["y1"] - width) / 2, r["z1"]
    for r in eligible:
        yield r["x0"], r["y0"], r["z1"]
        yield r["x1"] - length, r["y1"] - width, r["z1"]


def proposals(space, placed, item, earlier):
    streams = []
    for yaw in (0, 90):
        length, width = item["dimensions"][:2] if yaw == 0 else item["dimensions"][:2][::-1]
        prior = [(p["x_mm"] - length / 2, p["y_mm"] - width / 2, p["z_base_mm"])
                 for p in earlier if p["yaw_deg"] == yaw]
        for anchors in (floor_anchors(space, length, width),
                        top_anchors(placed, item, length, width, space.ceiling), prior):
            streams.append(oriented(anchors, length, width, yaw))
    seen = set()
    for batch in zip_longest(*streams):
        for pose in batch:
            if pose is not None and pose not in seen:
                seen.add(pose)
                yield pose


def oriented(anchors, length, width, yaw):
    for x, y, z in anchors:
        yield x, y, z, length, width, yaw


def leaf_criterion(candidate, placed):
    visible = candidate["visible"]
    changes = []
    for key, increment in candidate["load_increments"].items():
        support = placed[key]
        capacity = support["item"]["top_load_limit_kg_synthetic"]
        before = support["supported_load_kg"]
        changes.append({"max_top_load_kg": capacity, "before_top_load_kg": before,
                        "increment_top_load_kg": increment, "remaining_top_load_kg": capacity - before - increment})
    return {"pick_object": visible["pick_item_id"], "pose": visible["pose"],
            "oriented_size_mm": visible["oriented_size_mm"], "load_changes": changes}

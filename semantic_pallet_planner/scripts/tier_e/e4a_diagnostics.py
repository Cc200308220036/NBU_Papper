"""Same-state diagnostics on the monitored local_geometry replay."""
from __future__ import annotations

from collections import Counter, defaultdict
from itertools import pairwise

from semantic_pallet_planner.evaluation.geometry_oracle import TOL, bounds, support_rect

from e4a_policy import project, public_candidate, public_case, rank_roots, references, successors, surface

DIAGNOSTIC_K = 6


def exposed_tiles(box, blockers):
    xs = sorted({*box[:2], *(x for rect in blockers for x in rect[:2])})
    ys = sorted({*box[2:4], *(y for rect in blockers for y in rect[2:4])})
    for x0, x1 in pairwise(xs):
        for y0, y1 in pairwise(ys):
            if x1 - x0 <= TOL or y1 - y0 <= TOL:
                continue
            x, y = (x0 + x1) / 2, (y0 + y1) / 2
            if not any(a < x < b and c < y < d for a, b, c, d in blockers):
                yield x0, x1, y0, y1


def shares_edge(a, b):
    x_join = abs(a[1] - b[0]) <= TOL or abs(b[1] - a[0]) <= TOL
    y_join = abs(a[3] - b[2]) <= TOL or abs(b[3] - a[2]) <= TOL
    return (x_join and min(a[3], b[3]) - max(a[2], b[2]) > TOL
            or y_join and min(a[1], b[1]) - max(a[0], b[0]) > TOL)


def patch_areas(tiles):
    areas = []
    pending = list(tiles)
    while pending:
        stack = [pending.pop()]
        area = 0.0
        while stack:
            tile = stack.pop()
            area += (tile[1] - tile[0]) * (tile[3] - tile[2])
            neighbors = [other for other in pending if shares_edge(tile, other)]
            stack.extend(neighbors)
            for other in neighbors:
                pending.remove(other)
        areas.append(area)
    return areas


def fragmentation(case, reference_height):
    """Measure coplanar edge-connected components of exposed top rectangles."""
    by_height = defaultdict(list)
    boxes = [bounds(obj) for obj in case["placed_items"]]
    for box in boxes:
        if case["container"]["max_height_mm"] - box[5] + TOL < reference_height:
            continue
        blockers = [overlap for other in boxes if other[4] >= box[5] - TOL
                    if (overlap := support_rect(box, other))]
        level = next((height for height in by_height if abs(height - box[5]) <= TOL), box[5])
        by_height[level].extend(exposed_tiles(box, blockers))
    areas_by_height = [patch_areas(tiles) for tiles in by_height.values()]
    return {
        "coplanar_patch_count": sum(map(len, areas_by_height)),
        "coplanar_fragmentation_mm2": sum(sum(areas) - max(areas) for areas in areas_by_height if areas),
        "largest_coplanar_patch_mm2": max((max(areas) for areas in areas_by_height if areas), default=0.0),
    }


def root_diagnostic(event, generator_config):
    state = event["context"]["model_state"]
    criteria = event["context"]["criteria"]
    label = event["selection"]["selected_display_id"]
    case = public_case(state)
    refs = references(case)
    chosen = public_candidate(criteria[label])
    after = project(case, chosen)
    faces = surface(after, *refs)
    patches = fragmentation(after, refs[1])
    subject = chosen["pick_item_id"]
    low_candidate = chosen["pose"]["z_base_mm"] <= 1e-6
    raw_physical = {c["pick_object"] for c in criteria.values()}
    feasible_before = raw_physical - {subject}
    post_pool = successors(after, generator_config) if feasible_before else {}
    lost = sorted(name for name in feasible_before if not post_pool[name])
    recovered = set()
    fragment_gap = in_plane_gap = 0.0
    for alternative in rank_roots(criteria)[:DIAGNOSTIC_K]:
        if alternative == label:
            continue
        candidate = public_candidate(criteria[alternative])
        branch = project(case, candidate)
        # Compare spatial fragmentation under same-box placements.
        if candidate["pick_item_id"] == subject:
            alt_faces = surface(branch, *refs)
            # A candidate that simply hides exposed top area is not a remedy.
            if alt_faces["exposed_top_mm2"] >= faces["exposed_top_mm2"]:
                fragment_gap = max(fragment_gap, faces["off_dominant_level_mm2"] - alt_faces["off_dominant_level_mm2"])
                alt_patches = fragmentation(branch, refs[1])
                in_plane_gap = max(in_plane_gap, patches["coplanar_fragmentation_mm2"] - alt_patches["coplanar_fragmentation_mm2"])
        missing = set(lost) - recovered
        # A jointly chosen alternate first action can rescue by placing the
        # blocked box first, or by preserving its physical successor.
        if candidate["pick_item_id"] in missing:
            recovered.add(candidate["pick_item_id"])
        missing -= recovered
        if missing:
            generated = successors(branch, generator_config)
            recovered.update(name for name in missing if generated[name])
    box = after["placed_items"][-1]
    return {
        "decision": event["decision_id"].rsplit("_", 1)[-1],
        "choice": label,
        "root_boxes_visible": len(case["available_items"]),
        "reference_visible_mass_kg": refs[0],
        "reference_visible_height_mm": refs[1],
        "floor_nonstackable": low_candidate and not box["stackable"],
        "floor_weak": low_candidate and box["stackable"] and box["top_load_limit_kg_synthetic"] < refs[0],
        "lost_aliases": lost,
        "recoverable_aliases": sorted(recovered),
        "same_box_fragmentation_excess_mm2": fragment_gap,
        "same_box_coplanar_excess_mm2": in_plane_gap,
        **faces, **patches,
    }


def baseline_diagnostic(events, generator_config):
    rows = [root_diagnostic(e, generator_config) for e in events if e["action"] is not None]
    terminal = events[-1] if events else {}
    rejections = Counter()
    for row in (terminal.get("bundle") or {}).get("generation_counts", []):
        rejections.update(row.get("rejections", {}))
    context = terminal.get("context")
    terminal_surface = None
    if terminal.get("route") == "STOP_NO_PHYSICAL_CANDIDATE" and context:
        case = public_case(context["model_state"])
        refs = references(case)
        terminal_surface = surface(case, *refs) | fragmentation(case, refs[1])
    return {
        "committed_step_count": len(rows),
        "floor_nonstackable_placements": sum(r["floor_nonstackable"] for r in rows),
        "floor_weak_placements": sum(r["floor_weak"] for r in rows),
        "visible_box_block_steps": sum(bool(r["lost_aliases"]) for r in rows),
        "visible_box_block_events": sum(len(r["lost_aliases"]) for r in rows),
        "top6_recoverable_steps": sum(bool(r["recoverable_aliases"]) for r in rows),
        "top6_recoverable_events": sum(len(r["recoverable_aliases"]) for r in rows),
        "multi_top_level_steps": sum(r["top_levels"] > 1 for r in rows),
        "avoidable_fragmentation_steps": sum(r["same_box_fragmentation_excess_mm2"] > 0 for r in rows),
        "coplanar_fragmented_steps": sum(r["coplanar_fragmentation_mm2"] > TOL for r in rows),
        "avoidable_coplanar_fragmentation_steps": sum(r["same_box_coplanar_excess_mm2"] > TOL for r in rows),
        "terminal_surface": terminal_surface,
        "terminal_generator_rejections": dict(rejections),
        "steps": rows,
    }

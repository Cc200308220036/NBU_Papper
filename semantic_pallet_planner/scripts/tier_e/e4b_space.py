"""Axis-aligned empty rectangles and public one-step space features."""
from math import prod

from semantic_pallet_planner.evaluation.geometry_oracle import TOL, bounds, support_rect


def area(rect):
    return (rect[1] - rect[0]) * (rect[3] - rect[2])


def intersection(a, b):
    return support_rect((*a[:4], 0, 0), (*b[:4], 0, 0))


def split(rect, blocker):
    cut = intersection(rect, blocker)
    if cut is None:
        return (rect,)
    x0, x1, y0, y1 = rect
    a, b, c, d = cut
    return tuple(r for r in ((x0, a, y0, y1), (b, x1, y0, y1),
                             (x0, x1, y0, c), (x0, x1, d, y1)) if area(r) > TOL)


def contains(a, b):
    return a[0] <= b[0] and a[1] >= b[1] and a[2] <= b[2] and a[3] >= b[3]


def maximal_empty(frame, blockers):
    result = (frame,)
    for blocker in blockers:
        next_rects = {r for old in result for r in split(old, blocker)}
        maximal = []
        for rect in sorted(next_rects, key=lambda r: (-area(r), r)):
            if not any(contains(other, rect) for other in maximal):
                maximal.append(rect)
        result = tuple(maximal)
    return result


def edge_contact(a, b):
    x = max(0, min(a[1], b[1]) - max(a[0], b[0]))
    y = max(0, min(a[3], b[3]) - max(a[2], b[2]))
    if abs(a[0] - b[1]) <= TOL or abs(a[1] - b[0]) <= TOL:
        return y
    if abs(a[2] - b[3]) <= TOL or abs(a[3] - b[2]) <= TOL:
        return x
    return 0


class Space:
    def __init__(self, container, placed):
        half_x, half_y = container["length_mm"] / 2, container["width_mm"] / 2
        self.frame = (-half_x, half_x, -half_y, half_y)
        self.area = area(self.frame)
        self.ceiling = container["max_height_mm"]
        self.boxes = tuple(bounds(obj) for obj in placed)
        self.height = max((b[5] for b in self.boxes), default=0)
        self.volume = sum(prod(obj["oriented_size_mm"]) for obj in placed)
        self.empty = {}

    def empty_rectangles(self, z):
        if z not in self.empty:
            self.empty[z] = maximal_empty(self.frame, (b for b in self.boxes if b[4] <= z + TOL < b[5]))
        return self.empty[z]

    def retained(self, box):
        # Maximal rectangles before inserting the root cover every feasible
        # empty rectangle. Split each by the root and take the largest child.
        layer = max((area(r) for base in self.empty_rectangles(box[4])
                     for r in split(base, box)), default=0)
        floor = layer if box[4] <= TOL else max((area(r) for r in self.empty_rectangles(0)), default=0)
        return floor / self.area, layer / self.area

    def contacts(self, box):
        wall = ((box[3] - box[2]) * (int(abs(box[0] - self.frame[0]) <= TOL) + int(abs(box[1] - self.frame[1]) <= TOL))
                + (box[1] - box[0]) * (int(abs(box[2] - self.frame[2]) <= TOL) + int(abs(box[3] - self.frame[3]) <= TOL)))
        perimeter = 2 * (box[1] - box[0] + box[3] - box[2])
        side = flat = 0.0
        for other in self.boxes:
            shared = edge_contact(box, other)
            if min(box[5], other[5]) - max(box[4], other[4]) > TOL:
                side += shared
            if abs(box[5] - other[5]) <= TOL:
                flat += shared
        return min(1, (wall + side) / perimeter), min(1, flat / perimeter)

    def envelope(self, box):
        all_boxes = (*self.boxes, box)
        length = max(b[1] for b in all_boxes) - min(b[0] for b in all_boxes)
        width = max(b[3] for b in all_boxes) - min(b[2] for b in all_boxes)
        height = max(self.height, box[5])
        volume = self.volume + area(box) * (box[5] - box[4])
        return volume / (length * width * height), (height - self.height) / self.ceiling

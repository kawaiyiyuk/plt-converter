"""Prove when deleting one rectangular source cannot introduce a new candidate.

Compact recognition only needs the first occurrence of each shell. The full
polygonizer still supplies every new shell, its coordinates and discovery order.
"""
from bisect import bisect_left
from collections import defaultdict

from shapely import STRtree
from shapely.errors import GEOSException
from shapely.ops import unary_union


def _axis_segment(a, b):
    if a[0] == b[0] and a[1] != b[1]:
        return (0, a[0]), min(a[1], b[1]), max(a[1], b[1])
    if a[1] == b[1] and a[0] != b[0]:
        return (1, a[1]), min(a[0], b[0]), max(a[0], b[0])
    return None


def rectangle_sides(line):
    if line is None or len(line.coords) not in (5, 6) or not line.is_ring:
        return None
    points = list(line.coords)
    vertices = [p for p, q in zip(points, points[1:]) if p != q]
    if len(vertices) != 4:
        return None
    sides = [_axis_segment(p, vertices[(i + 1) % 4]) for i, p in enumerate(vertices)]
    return sides if all(sides) else None


def _covered(lo, hi, spans):
    end = lo
    for start, stop in spans:
        if start > end:
            break
        end = max(end, stop)
        if end >= hi:
            return True
    return False


class RectangularExclusions:
    def __init__(self, available, path_ids, path_tree, faces, filled_parts, roots, known, borrows_edge, eps):
        self.available = available
        self.path_ids = path_ids
        self.path_tree = path_tree
        self.faces = list(faces.geoms)
        self.parts = filled_parts
        self.known = known
        self.borrows_edge = borrows_edge
        self.eps = eps
        self.part_for_face = {}
        self.part_tree = STRtree(filled_parts)
        # Index both sides of each atomic-face edge, including interior rings.
        # A side with only one face borders the unbounded exterior.
        edges = defaultdict(lambda: defaultdict(list))
        for index, face in enumerate(self.faces):
            for ring in [face.exterior, *face.interiors]:
                coords = list(ring.coords)
                for a, b in zip(coords, coords[1:]):
                    segment = _axis_segment(a, b)
                    if segment:
                        row, lo, hi = segment
                        edges[row][(lo, hi)].append(index)
        self.rows = {row: sorted((lo, hi, ids) for (lo, hi),ids in items.items()) for row,items in edges.items()}
        # A retained root sharing a boundary will keep rejecting this full part
        # for any deletion except that root's own paths.
        tree = STRtree([r['poly'] for r in roots])
        self.recheck = defaultdict(set)
        self.unresolved = set()
        for i,part in enumerate(filled_parts):
            if known(part):
                continue
            boundary = part.boundary
            for j in tree.query(boundary):
                root = roots[j]
                if (not part.equals(root['poly']) and
                        boundary.intersection(root['poly'].boundary).length > eps):
                    for pid in root['source_ids']:
                        self.recheck[pid].add(i)
                    break
            else:
                self.unresolved.add(i)

    def _lost_faces(self, pid, line, sides):
        x0, y0, x1, y1 = line.bounds
        spans = defaultdict(list)
        for j in self.path_tree.query(line):
            other = self.path_ids[j]
            if other == pid:
                continue
            coords = list(self.available[other].coords)
            for a, b in zip(coords, coords[1:]):
                if (a == b or max(a[0], b[0]) < x0 or min(a[0], b[0]) > x1
                        or max(a[1], b[1]) < y0 or min(a[1], b[1]) > y1):
                    continue
                segment = _axis_segment(a, b)
                if not segment:
                    return None  # oblique intersections can change GEOS rounding
                row, lo, hi = segment
                spans[row].append((lo, hi))
        neighbors = defaultdict(set)
        for row, start, end in sides:
            retained = sorted(spans[row])
            items = self.rows.get(row, [])
            first = bisect_left(items, (start,))
            # A noded edge crossing a removed endpoint cannot be certified.
            if first and items[first - 1][1] > start:
                return None
            for i in range(first, len(items)):
                lo, hi, ids = items[i]
                if lo >= end:
                    break
                if hi > end or len(ids) > 2:
                    return None
                if _covered(lo, hi, retained):
                    continue
                left, right = ids[0], ids[1] if len(ids) == 2 else -1
                neighbors[left].add(right)
                neighbors[right].add(left)
        # Only previously bounded faces that can now reach the exterior vanish.
        lost = {-1}
        queue = [-1]
        while queue:
            for i in neighbors[queue.pop()]:
                if i not in lost:
                    lost.add(i)
                    queue.append(i)
        lost.remove(-1)
        return lost

    def redundant(self, pid, sides, uncovered):
        excluded = frozenset((pid,))
        line = self.available[pid]
        try:
            lost = self._lost_faces(pid, line, sides)
            if lost is None:
                return False
            changes = defaultdict(list)
            for i in sorted(lost):
                if i not in self.part_for_face:
                    matches = self.part_tree.query(self.faces[i].representative_point(), predicate='within')
                    if len(matches) != 1 or not self.parts[matches[0]].covers(self.faces[i]):
                        return False
                    self.part_for_face[i] = int(matches[0])
                changes[self.part_for_face[i]].append(self.faces[i])
            for index in self.unresolved | self.recheck.get(pid, set()) | changes.keys():
                part = self.parts[index]
                if index in changes:
                    part = part.difference(unary_union(changes[index]))
                if not part.is_valid or part.geom_type not in ('Polygon','MultiPolygon'):
                    return False
                for poly in getattr(part, 'geoms', [part]):
                    if poly.is_empty or self.known(poly) or self.borrows_edge(poly, excluded):
                        continue
                    # Only use an unchanged full part for this numerical test.
                    # A new or possibly accepted shell must use the reference.
                    if index in changes or uncovered(poly.boundary) <= self.eps:
                        return False
            return True
        except GEOSException:
            return False

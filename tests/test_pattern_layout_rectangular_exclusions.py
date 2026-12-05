"""The empty exterior must reach exactly the faces lost by a rectangle exclusion."""
import random
import unittest
from unittest.mock import patch

from shapely import STRtree
from shapely.geometry import LineString, Polygon, box
from shapely.ops import polygonize_full, unary_union

from app.services.pattern_layout.independent_shells import polygon_parts
from app.services.pattern_layout.rectangular_exclusion import RectangularExclusions, rectangle_sides
from app.services.pattern_layout_api import recognize_source


def polygonize(lines):
    faces, _, _, _ = polygonize_full(unary_union(lines))
    return faces, unary_union([Polygon(face.exterior) for face in faces.geoms])


class RectangularExclusionTests(unittest.TestCase):
    def test_exterior_reachability_matches_full_polygonizer(self):
        # Nested rings, crossing lines, partly coincident sides, duplicates, holes,
        # and point contacts exercise both sides of the planar subdivision.
        rng = random.Random(7690)
        rectangles = [box(0, 0, 20, 20), box(2, 2, 18, 18), box(0, 0, 20, 20)]
        for _ in range(35):
            x, y = rng.randrange(20), rng.randrange(20)
            rectangles.append(box(x, y, x + rng.randrange(1, 5), y + rng.randrange(1, 5)))
        lines = [LineString(r.exterior) for r in rectangles]
        lines += [LineString([(i, -4), (i, 9)]) for i in range(4, 19, 2)]
        lines += [LineString([(-2, i), (10, i), (-2, i)]) for i in range(0, 14, 2)]
        ids = tuple(range(len(lines)))
        faces, full = polygonize(lines)
        checks = RectangularExclusions(dict(zip(ids, lines)), ids, STRtree(lines), faces,
                                      polygon_parts(full), [], lambda p: False, lambda p, e: False, 1e-9)
        checked = 0
        for index, rect in enumerate(rectangles):
            sides = rectangle_sides(lines[index])
            self.assertTrue(sides)
            lost = checks._lost_faces(index, lines[index], sides)
            if lost is None:
                continue
            _, reference = polygonize(lines[:index] + lines[index + 1:])
            self.assertTrue(full.difference(unary_union([checks.faces[i] for i in lost])).equals(reference))
            checked += 1
        self.assertGreaterEqual(checked, 30)


    def test_oblique_intersections_use_reference(self):
        rect = LineString(box(0, 0, 5, 5).exterior)
        lines = [rect, LineString([(-1, 1), (6, 4)])]
        faces, full = polygonize(lines)
        checks = RectangularExclusions(dict(enumerate(lines)), (0, 1), STRtree(lines), faces,
                                      polygon_parts(full), [], lambda p: True, lambda p, e: False, 1e-9)
        self.assertFalse(checks.redundant(0, rectangle_sides(rect), lambda p: 0))


    def test_dense_dashes_keep_full_recognition_result_and_order(self):
        commands = ['IN', 'SP1', 'PU0,50', 'PD5000,50']
        for i in range(45):
            x = i * 100
            commands += [f'PU{x},20', f'PD{x + 60},20,{x + 60},80,{x},80,{x},20']
        commands += ['PU0,2000', 'PD6000,2000,6000,7000,0,7000,0,2000',
                     'PU2000,7000', 'PD2000,5000,4000,5000,4000,7000']
        raw = (';'.join(commands) + ';').encode()
        options = dict(include_research_audits=False, include_full_support_audit=False)
        with patch.object(RectangularExclusions, 'redundant', return_value=False):
            reference = recognize_source(raw, **options)
        decisions = []
        original = RectangularExclusions.redundant
        def observe(instance, *args):
            decisions.append(original(instance, *args))
            return decisions[-1]
        with patch.object(RectangularExclusions, 'redundant', observe):
            actual = recognize_source(raw, **options)
        self.assertEqual(actual, reference)
        self.assertTrue(any(decisions))


    def test_newly_exposed_shell_requires_reference_reconstruction(self):
        outer = LineString(box(1, 0, 3, 4).exterior)
        left = LineString(box(0, 1, 1, 3).exterior)
        lines = [outer, left]
        faces, full = polygonize(lines)
        checks = RectangularExclusions(dict(enumerate(lines)), (0, 1), STRtree(lines), faces,
                                      polygon_parts(full), [], lambda p: p.equals(full), lambda p, e: False, 1e-9)
        self.assertFalse(checks.redundant(0, rectangle_sides(outer), lambda p: 0))
        self.assertFalse(checks.redundant(1, rectangle_sides(left), lambda p: 0))

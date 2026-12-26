import math
import unittest

from shapely import LineString, hausdorff_distance, union_all

from app.services.pdf_mixed_visibility import _trace_components, _UncertainScanOutline


_WIDTH, _HEIGHT = 310, 220
_RUN = 8
_OUTLINE = [(30, 30), (260, 30), (260, 180), (30, 180), (30, 30)]


def _mask(lines, block):
    dark = bytearray(_WIDTH * _HEIGHT)
    for points in lines:
        for (x0, y0), (x1, y1) in zip(points, points[1:]):
            length = max(abs(x1 - x0), abs(y1 - y0))
            for pos in range(length + 1):
                x = round(x0 + pos * (x1 - x0) / length)
                y = round(y0 + pos * (y1 - y0) / length)
                for dy in range(-2, 3):
                    for dx in range(-2, 3):
                        if math.hypot(dx, dy) <= 2.5:
                            dark[(y + dy) * _WIDTH + x + dx] = 1
    left, top, right, bottom = block
    for y in range(top, bottom):
        dark[y * _WIDTH + left:y * _WIDTH + right] = b'\1' * (right - left)
    return dark


def _trace(lines, block):
    dark = _mask(lines, block)
    scan = dark.translate(bytes([255, 0]) + bytes(254))
    return _trace_components(dark.copy(), dark, _WIDTH, _HEIGHT, _RUN, scan)[0]


class PdfScanJunctionsTest(unittest.TestCase):
    def test_compact_crossing_preserves_every_measured_arm_and_closed_outline(self):
        crossing = [(191, 90), (291, 90)]
        lines = [_OUTLINE, crossing]
        paths = _trace(lines, (255, 85, 266, 96))
        actual = union_all([LineString(path) for path in paths])
        expected = union_all([LineString(line) for line in lines])
        self.assertLessEqual(actual.hausdorff_distance(expected), 3.5)
        self.assertEqual((len(actual.boundary.geoms), actual.geom_type), (2, 'MultiLineString'))

    def test_asymmetric_t_junction_keeps_through_line_inside_visible_ink(self):
        branch = [(191, 90), (260, 90)]
        lines = [_OUTLINE, branch]
        paths = _trace(lines, (250, 84, 263, 97))
        actual = union_all([LineString(path) for path in paths])
        expected = union_all([LineString(line) for line in lines])
        self.assertLessEqual(actual.hausdorff_distance(expected), 3.5)
        self.assertEqual(len(actual.boundary.geoms), 2)

    def test_t_junction_uses_the_measured_axes_instead_of_the_thinned_join(self):
        lines = [_OUTLINE, [(191, 90), (260, 90)]]
        paths = _trace(lines, (249, 77, 264, 92))
        actual = union_all([LineString(path) for path in paths])
        expected = union_all([LineString(line) for line in lines])
        self.assertLess(hausdorff_distance(actual, expected, densify=0.1), 3.5)
        joins = {path[0] for path in paths} & {path[-1] for path in paths}
        self.assertTrue(any(math.dist(point, (260, 90)) <= 1.0 for point in joins), paths)

    def test_corner_with_a_third_arm_cannot_emit_a_dark_solid_cap_as_a_branch(self):
        lines = [_OUTLINE, [(210, 80), (260, 30)]]
        with self.assertRaises(_UncertainScanOutline):
            _trace(lines, (259, 27, 268, 36))

    def test_ambiguous_corner_stays_rejected_with_independent_small_ring(self):
        ring = [(120, 100), (141, 100), (141, 120), (120, 120), (120, 100)]
        with self.assertRaises(_UncertainScanOutline):
            _trace([_OUTLINE, ring], (255, 25, 266, 36))

    def test_wide_solid_cover_stays_rejected_even_with_crossed_strokes(self):
        crossing = [(191, 90), (291, 90)]
        with self.assertRaises(_UncertainScanOutline):
            _trace([_OUTLINE, crossing], (240, 65, 281, 116))

    def test_open_multiway_network_keeps_all_arms_without_connecting_across_gaps(self):
        lines = [[(20, 100), (290, 100)], [(150, 10), (150, 205)], [(60, 10), (240, 190)]]
        paths = _trace(lines, (146, 96, 155, 105))
        actual = union_all([LineString(path) for path in paths])
        expected = union_all([LineString(line) for line in lines])
        self.assertLessEqual(actual.hausdorff_distance(expected), 3.5)
        # GEOS boundary 还计入三叉点；逐笔检查只有六个真实端头。
        from collections import Counter
        ends = Counter(pt for path in paths for pt in (path[0], path[-1]))
        self.assertEqual(sum(degree == 1 for degree in ends.values()), 6)
        self.assertTrue(all(min(math.dist(tip, point) for tip, degree in ends.items() if degree == 1) < 3
                            for line in lines for point in line))

    def test_open_line_and_unverifiable_logo_do_not_prove_a_junction(self):
        with self.assertRaises(_UncertainScanOutline):
            _trace([[(20,100),(150,100),(150,205)]], (145,95,156,106))

    def test_offset_branch_near_corner_cannot_shift_the_cut(self):
        from shapely import hausdorff_distance
        for branch, block in (
            ([(210, 80), (260, 30)], (253, 29, 262, 38)),
            ([(260, 30), (265, 10)], (259, 23, 276, 40)),
            ([(260, 30), (265, 10)], (259, 23, 274, 38)),
        ):
            with self.subTest(block=block):
                lines = [_OUTLINE, branch]
                try:
                    strokes = _trace(lines, block)
                except _UncertainScanOutline:
                    continue
                actual = union_all([LineString(path) for path in strokes])
                expected = union_all([LineString(line) for line in lines])
                self.assertLess(hausdorff_distance(actual, expected, densify=.1) * 25.4/96, 1)
                self.assertEqual(len(expected.boundary.geoms), len(actual.boundary.geoms))

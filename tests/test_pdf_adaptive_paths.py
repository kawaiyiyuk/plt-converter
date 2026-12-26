import math
import tempfile
import unittest

import pymupdf as fitz
from shapely import LineString, Point

from app.services.pdf_to_plt import convert_pdf_to_plt, inspect_pdf
from app.services.plt_parser import parse_plt


def pdf_stream(data, size=1500):
    with fitz.open() as doc:
        page = doc.new_page(width=size, height=size)
        stream = doc.get_new_xref()
        doc.update_object(stream, '<<>>')
        doc.update_stream(stream, data)
        page.set_contents(stream)
        return doc.tobytes(deflate=True)


def plotted(data, simple=False):
    blob, _ = convert_pdf_to_plt(data, dict(simple_mode=simple, allow_plain_fallback=True),
                                 independent_tool=True, merge_over_limit=True)
    return [LineString([(p['x']/40, p['y']/40) for p in path['points']])
            for path in parse_plt(blob)['shapes']]


class AdaptivePathsTest(unittest.TestCase):
    def test_curve_accuracy_and_preflight(self):
        for width in (30, 300, 500):
            end = width * 72 / 25.4 + 20
            data = pdf_stream(f'20 20 m 20 {end} {end} {end} {end} 20 c S'.encode())
            with tempfile.TemporaryDirectory() as tmp:
                count = inspect_pdf(data, tmp, 'c', independent_tool=True)[0]['preflight']['vector_segment_upper_bound']
            for simple in (True, False):
                path, = plotted(data, simple)
                self.assertEqual(count, sum(a != b for a, b in zip(path.coords, list(path.coords)[1:])))
                for i in range(1001):
                    t = i/1000
                    x = 20 * 25.4/72 + width * (3*t*t - 2*t*t*t)
                    y = 20 * 25.4/72 + width * 3*t*(1-t)
                    self.assertLess(Point(x, y).distance(path), .225)

    def test_collinear_cubic_and_linear_bytes_equal_at_old_limit(self):
        def sample(cubic):
            parts = []
            for i in range(25001):
                x, y = 5 + i % 225 * 5, 5 + i // 225 * 5
                op = f'{x+1} {y} {x+2} {y} {x+3} {y} c' if cubic else f'{x+3} {y} l'
                parts.append(f'{x} {y} m {op} S\n')
            return pdf_stream(''.join(parts).encode())

        line, curve = sample(False), sample(True)
        with tempfile.TemporaryDirectory() as tmp:
            count = inspect_pdf(curve, tmp, 'c', independent_tool=True)[0]['preflight']['vector_segment_upper_bound']
        self.assertEqual(count, 25001)
        def export(src):
            return convert_pdf_to_plt(src, dict(simple_mode=True), independent_tool=True, merge_over_limit=True)[0]
        self.assertEqual(export(curve), export(line))

    def test_closed_curve_and_backtrack_are_not_collapsed(self):
        loop, = plotted(pdf_stream(b'70 60 m 110 140 10 140 70 60 c S'))
        self.assertTrue(loop.is_ring)
        line, = plotted(pdf_stream(b'100 100 m 400 100 0 100 200 100 c S'))
        self.assertGreater(line.length, 150*25.4/72)

    def test_crowded_strokes_recover_at_a_bounded_physical_error(self):
        import os
        from unittest.mock import patch
        # 80 unique cubics exceed 1,000 segments at the initial tolerance.
        data = pdf_stream(''.join(f'18 {y} m 24 {y+210} 234 {y+24} 252 {y} c S\n'
                                  for y in range(50, 130)).encode())
        with patch.dict(os.environ, {'PDF_MAX_OUTPUT_SEGMENTS': '1000'}):
            result = plotted(data)
        self.assertEqual(len(result), 80)
        for y, line in enumerate(result, 50):
            for i in range(101):
                t = i/100
                s = 1 - t
                x0 = 18*s**3 + 72*t*s*s + 702*t*t*s + 252*t**3
                y0 = y + 630*t*s*s + 72*t*t*s
                self.assertLess(Point(x0*25.4/72, y0*25.4/72).distance(line), 1.0)

    def test_seam_analysis_does_not_see_a_dashed_gap(self):
        from app.services.pdf_layout_optimizer import _extract_vector_segments
        with fitz.open('pdf', pdf_stream(b'[18 18] 0 d 18 90 m 234 90 l S')) as doc:
            paths = _extract_vector_segments(doc, fitz, exact_clips=True)[1][0]
            self.assertEqual(len(paths), 6)
            self.assertAlmostEqual(sum(math.dist(a,b) for a,b in paths), 108)

    def test_fill_stroke_curve_does_not_gain_a_second_dashed_contour(self):
        ops = b'18 18 m 18 162 198 162 198 18 c B'
        full, = plotted(pdf_stream(ops))
        dashed, = plotted(pdf_stream(b'[18 18] 0 d ' + ops))
        self.assertTrue(full.equals(dashed))
        self.assertTrue(dashed.is_ring)

    def test_clipped_dash_cannot_leave_a_zero_length_cut(self):
        paths = plotted(pdf_stream(b'45 36 144 108 re W n [18 18] 9 d 18 90 m 234 90 l S'))
        self.assertEqual(len(paths), 4)
        self.assertTrue(all(path.length > 0 for path in paths))

    def test_near_tangent_intersections_are_measured_at_actual_cut(self):
        for h in (124.8, 124.9, 124.95):
            t = .5 - math.sqrt((125-h)/300)
            expected = (10 + 1000*(3*t*t-2*t**3))*25.4/72
            for op in ('S', 'f'):
                curve = f'10 50 m 10 150 1010 150 1010 50 c {op}'
                for mask in (False, True):
                    rect = f'0 {h} 1100 120 re'
                    ops = f'{curve} 1 g {rect} f' if mask else f'{rect} W n {curve}'
                    with self.subTest(level=h, op=op, mask=mask):
                        paths = plotted(pdf_stream(ops.encode()))
                        intersections = [x for path in paths for x, y in (path.coords[0], path.coords[-1])
                                         if abs(y-h*25.4/72)<.013]
                        self.assertTrue(intersections)
                        self.assertLess(abs(min(intersections)-expected), 1)
                        self.assertLess(abs(max(intersections)-(1020*25.4/72-expected)), 1)

    def test_black_frame_restores_the_meeting_point_on_white_strips(self):
        from app.services.pdf_layout_optimizer import _extract_vector_segments
        bars = b'0.3 w 1 g 1 G -1 -1 11 202 re B 190 -1 11 202 re B -1 -1 202 11 re B -1 190 202 11 re B '
        sides = b'0 G 10 10 m 190 10 l S 190 10 m 190 190 l S 190 190 m 10 190 l S 10 190 m 10 10 l S'
        for frame in (b'', sides, b'0 G 10 10 180 180 re S'):
            data = pdf_stream(b'1 100 m 199 100 l S ' + bars + frame, 200)
            with fitz.open('pdf', data) as doc:
                a,b = _extract_vector_segments(doc,fitz,exact_clips=True)[1][0][0]
                self.assertAlmostEqual(a[0], 10 if frame else 10.15, places=4)
                self.assertAlmostEqual(b[0], 190 if frame else 189.85, places=4)

    def test_white_stroke_does_not_produce_a_false_upper_bound(self):
        data = pdf_stream(b'10 80 m 150 80 l S 10 100 m 150 100 l S 1 G 20 w 50 70 m 50 110 l S')
        with tempfile.TemporaryDirectory() as tmp:
            result = inspect_pdf(data, tmp, 'p', independent_tool=True)[0]['preflight']
            self.assertIsNone(result['vector_segment_upper_bound'])

    def test_dashed_rectangle_invisible_before_first_dash_is_not_a_frame(self):
        data = pdf_stream(b'[0 1200] 0 d 10 10 180 180 re S',200)
        with tempfile.TemporaryDirectory() as tmp:
            result = inspect_pdf(data,tmp,'p',independent_tool=True)[0]['preflight']
            self.assertNotIn('frame_margins_mm', result)

    def test_dashed_outer_curve_and_distinct_inner_line(self):
        curve = b'18 18 m 18 162 198 162 198 18 c '
        line = b'90 50 m 162 50 l '
        actual = plotted(pdf_stream(b'[18 18] 0 d ' + curve + line + b'B'))
        expected = plotted(pdf_stream(curve + b'f [18 18] 0 d ' + line + b'S'))
        self.assertEqual(len(actual),3)
        self.assertTrue(all(a.equals(b) for a,b in zip(actual,expected)))

    def test_dashed_curve_near_tangent_intersection(self):
        curve = b'[1200 20] 0 d 10 50 m 10 150 1010 150 1010 50 c S '
        rect = b'0 124.8 1100 120 re '
        for ops in (rect+b'W n '+curve, curve+b'1 g '+rect+b'f'):
            paths = plotted(pdf_stream(ops))
            actual = [x for path in paths for x,y in (path.coords[0],path.coords[-1]) if abs(y-124.8*25.4/72)<.013]
            self.assertLess(abs(min(actual)-471.3046*25.4/72),1)
            self.assertLess(abs(max(actual)-(1020-471.3046)*25.4/72),1)

import contextlib
import math
import unittest
from unittest.mock import patch

import pymupdf as fitz

from app.services import pdf_dash_geometry as dash
from app.services.pdf_to_plt import convert_pdf_to_plt
from app.services.plt_parser import parse_plt


@contextlib.contextmanager
def vector_page(operators, *, width=320, height=320, rotation=0, crop=None, unit=None):
    with fitz.open() as document:
        page = document.new_page(width=width, height=height)
        page.draw_line((1, 1), (2, 2))
        document.update_stream(
            page.get_contents()[0], f'q 0 G 0 g 1 w {operators} Q'.encode('ascii')
        )
        if crop:
            page.set_cropbox(fitz.Rect(crop))
        if unit:
            document.xref_set_key(page.xref, 'UserUnit', str(unit))
        if rotation or unit:
            page.set_rotation(rotation)
            page = document.reload_page(page)
        yield document, page


class DashedPdfConversionTest(unittest.TestCase):
    def test_conversion_preserves_six_centerline_runs(self):
        with vector_page('[18 18] 0 d 18 90 m 234 90 l S') as (document, page):
            source = document.tobytes()
        for simple in (False, True):
            with self.subTest(simple=simple):
                result, _ = convert_pdf_to_plt(
                    source, {'simple_mode': simple}, independent_tool=True, merge_over_limit=True
                )
                shapes = parse_plt(result)['shapes']
                self.assertEqual(len(shapes), 6)
                self.assertEqual(
                    [abs(shape['points'][-1]['x'] - shape['points'][0]['x']) for shape in shapes],
                    [254] * 6,
                )

    def test_native_clip_does_not_restart_phase(self):
        ops = '45 36 140 108 re W n [18 18] 9 d 18 90 m 234 90 l S'
        with vector_page(ops) as (document, page):
            result, _ = convert_pdf_to_plt(document.tobytes(), independent_tool=True)
        shapes = parse_plt(result)['shapes']
        self.assertEqual(len(shapes), 4)
        self.assertEqual(
            [(shape['points'][0]['x'], shape['points'][-1]['x']) for shape in shapes],
            [(635, 889), (1143, 1397), (1651, 1905), (2159, 2413)],
        )


    def test_near_tangent_dash_clip_and_white_cover_keep_curve_endpoints(self):
        arch = '[1200 20] 0 d 10 50 m 10 150 1010 150 1010 50 c S '
        edge = 124.8
        rect = f'0 {edge} 1100 120 re '
        t = (1 - math.sqrt(1 - 4 * (edge - 50) / 300)) / 2
        left = 10 + 1000 * t * t * (3 - 2 * t)
        right = 1020 - left
        for operators, indices in (
            (rect + 'W n ' + arch, ((0, 0), (0, -1))),
            (arch + '1 g ' + rect + 'f', ((0, -1), (-1, 0))),
        ):
            with vector_page(operators, width=1100) as (document, _):
                source = document.tobytes()
            for simple in (False, True):
                with self.subTest(operators=operators, simple=simple):
                    result, _ = convert_pdf_to_plt(
                        source, {'simple_mode': simple}, independent_tool=True
                    )
                    shapes = parse_plt(result)['shapes']
                    self.assertEqual(len(shapes), 1 if operators.startswith(rect) else 2)
                    for expected, (shape, point) in zip((left, right), indices):
                        actual = shapes[shape]['points'][point]['x'] * 72 / 1016
                        self.assertLess(abs(expected - actual) * 25.4 / 72, 0.35)


def extracted_runs(page, *, compact=True):
    drawings = (page.get_cdrawings if compact else page.get_drawings)(extended=True)
    sources = dash.dash_sources(page, drawings, fitz)
    return [
        list(dash.dash_paths(drawing, sources, fitz))
        for drawing in drawings if dash.has_dash(drawing)
    ]


def rounded_paths(runs):
    return [[(round(point.x, 5), round(point.y, 5)) for point in path] for path in runs]


class DashGeometryTest(unittest.TestCase):
    def test_nonuniform_transform_and_restart_at_touching_moveto(self):
        ops = '2 0 0 3 0 0 cm [10 5] 2 d 20 80 m 28 80 l 28 87 l 38 87 l 38 87 m 58 87 l S'
        with vector_page(ops) as (_, page):
            for compact in (True, False):
                with self.subTest(compact=compact):
                    self.assertEqual(rounded_paths(extracted_runs(page, compact=compact)[0]), [
                        [(40, 80), (56, 80)],
                        [(56, 65), (56, 59), (72, 59)],
                        [(76, 59), (92, 59)],
                        [(102, 59), (116, 59)],
                    ])

    def test_skip_counts_native_moves_including_a_zero_length_subpath(self):
        ops = (
            '[5 5] 1 d 20 50 m 30 50 l 30 50 m 40 50 l '
            '80 80 m 80 80 l 50 80 m 70 80 l S'
        )
        with vector_page(ops) as (_, page):
            drawings = page.get_cdrawings()
            sources = dash.dash_sources(page, drawings, fitz)
            runs = dash.dash_paths(drawings[0], sources, fitz, skip_subpaths=frozenset({0, 3}))
            self.assertEqual(rounded_paths(runs), [
                [(30, 270), (34, 270)], [(39, 270), (40, 270)],
            ])

    def test_refiner_receives_unrotated_affine_coordinates(self):
        ops = '3 0 0 1 10 0 cm [500 20] 0 d 10 30 m 30 40 50 20 70 30 c S'
        with vector_page(ops, rotation=90) as (_, page):
            drawings = page.get_cdrawings()
            sources = dash.dash_sources(page, drawings, fitz)
            def refine(x0, y0, x1, y1):
                self.assertGreaterEqual(x0, 40)
                self.assertLessEqual(x1, 220)
                self.assertGreaterEqual(y0, 280)
                self.assertLessEqual(y1, 300)
                return x0 <= 100 <= x1

            normal, = dash.dash_paths(drawings[0], sources, fitz)
            fine, = dash.dash_paths(drawings[0], sources, fitz, refine=refine)
            near = [(a, b) for a, b in zip(fine, fine[1:]) if a.x <= 100 <= b.x]
            self.assertGreater(len(fine), len(normal))
            self.assertTrue(near)
            for start, end in near:
                self.assertLessEqual(math.dist(start, end) * 25.4 / 72, 0.35)
            self.assertEqual((fine[0], fine[-1]), (normal[0], normal[-1]))

    def test_closed_path_retains_direction_and_phase_through_closing_edge(self):
        with vector_page('[15 5] 3 d 20 30 10 10 re S') as (_, page):
            self.assertEqual(rounded_paths(extracted_runs(page)[0]), [
                [(20, 290), (30, 290), (30, 288)],
                [(30, 283), (30, 280), (20, 280), (20, 282)],
                [(20, 287), (20, 290)],
            ])

    def test_negative_and_odd_phases_match_rendered_stroke(self):
        cases = {
            ('10 5', -17): [(0, 12), (17, 27), (32, 40)],
            ('10 5 2', -18): [(0, 11), (16, 18), (28, 33), (35, 40)],
            ('10 5 2', 29): [(3, 5), (15, 20), (22, 32), (37, 39)],
        }
        for (pattern, phase), expected in cases.items():
            with self.subTest(pattern=pattern, phase=phase), vector_page(
                f'[{pattern}] {phase} d 20 40 m 60 40 l S'
            ) as (_, page):
                paths = extracted_runs(page)[0]
                self.assertEqual([(path[0].x - 20, path[-1].x - 20) for path in paths], expected)
                pixels = page.get_pixmap(
                    matrix=fitz.Matrix(8, 8), clip=fitz.Rect(20, 279.75, 60, 280.25),
                    colorspace=fitz.csGRAY,
                )
                row = pixels.samples[pixels.width:2 * pixels.width]
                for index, shade in enumerate(row):
                    x = (index + 0.5) / 8
                    self.assertEqual(shade < 128, any(start < x < end for start, end in expected))

    def test_zero_intervals_preserve_ink_and_visible_dots(self):
        ops = (
            '[10 0] 0 d 20 40 m 60 40 l S '
            '[0 10] 0 d 20 50 m 60 50 l S '
            '2 w 1 J 20 60 m 60 60 l S '
            '2 J 20 70 m 60 70 l S'
        )
        with vector_page(ops) as (_, page):
            continuous, flat, round_dots, square_dots = extracted_runs(page)
        self.assertEqual((tuple(continuous[0][0]), tuple(continuous[0][-1])), ((20, 280), (60, 280)))
        self.assertEqual(len(continuous), 1)
        self.assertEqual(flat, [])
        for dots, y in ((round_dots, 260), (square_dots, 250)):
            self.assertEqual(len(dots), 4)
            for index, outline in enumerate(dots):
                self.assertEqual(outline[0], outline[-1])
                x = 20 + index * 10
                self.assertAlmostEqual(min(point.x for point in outline), x - 1)
                self.assertAlmostEqual(max(point.x for point in outline), x + 1)
                self.assertAlmostEqual(min(point.y for point in outline), y - 1)
                self.assertAlmostEqual(max(point.y for point in outline), y + 1)

    def test_fill_stroke_pair_and_empty_operations_keep_dashes_aligned(self):
        ops = (
            '[10 5] 2 d 22 45 m S '
            '20 10 m 20 10 l S 55 75 40 18 re B '
            '[13 2] 0 d 10 5 m 60 5 l S'
        )
        with vector_page(ops) as (_, page):
            empty, rectangle, line = extracted_runs(page)
        self.assertEqual(empty, [])
        self.assertEqual(rounded_paths(rectangle)[0], [(55, 245), (63, 245)])
        self.assertEqual(rounded_paths(line)[0], [(10, 315), (23, 315)])

    def test_crop_rotation_and_userunit_preserve_unrotated_geometry(self):
        ops = '2 0 0 3 17 19 cm [10 5] -3 d 20 40 m 50 50 l 60 40 m 80 40 l S'
        expected = None
        for rotation in (0, 90, 180, 270):
            with self.subTest(rotation=rotation), vector_page(
                ops, rotation=rotation, crop=(10, 20, 270, 230), unit=2
            ) as (_, page):
                paths = rounded_paths(extracted_runs(page)[0])
                if expected is None:
                    self.assertEqual(paths[-2], [(254, 322), (306, 322)])
                    expected = paths
                self.assertEqual(paths, expected)
                self.assertEqual(page.rotation, rotation)

    def test_nested_form_transform_is_used_instead_of_area_scale(self):
        with vector_page('[5 5] 1 d 10 20 m 50 20 l S', width=100, height=100) as (source, _):
            with fitz.open() as document:
                page = document.new_page(width=500, height=500)
                page.show_pdf_page(fitz.Rect(30, 40, 230, 440), source, 0, keep_proportion=False)
                self.assertEqual(rounded_paths(extracted_runs(page)[0]), [
                    [(50, 360), (58, 360)],
                    [(68, 360), (78, 360)],
                    [(88, 360), (98, 360)],
                    [(108, 360), (118, 360)],
                    [(128, 360), (130, 360)],
                ])

    def test_continuous_curve_keeps_dash_arclength_in_original_space(self):
        with vector_page(
            '2 0 0 1 0 0 cm [27 9] 7 d '
            '10 30 m 10 170 130 170 130 30 c 130 -110 250 -110 250 30 c S',
            width=600,
        ) as (_, page):
            paths = extracted_runs(page)[0]

        def reference_curve(x0, x1, middle_y):
            samples = []
            for index in range(10001):
                t = index / 10000
                u = 1 - t
                samples.append((
                    (u ** 3 + 3 * u * u * t) * x0 + (3 * u * t * t + t ** 3) * x1,
                    (u ** 3 + t ** 3) * 30 + (3 * u * u * t + 3 * u * t * t) * middle_y,
                ))
            return samples

        samples = reference_curve(10, 130, 170) + reference_curve(130, 250, -110)[1:]
        distance = 0
        segment = 0
        start = 0
        end = 20
        for path in paths:
            for offset, point in ((start, path[0]), (end, path[-1])):
                while segment < len(samples) - 1:
                    length = math.dist(samples[segment], samples[segment + 1])
                    if distance + length >= offset:
                        break
                    distance += length
                    segment += 1
                if segment == len(samples) - 1:
                    expected = samples[-1]
                else:
                    a, b = samples[segment:segment + 2]
                    fraction = (offset - distance) / length
                    expected = (a[0] + (b[0] - a[0]) * fraction, a[1] + (b[1] - a[1]) * fraction)
                self.assertLess(math.dist(point, (expected[0] * 2, 320 - expected[1])), 0.35)
            start = end + 9
            end += 36
        self.assertGreaterEqual(len(paths), 10)

    def test_tiny_dash_budget_fails_explicitly_and_continuous_runs_do_not_expand(self):
        with patch.object(dash, '_work_limit', return_value=20):
            with vector_page('[0.00001 0.00001] 0 d 20 40 m 60 40 l S') as (_, page):
                with self.assertRaisesRegex(ValueError, '虚线路径过于复杂'):
                    extracted_runs(page)
            with vector_page('[0.00001 0] 0 d 20 40 m 60 40 l S') as (_, page):
                self.assertEqual(rounded_paths(extracted_runs(page)[0]), [[(20, 280), (60, 280)]])

    def test_missing_native_bindings_reject_only_dashed_input(self):
        with vector_page('20 40 m 60 40 l S') as (_, page):
            self.assertEqual(dash.dash_sources(page, page.get_drawings(), object()), {})
        with vector_page('[2 2] 0 d 20 40 m 60 40 l S') as (_, page):
            with self.assertRaisesRegex(ValueError, '当前 PDF 引擎无法准确读取虚线'):
                dash.dash_sources(page, page.get_drawings(), object())


if __name__ == '__main__':
    unittest.main()

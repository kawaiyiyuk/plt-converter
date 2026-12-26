import math
import os
import unittest
from unittest.mock import patch

import pymupdf

from app.services.pdf_renderer import render_pdf
from app.services.plt_metadata import inspect_plt
from app.services.plt_conversion_parser import parse_conversion_plt as parse_plt


def paths(source):
    return [
        [(point['x'], point['y']) for point in shape['points']]
        for shape in parse_plt(source)['shapes'] if shape['type'] == 'path'
    ]


class PltAlgorithmTest(unittest.TestCase):
    def assert_geometry(self, source, expected):
        self.assertEqual(paths(source), expected)
        document = parse_plt(source)['metrics']
        metadata = inspect_plt(source)
        for key in ('min_x', 'min_y', 'max_x', 'max_y', 'path_count'):
            self.assertEqual(metadata[key], document[key])

    def test_ip_sc_absolute_relative_and_scale_reset_match_preflight(self):
        source = (b'IN;SC0,100,0,100;IP10,20,4010,4020;PU0,0;PD100,0;'
                  b'PR0,100;IP10,20;PD-100,0;SC;PA;PD10,40;PU;'
                  b'IN;PU5,7;PD15,27;PU;')
        self.assert_geometry(source, [
            [(10, 20), (4010, 20), (4010, 4020), (10, 4020), (10, 40)],
            [(5, 7), (15, 27)],
        ])
        self.assertEqual(inspect_plt(source)['height_mm'], 100.325)

    def test_isotropic_scaling_uses_alignment_and_signed_axes(self):
        source = b'IN;IP4000,1000,0,9000;SC0,100,0,100,1,30,75;PU0,0;PD100,100;'
        self.assert_geometry(source, [[(4000, 4000), (0, 8000)]])

    def test_point_factor_and_ip_two_argument_relocation(self):
        source = b'IN;IP1000,3000;SC10,-4,-20,9,2;PU10,-20;PD20,-10;PR5,-2;IP;PA;PD10,-20;'
        self.assert_geometry(source, [[(1000, 3000), (960, 3090), (940, 3072), (0, 0)]])

    def test_sp0_moves_and_resumes_without_painting(self):
        source = (b'IN;SP1;PU0,0;PD4000,0,4000,4000;SP0;LBhidden\x03;CI500;'
                  b'PU8000,0;PD16000,0;AA16000,4000,90;SP2;PD11000,4000;SP;PD10000,4000;')
        self.assertEqual([shape['type'] for shape in parse_plt(source)['shapes']], ['path'] * 3)
        self.assert_geometry(source, [
            [(0, 0), (4000, 0), (4000, 4000)], [(20000, 4000), (11000, 4000)],
            [(11000, 4000), (10000, 4000)],
        ])

    def test_ci_and_arcs_use_physical_error_and_tighter_requested_angles(self):
        circle = parse_plt(b'IN;PU0,0;CI20000;')['shapes'][0]
        fine = parse_plt(b'IN;PU0,0;CI20000,1;')['shapes'][0]
        self.assertEqual(fine['steps'], 360)
        self.assertLess(circle['steps'], fine['steps'])
        self.assertEqual(circle['steps'] % 4, 0)
        self.assertLessEqual(500 * (1 - math.cos(math.pi / circle['steps'])), 0.2)
        for command, center in ((b'AA', b'0,0'), (b'AR', b'-20000,0')):
            source = b'IN;PU20000,0;PD;' + command + center + b',90;PU;'
            points, = paths(source)
            steps = len(points) - 1
            self.assertLessEqual(500 * (1 - math.cos(math.pi / (4 * steps))), 0.2)
            fine_points, = paths(source.replace(b',90;', b',90,0.05;'))
            self.assertEqual(len(fine_points), 1801)
            self.assertAlmostEqual(points[-1][0], 0, places=8)
            self.assertAlmostEqual(points[-1][1], 20000, places=8)
            self.assertEqual(inspect_plt(source)['point_count'], len(points))

    def test_anisotropic_circle_and_scaled_arc_are_ellipses(self):
        prefix = b'IN;IP0,0,80000,-40000;SC0,100,0,100;'
        circle, = paths(prefix + b'PU50,50;CI30;')
        steps = len(circle) - 1
        self.assertEqual(circle[0], circle[-1])
        self.assertEqual(circle[steps // 4], (40000, -32000))
        self.assertEqual(circle[steps // 2], (16000, -20000))
        self.assertLessEqual(600 * (1 - math.cos(math.pi / steps)), 0.2)
        for command in (b'AA50,50', b'AR-30,0'):
            source = prefix + b'PU80,50;PD;' + command + b',90;PU;'
            points, = paths(source)
            self.assertAlmostEqual(points[-1][0], 40000, places=8)
            self.assertAlmostEqual(points[-1][1], -32000, places=8)
            for x, y in points:
                self.assertAlmostEqual(((x - 40000) / 24000) ** 2 + ((y + 20000) / 12000) ** 2, 1)
            self.assertEqual(inspect_plt(source)['min_y'], -32000)

    def test_negative_and_mirrored_circles_keep_start_and_direction(self):
        cases = (
            (b'IN;PU1000,2000;CI-400,1;', (600, 2000), (1000, 1600), (1400, 2000)),
            (b'IN;IP4000,0,0,4000;SC0,100,0,100;PU50,50;CI-10,1;',
             (2400, 2000), (2000, 1600), (1600, 2000)),
            (b'IN;IP4000,0,0,4000;SC0,100,0,100;PU50,50;CI10,1;',
             (1600, 2000), (2000, 2400), (2400, 2000)),
        )
        for source, start, quarter, half in cases:
            with self.subTest(source=source):
                circle, = paths(source)
                self.assertEqual(len(circle), 361)
                self.assertEqual((circle[0], circle[90], circle[180], circle[360]),
                                 (start, quarter, half, start))
                self.assertEqual(inspect_plt(source)['width_mm'], 20)
                self.assertEqual(inspect_plt(source)['height_mm'], 20)

    def test_zero_radius_draws_visible_dot_without_nonzero_ink_length(self):
        source = b'IN;PU4000,8000;CI0;'
        self.assert_geometry(source, [[(4000, 8000), (4000, 8000)]])
        self.assertEqual(inspect_plt(source)['width_mm'], 0)
        self.assertEqual(inspect_plt(source)['height_mm'], 0)
        pdf, _ = render_pdf(parse_plt(source), {
            'single_page_output': True, 'margin_mm': 0, 'show_page_number': False,
        })
        with pymupdf.open('pdf', pdf) as document:
            page = document[0]
            ink = [item for drawing in page.get_drawings() if drawing['color'] == (0, 0, 0)
                   for item in drawing['items']]
            self.assertEqual(len(ink), 1)
            self.assertEqual(ink[0][0], 'l')
            self.assertEqual(ink[0][1], ink[0][2])
            pixmap = page.get_pixmap(matrix=pymupdf.Matrix(12, 12), colorspace=pymupdf.csGRAY)
            self.assertLess(min(pixmap.samples), 80)

    def test_quadrant_arc_endpoints_have_exact_axes_for_later_lines(self):
        for arc in (b'AA0,0,180', b'AR-2000,0,-180', b'AA0,0,540'):
            source = b'IN;PU2000,0;' + arc + b';PD0,0;PU;'
            self.assert_geometry(source, [[(-2000, 0), (0, 0)]])
            self.assertEqual(inspect_plt(source)['height_mm'], 0)

    def test_extreme_coordinates_fail_before_losing_physical_precision(self):
        for source in (
            b'IN;IP2e18,0;SC0,40,0,40,2;PU0,0;PD100,0,100,100;',
            b'IN;PU2e18,0;PR;PD4000,4000;',
            b'IN;SC2e18,1,0,1,2;PU2e18,0;PD2.000000000000004e18,4000;',
        ):
            for parser in (parse_plt, inspect_plt):
                with self.subTest(source=source, parser=parser.__name__), self.assertRaisesRegex(ValueError, '精度'):
                    parser(source)
        source = b'IN;PU4503599627360000,0;PR;PD4000,0,0,4000;'
        self.assertEqual(inspect_plt(source)['width_mm'], 100)
        self.assertEqual(inspect_plt(source)['height_mm'], 100)
        alternate_units = b'IN;PU6000000000000000,0;PR;PD8000,0,0,8000;'
        self.assertEqual(inspect_plt(alternate_units, 2032)['width_mm'], 100)
        self.assertAlmostEqual(parse_plt(alternate_units, 2032)['metrics']['height_mm'], 100, places=10)

    def test_small_relative_steps_at_large_origin_keep_each_vertex_and_pdf_size(self):
        for start, step, width in (
            (b'IP4000000000000000,0;SC0,1.2,0,1,2;PU0,0;', b'1,0', 30),
            (b'PU4000000000000000,0;', b'0.2,0', 5),
        ):
            source = b'IN;' + start + b'PR;PD' + b','.join([step] * 1000) + b';PD0,4000;'
            drawing = parse_plt(source)
            for metrics in (drawing['metrics'], inspect_plt(source)):
                self.assertAlmostEqual(metrics['width_mm'], width)
                self.assertAlmostEqual(metrics['height_mm'], 100)
            points = drawing['shapes'][0]['points']
            for index in range(1001):
                self.assertAlmostEqual(points[index]['x'] - points[0]['x'], width * 40 * index / 1000, delta=0.25)
            pdf, _ = render_pdf(drawing, {'single_page_output': True, 'show_page_number': False})
            with pymupdf.open('pdf', pdf) as document:
                vertices = [pt for path in document[0].get_drawings() if path['color'] == (0, 0, 0)
                            for item in path['items'] if item[0] == 'l' for pt in item[1:]]
                for axis, expected in ((0, width), (1, 100)):
                    values = [pt[axis] for pt in vertices]
                    self.assertAlmostEqual((max(values) - min(values)) * 25.4 / 72, expected, delta=0.025)

    def test_relative_arc_residual_survives_commands_and_resets_on_pa_and_in(self):
        source = (b'PU0,-4000000000000000;PD;' + b'PR0,-0.1;AR0,-0.05,180;' * 1000
                  + b'PU0,-0.2;PA1,2;PR;PD3,4;PU;PA0,4000000000000000;PR0,0.2;IN;PD3,4;')
        first, second, third = paths(source)
        self.assertEqual(first[-1], (0, -4000000000000200))
        self.assertEqual(second, [(1, 2), (4, 6)])
        self.assertEqual(third, [(0, 0), (3, 4)])

    def test_repeated_extreme_opposing_moves_need_an_absolute_fix(self):
        trip = b'PU4000000000000000.2,0,-4000000000000000,0;'
        source = b'PD0,4000;PU;PR;' + trip * 1000 + b'PD0,-4000;'
        for parser in (parse_plt, inspect_plt):
            with self.assertRaisesRegex(ValueError, '精度'):
                parser(source)
        anchored = (b'PA0,0;PR;' + trip) * 10 + b'PD4000,0;'
        self.assertEqual(inspect_plt(anchored)['width_mm'], 100)

    def test_invalid_geometry_parameters_fail_in_preflight_and_conversion(self):
        for suffix, command in (
            (b'PD4000,0,x,2000,4000,4000;', 'PD'),
            (b'PD4000,0,1e400,2000,4000,4000;', 'PD'),
            (b'PD4000,0,2000,4000,4000;', 'PD'),
            (b'PD4000,,0,4000,4000;', 'PD'),
            (b'PD,4000,0;', 'PD'),
            (b'PD4000,0,;', 'PD'),
            (b'CI500,1,2;', 'CI'),
            (b'AA0,0;', 'AA'),
            (b'AR1,2,3,x;', 'AR'),
            (b'SC0,1e308,0,1,2;AR1,2,45;', '精度'),
            (b'SP0.5;', 'SP'),
            (b'IP0,0,100;', 'IP'),
            (b'SC0,100,0,100,3;', 'SC'),
            (b'SC0,100,0,100;PA0,0;', 'IP'),
            (b'IP0,0,0,100;SC0,100,0,100;PD5,5;', 'IP'),
            (b'IP0,0,100,100;SC0,0,0,100;', 'SC'),
        ):
            for parser in (parse_plt, inspect_plt):
                with self.subTest(suffix=suffix, parser=parser.__name__), self.assertRaisesRegex(ValueError, command):
                    parser(b'IN;PU0,0;PD1,1;PU;' + suffix)

    def test_circle_limit_applies_before_expansion_in_both_paths(self):
        source = b'IN;PU100,0;CI100,0.01;'
        with patch.dict(os.environ, {'PLT_MAX_POINTS': '1000'}):
            for parser in (parse_plt, inspect_plt):
                with self.subTest(parser=parser.__name__), self.assertRaisesRegex(ValueError, '坐标点过多'):
                    parser(source)


if __name__ == '__main__':
    unittest.main()

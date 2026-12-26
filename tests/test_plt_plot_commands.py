"""Visible plot geometry in the converter, without changing legacy layout paths."""
import math
import os
import unittest
from unittest.mock import patch

import pymupdf

from app.services.pdf_renderer import render_pdf
from app.services.plt_metadata import inspect_plt
from app.services.plt_parser import parse_plt as parse_legacy_plt
from app.services.plt_conversion_parser import parse_conversion_plt as parse_plt


RECT = b'PU0,0;PD4000,0,4000,2400,0,2400,0,0;PU;'


def point_distance(p, a, b):
    dx, dy = b[0] - a[0], b[1] - a[1]
    t = ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / (dx * dx + dy * dy or 1)
    t = min(1, max(t, 0))
    return math.dist(p, (a[0] + t * dx, a[1] + t * dy))


class PlotCommandsTest(unittest.TestCase):
    def paths(self, source, units=1016):
        result = parse_plt(source, units)
        meta = inspect_plt(source, units)
        for key in ('min_x', 'max_x', 'min_y', 'max_y', 'path_count'):
            self.assertEqual(meta[key], result['metrics'][key])
        paths = []
        for shape in result['shapes']:
            if shape['type'] == 'path':
                self.assertEqual(len(shape['source_segment_styles']), len(shape['points']) - 1)
                paths.append([(p['x'], p['y']) for p in shape['points']])
        return paths

    def test_signed_feed_absolute_only_and_pdf_tiles(self):
        for feed in (b'PG+12000;', b'FL12000;FF;'):
            source = b'IN;' + RECT + feed + RECT + b'PG;'
            self.assertEqual([path[0] for path in self.paths(source)], [(0, 0), (12000, 0)])
            self.assertEqual(inspect_plt(source)['width_mm'], 400)
            pdf, grid = render_pdf(parse_plt(source), {'paper_size': 'A4', 'margin_mm': 10})
            self.assertEqual(grid['page_count'], 3)
            with pymupdf.open('pdf', pdf) as document:
                self.assertEqual(len(document), 3)
                self.assertTrue(all(page.get_drawings() for page in document))
        source = b'IN;FL-100;FF;PU1,2;PD3,4;PU;FF;PR;PD3,5;IN;FF;PU1,2;PD3,4;'
        self.assertEqual(self.paths(source), [
            [(-99, 2), (-97, 4)], [(-97, 4), (-94, 9)], [(-99, 2), (-97, 4)],
        ])
        self.assertEqual(parse_plt(RECT + b'PG;'), parse_plt(RECT))
        self.assertEqual(self.paths(b'PG1000;SC0,2,0,3,2;PU40,0;PD;AA30,0,90;')[0][-1], (1060, 30))

    def test_three_point_arcs_both_directions_major_arc_and_endpoint(self):
        for arc in (b'AT2000,3600,3600,2000;', b'RT1600,1600,3200,0;'):
            path, = self.paths(b'PU400,2000;PD;' + arc + b'PD3600,400;')
            self.assertIn((2000, 3600), path)
            self.assertEqual(path[-2:], [(3600, 2000), (3600, 400)])
            for p in path[:-1]:
                self.assertAlmostEqual(math.dist(p, (2000, 2000)), 1600)
            self.assertGreaterEqual(min(p[1] for p in path[:-1]), 2000 - 1e-8)
        major, = self.paths(b'PU1000,0;PD;AT-1000,0,0,-1000,1;')
        self.assertIn((-1000, 0), major)
        self.assertAlmostEqual(max(y for _, y in major), 1000)
        self.assertGreaterEqual(len(major), 271)
        scaled, = self.paths(b'PG3000;SC0,2,0,-3,2;PU100,0;PD;AT0,100,-100,0;')
        self.assertIn((3000, -300), scaled)
        self.assertEqual(scaled[-1], (2800, 0))
        self.assertEqual(self.paths(b'PU100,0;RT-100,100,-200,0;PR;PD5,8;'), [[(-100, 0), (-95, 8)]])

    def test_cubic_groups_preserve_cursor_and_error_at_scale(self):
        for cmd in (b'BZ0,100,100,100,100,0,100,-100,200,-100,200,0;',
                    b'BR0,100,100,100,100,0,0,-100,100,-100,100,0;'):
            path, = self.paths(b'PG500;SC0,120,0,160,2;PU0,0;PD;' + cmd + b'PR0,10;')
            self.assertIn((12500, 0), path)
            self.assertEqual(path[-2:], [(24500, 0), (24500, 1600)])
            self.assertEqual(max(y for _, y in path), 12000)
            self.assertEqual(min(y for _, y in path), -12000)
            first = path[:path.index((12500, 0)) + 1]
            for i in range(1001):
                t = i / 1000
                p = (500 + 12000 * (3 * t**2 - 2 * t**3), 48000 * (t - t**2))
                self.assertLessEqual(min(point_distance(p, a, b) for a, b in zip(first, first[1:])), 8.00001)
        loop, = self.paths(b'PU0,0;PD;BZ5000,0,-5000,0,0,0;')
        self.assertGreater(max(x for x, _ in loop), 1400)
        self.assertLess(min(x for x, _ in loop), -1400)
        self.assertEqual(self.paths(b'PU10,20;BR1,2,3,4,5,6;PD1,2;'), [[(15, 26), (1, 2)]])

    def test_rectangle_closes_and_keeps_pen_state_and_position(self):
        for rect in (b'EA3600,3600;', b'ER3200,3200;'):
            frame, line = self.paths(b'PU400,400;' + rect + b'PA500,500;PD600,600;')
            self.assertEqual(frame, [(400, 400), (3600, 400), (3600, 3600), (400, 3600), (400, 400)])
            self.assertEqual(line, [(500, 500), (600, 600)])
            self.assertEqual(self.paths(b'PU400,400;PD;' + rect + b'PR50,60;')[-1],
                             [(400, 400), (450, 460)])
        self.assertEqual(self.paths(b'SP0;PU4,5;EA50,60;BR1,2,3,4,5,6;SP1;PD9,12;'), [[(9, 11), (9, 12)]])

    def test_window_clips_crossings_keeps_cursor_and_does_not_bridge_gaps(self):
        source = b'IW1000,1000,3000,3000;PU0,2000;PD4000,2000,4000,2500,0,2500;IW;PR100,0;'
        self.assertEqual(self.paths(source), [
            [(1000, 2000), (3000, 2000)], [(3000, 2500), (1000, 2500)], [(0, 2500), (100, 2500)],
        ])
        source = b'PG1000;SC0,-10,0,10,2;IW10,20,30,40;PU0,30;PD40,30;'
        self.assertEqual(self.paths(source), [[(900, 300), (700, 300)]])
        source = b'IW0,-2000,2000,2000;PU0,0;CI1000;'
        self.assertEqual(inspect_plt(source)['width_mm'], 25)
        self.assertTrue(all(x >= -1e-9 for path in self.paths(source) for x, _ in path))
        for parser in (parse_plt, inspect_plt):
            with self.assertRaisesRegex(ValueError, '有效'):
                parser(b'IW0,0,100,100;PU200,200;PD500,500;')

    def test_dash_phase_crosses_commands_vertices_window_and_tiles(self):
        source = b'LT2,4,1;PU0,0;PD40,0;PD40,240;PU;'
        self.assertEqual(self.paths(source), [[(0, 0), (40, 0), (40, 40)], [(40, 120), (40, 200)]])
        source = b'IW100,-10,410,10;LT2,4,1;PU0,0;PD500,0;IW;PD640,0;'
        self.assertEqual(self.paths(source), [
            [(160, 0), (240, 0)], [(320, 0), (400, 0)], [(500, 0), (580, 0)],
        ])
        self.assertEqual(self.paths(b'LT2,4,1;PD640,0;', 2032), [[(0, 0), (160, 0)], [(320, 0), (480, 0)]])
        source = b'LT2,6,1;PU0,0;PD16000,0;'
        pdf, grid = render_pdf(parse_plt(source), {'paper_size': 'A4', 'margin_mm': 10, 'show_page_number': False})
        self.assertEqual(grid['page_count'], 3)
        with pymupdf.open('pdf', pdf) as document:
            for i, first_x_mm in enumerate((10, 12, 10)):
                lines = [item for d in document[i].get_drawings() if d['color'] == (0, 0, 0)
                         for item in d['items'] if item[0] == 'l']
                self.assertAlmostEqual(lines[0][1].x * 25.4 / 72, first_x_mm, delta=0.01)

    def test_compact_commands_labels_and_projection_are_isolated(self):
        commands = [b'IN', b'PG10', b'PU0,0', b'PD', b'AT50,50,100,0', b'RT50,50,100,0',
                    b'BZ250,0,250,50,300,50', b'BR50,0,50,50,100,50', b'EA100,200', b'ER200,100', b'PU']
        separated = b';'.join(commands) + b';'
        self.assertEqual(parse_plt(b''.join(commands).lower()), parse_plt(separated))
        self.assertEqual(self.paths(b'CO"PG30;EA100,100;";DT@;LBAT;BZ;LT;@;PU1,2;PD3,4;'), [[(1, 2), (3, 4)]])
        old = parse_legacy_plt(RECT + b'PG12000;' + RECT, projection=True)
        self.assertAlmostEqual(old['metrics']['width_mm'], 100)

    def test_bad_commands_and_expansion_limits_do_not_return_partial_ink(self):
        for cmd in (b'AT1,2,3;', b'RT1,2,,3,4;', b'BZ1,2,3,4,5;', b'BR1,2,3,4,5,1e400;',
                    b'EA1;', b'ER1,2,3;', b'IW1,2,3;', b'LT2,-1,1;PD80,0;'):
            for parser in (parse_plt, inspect_plt):
                with self.subTest(cmd=cmd, parser=parser.__name__), self.assertRaisesRegex(ValueError, cmd[:2].decode()):
                    parser(RECT + cmd)
        with patch.dict(os.environ, {'PLT_MAX_POINTS': '1000'}):
            for cmd in (b'LT2,0.001,1;PD4000,0;', b'PD;AT1000,1000,2000,0,.001;',
                        b'PD;BZ0,1e10,1e10,1e10,1e10,0;'):
                for parser in (parse_plt, inspect_plt):
                    with self.subTest(cmd=cmd), self.assertRaisesRegex(ValueError, '坐标点|路径'):
                        parser(RECT + cmd)

    def test_degenerate_arcs_and_dots_do_not_create_diagonals(self):
        for cmd in (b'AT0,0,200,0;', b'AT200,0,200,0;', b'AT100,0,200,0;'):
            self.assertEqual(self.paths(b'PU0,0;PD;' + cmd), [[(0, 0), (200, 0)]])
        self.assertEqual(self.paths(b'PU4,5;PD;AT4,5,4,5;'), [[(4, 5), (4, 5)]])
        circle, = self.paths(b'PU0,0;PD;RT200,0,0,0;')
        self.assertIn((200, 0), circle)
        self.assertEqual(circle[0], circle[-1])
        for p in circle:
            self.assertAlmostEqual(math.dist(p, (100, 0)), 100)
        for parser in (parse_plt, inspect_plt):
            with self.assertRaisesRegex(ValueError, '共线'):
                parser(b'PU0,0;PD;AT300,0,200,0;')
        self.assertEqual(self.paths(b'LT0;PD100,0;AT200,100,300,0;BR0,100,100,100,100,0;'),
                         [[(x, 0), (x, 0)] for x in (100, 300, 400)])

    def test_feed_preserves_local_window_and_prevents_travel_lines(self):
        source = b'IN;IW10,0,30,40;PU0,20;PD40,20;PG100;PA0,20;PD40,20;'
        self.assertEqual(self.paths(source), [[(10, 20), (30, 20)], [(110, 20), (130, 20)]])
        source = b'IW0,0,100,100;PU200,200;LBoutside\x03;PU10,10;LBinside\x03;'
        self.assertEqual([s['text'] for s in parse_plt(source)['shapes']], ['inside'])
        for cmd in (b'PG12.5;', b'PG1e3;', b'FL1.0;', b'FF1;'):
            for parser in (parse_plt, inspect_plt):
                with self.subTest(cmd=cmd), self.assertRaisesRegex(ValueError, cmd[:2].decode()):
                    parser(RECT + cmd)

    def test_dash_period_defaults_reset_and_detached_shape_phase(self):
        source = b'IP0,0,3000,4000;LT2;PU0,0;PD400,0;'
        self.assertEqual(self.paths(source), [[(0, 0), (100, 0)], [(200, 0), (300, 0)]])
        source = b'LT2,4,1;PU0,0;PD40,0;ER20,20;PD200,0;'
        first, box, finish, following = self.paths(source)
        self.assertEqual(first, [(0, 0), (40, 0)])
        self.assertEqual(box[0], box[-1])
        self.assertEqual(finish, [(40, 0), (80, 0)])
        self.assertEqual(following, [(160, 0), (200, 0)])
        source = b'LT2,4,1;PU0,0;PD40,0;LT;LT2;PD200,0;'
        self.assertEqual(self.paths(source), [[(0, 0), (40, 0)], [(40, 0), (120, 0)]])
        for cmd, error in ((b'LT2;PD500,0;', 'IP'), (b'LT9,4,1;PD500,0;', 'LT'),
                           (b'UL2,80,20;LT2,4,1;PD500,0;', 'UL')):
            for parser in (parse_plt, inspect_plt):
                with self.subTest(cmd=cmd), self.assertRaisesRegex(ValueError, error):
                    parser(RECT + cmd)
        self.assertEqual(self.paths(RECT + b'LT2;PU;'), self.paths(RECT))

    def test_clipped_out_dashes_still_cost_work_and_visible_point_counts_match(self):
        source = b'LT2,4,1;PU0,0;PD4000,0;'
        self.assertEqual(len(self.paths(source)), 25)
        self.assertEqual(inspect_plt(source)['point_count'], 50)
        self.assertEqual(inspect_plt(source)['width_mm'], 98)
        with patch.dict(os.environ, {'PLT_MAX_POINTS': '1000'}):
            for parser in (parse_plt, inspect_plt):
                with self.assertRaisesRegex(ValueError, '坐标点|线型分段'):
                    parser(RECT + b'IW0,0,100,100;LT2,1,1;PU0,200;PD30000,200;')
        with patch.dict(os.environ, {'PLT_MAX_PATHS': '100'}):
            for parser in (parse_plt, inspect_plt):
                with self.assertRaisesRegex(ValueError, '路径过多'):
                    parser(b'LT2,1,1;PD4200,0;')

    def test_fixed_patterns_and_adaptive_vectors_keep_each_gap(self):
        for kind, length, dots in ((1, 0, 1), (2, 200, 0), (3, 280, 0), (4, 320, 1),
                                   (5, 320, 0), (6, 280, 0), (7, 280, 2), (8, 240, 2)):
            paths = self.paths(f'LT{kind},10,1;PU0,0;PD400,0;'.encode())
            self.assertEqual(sum(path[0] == path[-1] for path in paths), dots)
            self.assertAlmostEqual(sum(math.dist(path[0], path[-1]) for path in paths), length)
        dashes = self.paths(b'LT-2,4,1;PU0,0;PD360,0;')
        self.assertEqual([(p[0][0], p[-1][0]) for p in dashes], [(0, 45), (135, 225), (315, 360)])
        dots = self.paths(b'LT-1,4,1;PD320,0;')
        self.assertEqual([p[0][0] for p in dots], [0, 160, 320])
        paths = self.paths(b'LT-2,4,1;PD;AT1000,1000,2000,0;')
        self.assertEqual(len(paths), 21)
        self.assertEqual(paths[-1][-1], (2000, 0))
        curves = self.paths(b'LT-2,4,1;PD;BZ0,1000,2000,1000,2000,0;')
        self.assertEqual(len(curves), 18)
        self.assertEqual(curves[-1][-1], (2000, 0))

    def test_window_intersections_near_curve_extrema(self):
        # A window only 0.025 mm below the apex exposes ~10 mm of this circle.
        for drawing in (b'PU0,0;CI20000;', b'PU20000,0;PD;AA0,0,180;',
                        b'PU-20000,0;PD;AT0,20000,20000,0;'):
            source = b'IW-1000,19999,1000,20001;' + drawing
            path, = self.paths(source)
            expected = math.sqrt(20000**2 - 19999**2)
            self.assertAlmostEqual(abs(path[0][0]), expected, delta=8)
            self.assertAlmostEqual(abs(path[-1][0]), expected, delta=8)
        path, = self.paths(b'IW-1000,14999,1000,15001;PU-20000,0;PD;BZ-20000,20000,20000,20000,20000,0;')
        t = 0.5 + math.sqrt(1 / 60000)
        expected = 40000 * (3 * t**2 - 2 * t**3) - 20000
        self.assertAlmostEqual(path[0][0], -expected, delta=8)
        self.assertAlmostEqual(path[-1][0], expected, delta=8)

    def test_long_curve_dash_phase_at_last_visible_mark(self):
        paths = self.paths(b'LT2,10,1;PU40000,0;PD;AA0,0,360;')
        last = paths[-1][0]
        expected = math.floor(math.tau * 40000 / 400) * 400
        actual = (math.atan2(last[1], last[0]) % math.tau) * 40000
        self.assertAlmostEqual(actual, expected, delta=4)

    def test_adaptive_half_cycle_uses_original_vector_length(self):
        setup = b'LT-2,10,1;PU0,0;PD;'
        for delta, expected in ((-0.001, 7), (0, 8), (0.001, 8)):
            size = 1300 + delta
            radius = (2600 + 2 * delta) / math.pi
            for command in (
                f'PD640,{2520 + delta};',
                f'BZ0,{size},{size},{size},{size},0;',
                f'BR0,{size},{size},{size},{size},0;',
                f'AR{radius},0,180;',
                f'AT{radius},{radius},{2 * radius},0;',
                f'CI{radius / 2};',
            ):
                with self.subTest(command=command):
                    self.assertEqual(len(self.paths(setup + command.encode())), expected)

    def test_adaptive_bezier_reversals_before_first_quarter(self):
        # Both extrema occur before t=1/4. Length is 6590 + 2 * (max - min).
        for command in (b'BZ100,0,-1050,0,6590,0', b'BR0,-100,0,1050,0,-6590'):
            with self.subTest(command=command):
                paths = self.paths(b'IN;SP1;LT-2,10,1;PU0,0;PD;' + command + b';PU;')
                self.assertEqual(len(paths), 18)
                self.assertAlmostEqual(math.dist(paths[-1][0], paths[-1][-1]),
                                       6623.125109879752 / (4 * 17), delta=1e-5)

    def test_df_resets_window_scaling_and_line_type_without_moving_pen(self):
        source = b'IW0,0,1000,1000;PU0,0;PD4000,0;PU;DF;PU0,2000;PD4000,2000;PU;'
        self.assertEqual(self.paths(source), [[(0, 0), (1000, 0)], [(0, 2000), (4000, 2000)]])
        source = b'PG100;IP0,0,3000,4000;SC0,2,0,3,2;SP2;LT2,4,1;PU0,0;PD10,0;DF;PA500,30;'
        self.assertEqual(self.paths(source), [[(100, 0), (120, 0)], [(120, 0), (600, 30)]])
        self.assertEqual([s['pen'] for s in parse_plt(source)['shapes']], [2, 2])
        source = b'IP0,0,3000,4000;UL2,10,90;LT2,4,1;DT@;DF;LBtag\x03;LT2;PD400,0;'
        self.assertEqual(self.paths(source), [[(0, 0), (100, 0)], [(200, 0), (300, 0)]])
        source = b'PU100,200;PR;PD10,20;DF;PD30,40;'
        self.assertEqual(self.paths(source), [[(100, 200), (110, 220)], [(110, 220), (30, 40)]])

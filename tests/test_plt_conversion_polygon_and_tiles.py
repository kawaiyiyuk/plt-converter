"""Regression cases for command boundaries, buffered polygons and near-tangent tiles."""
import math
import unittest

import pymupdf

from app.services.pdf_renderer import render_pdf
from app.services.plt_metadata import inspect_plt
from app.services.plt_conversion_parser import parse_conversion_plt as parse_plt


class PolygonAndTilesTest(unittest.TestCase):
    @staticmethod
    def paths(source):
        return [
            [(point['x'], point['y']) for point in shape['points']]
            for shape in parse_plt(source)['shapes'] if shape['type'] == 'path'
        ]

    def test_numeric_controls_do_not_consume_compact_pen_moves(self):
        expected = [[(8000, 1000), (9200, 2200)]]
        for control in (b'LA1,4', b'PC1,0,0,0', b'TR1', b'NP8'):
            for separator in (b'', b';'):
                source = (b'\xef\xbb\xbf;;IN;SP1;' + control + separator
                          + b'PU8000,1000;PD9200,2200;PU;')
                with self.subTest(control=control, separator=separator):
                    self.assertEqual(self.paths(source), expected)
                    self.assertEqual(inspect_plt(source)['width_mm'], 30)
        source = b'IN;DT@;LBLA1,4PU9,9;PC1,0,0,0@;PU8000,1000;PD9200,2200;'
        self.assertEqual(parse_plt(source)['shapes'][0]['text'], 'LA1,4PU9,9;PC1,0,0,0')
        self.assertEqual(self.paths(source), expected)

    def test_polygon_only_emits_visible_edges_on_ep(self):
        buffer = b'INPU0,0PM0PD4000,0,4000,2400,0,2400PM2'
        following = b'PU1000,1000PD2000,1000PU;'
        inner = [(1000, 1000), (2000, 1000)]
        outer = [(0, 0), (4000, 0), (4000, 2400), (0, 2400), (0, 0)]
        self.assertEqual(self.paths(buffer + following), [inner])
        self.assertEqual(self.paths(buffer + b'EP' + following), [outer, inner])
        self.assertEqual(self.paths(buffer + b'PU;PREP;PD500,500;'), [outer, [(0, 0), (500, 500)]])
        self.assertEqual(inspect_plt(buffer + following)['width_mm'], 25)
        self.assertEqual(inspect_plt(buffer + b'EP' + following)['width_mm'], 100)
        for parser in (parse_plt, inspect_plt):
            with self.assertRaisesRegex(ValueError, '有效'):
                parser(buffer + b';')

    def test_subpolygon_gap_pen_up_and_fill_contour(self):
        buffer = b'PU0,0;PM;PD400,0,400,400;PU0,400;PM1;PD100,100,200,100,200,200;PM2;'
        ep = [[(0, 0), (400, 0), (400, 400)], [(100, 100), (200, 100), (200, 200), (100, 100)]]
        fp = [[(0, 0), (400, 0), (400, 400), (0, 400), (0, 0)], ep[1]]
        self.assertEqual(self.paths(buffer + b'EP;'), ep)
        self.assertEqual(self.paths(buffer + b'FP;'), fp)

    def test_rectangle_replaces_previous_polygon_in_edge_buffer(self):
        buffer = b'PU0,0;PM0;PD100,0,100,100,0,100;PM2;PU400,400;'
        rectangle = [(400, 400), (800, 400), (800, 800), (400, 800), (400, 400)]
        for command in (b'EA800,800;', b'ER400,400;'):
            self.assertEqual(self.paths(buffer + command + b'EP;'), [rectangle, rectangle])

    def test_at_rt_exact_extrema_use_same_two_columns_in_both_outputs(self):
        options = {'paper_size': 'A4', 'margin_mm': 10, 'preview_columns': 2, 'preview_rows': 1}
        for arc in (b'AT7576,400,4176,3000', b'RT2600,3400,-800,6000'):
            source = b'IN;SP1;PU0,0;PD40,0;PU4976,-3000;PD;' + arc + b';PU;'
            document = parse_plt(source)
            self.assertAlmostEqual(document['metrics']['max_x'], 4576 + math.hypot(400, 3000), places=8)
            for single_page in (False, True):
                data, _ = render_pdf(document, {**options, 'single_page_output': single_page})
                with pymupdf.open('pdf', data) as pdf:
                    self.assertEqual(len(pdf), 1 if single_page else 2)

    def test_collinear_three_point_arc_starts_subpolygon_at_current_pen(self):
        prefix = b'IN;PU0,0;PM0;PD400,0,400,400,0,0;PM1;'
        suffix = b';PD10000,1000;PM2;EP;'
        first = [(0, 0), (400, 0), (400, 400), (0, 0)]
        second = [(0, 0), (10000, 0), (10000, 1000), (0, 0)]
        for arc in (b'AT5000,0,10000,0', b'RT5000,0,10000,0'):
            source = prefix + arc + suffix
            self.assertEqual(self.paths(source), [first, second])
            self.assertEqual(self.paths(prefix + b'PU;' + arc + suffix), [first, second[1:]])
            data, _ = render_pdf(parse_plt(source), {'single_page_output': True, 'show_page_number': False})
            with pymupdf.open('pdf', data) as pdf:
                horizontal = [abs(item[1].x - item[2].x) * 25.4 / 72 for shape in pdf[0].get_drawings()
                              if shape['color'] == (0, 0, 0) for item in shape['items']
                              if item[0] == 'l' and item[1].y == item[2].y]
            self.assertEqual(len(horizontal), 2)
            self.assertAlmostEqual(max(horizontal), 250, delta=0.002)

    def test_kept_right_page_contains_near_tangent_bz_and_br(self):
        prefix = b'IN;SP1;PU0,0;PD2000,0;PU7454,0;PD;'
        suffix = b';PU;PU7900,0;PD8000,0;PU;'
        expected = 900 / math.sqrt(1536)
        options = {'paper_size': 'A4', 'margin_mm': 10, 'show_page_number': False,
                   'preview_columns': 2, 'preview_rows': 1, 'enabled_pages': [1]}
        for curve in (b'BZ7774,3000,7582,6000,6878,9000', b'BR320,3000,128,6000,-576,9000'):
            source = prefix + curve + suffix
            path = self.paths(source)[1]
            self.assertAlmostEqual(max(x for x, _ in path), 7604)
            self.assertLess(len(path), 100)
            selected, _ = render_pdf(parse_plt(source), options)
            with pymupdf.open('pdf', selected) as pdf:
                span = sum(abs(item[1].y - item[2].y) * 25.4 / 72
                           for shape in pdf[0].get_drawings() if shape['color'] == (0, 0, 0)
                           for item in shape['items'] if item[0] == 'l')
            self.assertAlmostEqual(span, expected, delta=0.7)

    def test_thin_ellipses_do_not_exhaust_the_geometry_budget(self):
        source = b'IN;SC0,0.001,0,40,2;' + b'PU0,0;CI5000;' * 20
        drawing = parse_plt(source)
        self.assertEqual(len(drawing['shapes']), 20)
        self.assertAlmostEqual(drawing['metrics']['height_mm'], 10000)
        self.assertLess(drawing['metrics']['point_count'], 20000)

    def test_kept_right_page_contains_near_tangent_aa_and_ci(self):
        prefix = b'IN;SP1;PU0,0;PD2000,0;PU6004,0;PD;'
        suffix = b';PU;PU7900,0;PD8000,0;PU;'
        options = {'paper_size': 'A4', 'margin_mm': 10, 'show_page_number': False,
                   'preview_columns': 2, 'preview_rows': 1, 'enabled_pages': [1]}
        # Use two 199.95 mm columns from the circle's left edge so that
        # its cut also falls at x=7600 and passes 0.1 mm inside the right tip.
        circle_options = {**options, 'margin_mm': 5.025, 'preview_columns': 3,
                          'preview_rows': 2, 'enabled_pages': [2, 5]}
        cases = [
            (prefix + b'AA-396,4800,74' + suffix, options),
            (b'IN;PU0,0;PD40,0;PU-396,0;CI8000;PU7900,0;PD8000,0;', circle_options),
        ]
        expected = 2 * math.sqrt(8000 ** 2 - (7600 + 396) ** 2) / 40
        for source, output_options in cases:
            selected, _ = render_pdf(parse_plt(source), output_options)
            with pymupdf.open('pdf', selected) as pdf:
                span = sum(abs(item[1].y - item[2].y) * 25.4 / 72
                           for page in pdf for drawing in page.get_drawings()
                           if drawing['color'] == (0, 0, 0) for item in drawing['items'] if item[0] == 'l')
            self.assertAlmostEqual(span, expected, delta=0.7)

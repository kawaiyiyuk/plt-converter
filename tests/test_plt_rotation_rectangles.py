"""Real geometry, not just the page extent, must follow HPGL rotation."""
import unittest

import pymupdf

from app.services.plt_metadata import inspect_plt
from app.services.plt_conversion_parser import parse_conversion_plt as parse_plt
from app.services.pdf_renderer import render_pdf


def paths(src):
    return [[(p['x'], p['y']) for p in s['points']]
            for s in parse_plt(src)['shapes'] if s['type'] == 'path']


class PlotRotationTests(unittest.TestCase):
    def test_absolute_rotation_and_grid(self):
        for angle, end in [(0, (100, 200)), (90, (-200, 100)),
                           (180, (-100, -200)), (270, (200, -100))]:
            with self.subTest(angle=angle):
                self.assertEqual(paths(f'INRO{angle}PU0,0PD100,200PU;'.encode()), [[(0, 0), end]])
        drawing = b'IN;RO90;PU0,0;PD8800,0,8700,2000,0,0;PU;'
        info = inspect_plt(drawing)
        self.assertEqual((info['width_mm'], info['height_mm']), (50, 220))
        pdf, _ = render_pdf(parse_plt(drawing), dict(preview_columns=1, preview_rows=1))
        with pymupdf.open('pdf', pdf) as doc:
            self.assertEqual(len(doc), 1)
            ink = [d for d in doc[0].get_drawings() if d['color'] == (0, 0, 0)]
            self.assertAlmostEqual(ink[0]['rect'].height * 25.4 / 72, 220, delta=.001)
            self.assertAlmostEqual(ink[0]['rect'].width * 25.4 / 72, 50, delta=.001)

    def test_rotation_keeps_pen_in_place_and_respects_resets(self):
        src = b'IN;PU400,800;PD800,800;RO90;PR0,400;RO180;PR400,0;RO;PR0,400;'
        self.assertEqual(paths(src), [[(400, 800), (800, 800), (400, 800), (0, 800), (0, 1200)]])
        self.assertEqual(paths(b'IN;RO90;DF;PU100,200;PD500,200;IN;PU100,200;PD500,200;'),
                         [[(-200, 100), (-200, 500)], [(100, 200), (500, 200)]])
        for op in (b'RO45;', b'RO-90;', b'RO90,0;', b'RA1;', b'RR1,2,3;'):
            with self.assertRaises(ValueError):
                parse_plt(b'IN;PU0,0;PD100,100;' + op)

    def test_rotated_scaled_path_window_label_and_arcs(self):
        base = b'IN;IP0,0,4000,2000;SC0,100,0,100;IW10,10,90,90;'
        body = b'PU0,20;PD100,20;PU50,50;CI30;PU35,50;PD;AR15,0,90;PU20,20;LBtag\x03;'
        normal = paths(base + body)
        turned = base + b'RO90;' + body
        self.assertEqual(paths(turned), [[(-y, x) for x, y in path] for path in normal])
        label = parse_plt(turned)['shapes'][-1]
        self.assertEqual(label['point'], {'x': -400, 'y': 800})
        stroke = b'IN;RO90;PU0,0;PD400,200;PU;PG1000;PU0,0;PD400,200;'
        self.assertEqual(paths(stroke), [[(0, 0), (-200, 400)], [(1000, 0), (800, 400)]])

    def test_rectangle_boundary_and_original_pen_state(self):
        for op in (b'RA10000,5200', b'RR4000,3200'):
            src = b'IN;PU0,0;PD3400,0,3500,2200,0,0;PU6000,2000;' + op + b';PU;'
            self.assertEqual(paths(src)[-1], [(6000, 2000), (10000, 2000), (10000, 5200),
                                             (6000, 5200), (6000, 2000)])
            info = inspect_plt(src)
            self.assertEqual((info['width_mm'], info['height_mm']), (250, 130))
            pdf, _ = render_pdf(parse_plt(src), {'single_page_output': True})
            with pymupdf.open('pdf', pdf) as doc:
                ink = [d['rect'] for d in doc[0].get_drawings() if d['color'] == (0, 0, 0)]
                self.assertAlmostEqual(max(b.x1 for b in ink)-min(b.x0 for b in ink), 250*72/25.4, delta=.002)
        raw = b'IN;PU0,0;PD100,0;LT2,2,1;RA300,200;LT;PR20,0;'
        self.assertEqual(paths(raw)[-2:], [[(100, 0), (300, 0), (300, 200), (100, 200), (100, 0)],
                                          [(100, 0), (120, 0)]])
        self.assertEqual(paths(b'IN;RO90;PU10,20;RR40,30;EP;'),
                         [[(-20, 10), (-20, 50), (-50, 50), (-50, 10), (-20, 10)]] * 2)

    def test_label_orientation_and_bounds_belong_to_the_rotated_axes(self):
        for angle, expected in [(0, (1, 0)), (90, (0, -1)), (180, (-1, 0)), (270, (0, 1))]:
            drawing = parse_plt(f'IN;RO{angle};PU400,800;LBABCDE\x03;'.encode())
            content, _ = render_pdf(drawing, {'single_page_output': True, 'margin_mm': 0,
                                              'show_page_number': False})
            with self.subTest(angle=angle), pymupdf.open('pdf', content) as doc:
                page = doc[0]
                self.assertTrue('ABCDE' in page.get_text())
                [label] = [span for span in page.get_texttrace() if span['font'] == 'STSong-Light']
                self.assertEqual(label['dir'], expected)
                self.assertEqual(page.rect.width < page.rect.height, angle in (90, 270))

    def test_dashes_limits_and_polygon_buffer_follow_rotation(self):
        src = b'IN;PU0,0;PD100,0;PU;RO90;LT2,10,1;PU0,0;PD1500,0;'
        doc = parse_plt(src, include_dimension_bounds=True)
        self.assertEqual(doc['metrics']['_dimension_bounds'], (0, 0, 100, 1500))
        self.assertEqual(paths(src)[-1], [(0, 1200), (0, 1400)])
        shape = b'IN;PU10,20;PM0;PD50,20,50,40;PM2;RO90;EP;'
        self.assertEqual(paths(shape), [[(-20, 10), (-20, 50), (-40, 50), (-20, 10)]])

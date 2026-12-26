"""Checks on emitted vector instructions, including pen dots and work per input."""
import re
import unittest

import pymupdf

from app.services.pdf_renderer import render_pdf
from app.services.plt_conversion_parser import parse_conversion_plt as parse_plt


def strokes(pdf):
    with pymupdf.open('pdf', pdf) as doc:
        result = []
        for page in doc:
            ink = page.read_contents().split(b'0 0 0 rg\n', 1)[1].split(b'\nQ', 1)[0]
            lines = []
            for x, y, op in re.findall(rb'(?m)^(-?[\d.]+) (-?[\d.]+) ([ml])$', ink):
                point = float(x), float(y)
                if op == b'l':
                    lines.append((last, point))
                last = point
            result.append(lines)
        return result


class DirectTileWorkTest(unittest.TestCase):
    def test_corner_contact_does_not_make_a_dot(self):
        for source in (b'IN;PU0,0;PD15200,22160;', b'IN;PU15200,22160;PD0,0;'):
            data, layout = render_pdf(parse_plt(source))
            self.assertEqual((layout['columns'], layout['rows']), (2, 2))
            self.assertEqual([len(lines) for lines in strokes(data)], [0, 1, 1, 0])

    def test_intentional_dot_at_corner_survives_once_on_any_remaining_tile(self):
        source = b'IN;PU0,0;PD15200,22160;PU7600,11080;LT1,10,1;PD8000,11080;'
        drawing = parse_plt(source)
        for selected in ([0, 1, 2, 3], [0], [1], [2], [3]):
            data, _ = render_pdf(drawing, dict(enabled_pages=selected, preview_columns=2, preview_rows=2))
            dots = [(a, b) for lines in strokes(data) for a, b in lines if a == b]
            self.assertEqual(len(dots), 1, selected)

    def test_selected_tiles_do_not_rescan_source_points(self):
        class Visits(dict):
            reads = 0

            def __getitem__(self, key):
                type(self).reads += 1
                return super().__getitem__(key)

        drawing = parse_plt(b'IN;PU0,0;PD76000,88640;')
        points = drawing['shapes'][0]['points']
        points[:] = [Visits(point) for point in points]
        data, layout = render_pdf(drawing)
        self.assertEqual(layout['page_count'], 80)
        self.assertTrue(any(strokes(data)))
        self.assertLessEqual(Visits.reads, 4 * len(points))

    def test_guides_cannot_overpaint_a_corner_dot(self):
        drawing = parse_plt(b'IN;PU0,16000;PD400,16000;PU10000,0;PD9600,0;PU8160,4360;CI0;PU;')
        pdf, _ = render_pdf(drawing, {'margin_mm': 3})
        ink = strokes(pdf)
        self.assertEqual(sum(a == b for lines in ink for a, b in lines), 1)
        with pymupdf.open('pdf', pdf) as doc:
            stream = doc[0].read_contents()
            self.assertLess(stream.index(b'0 0.55 0.55 RG'), stream.index(b'0 0 0 RG'))

    def test_long_stroke_spans_compressed_blocks_without_extra_pen_moves(self):
        source = 'IN;PU0,0;PD' + ','.join(
            f'{(i % 2) * 15200},{i}' for i in range(1, 5001)
        ) + ';'
        data, _ = render_pdf(parse_plt(source.encode('ascii')))
        tiles = strokes(data)
        self.assertEqual([len(lines) for lines in tiles], [5000, 5000])
        for n, ((a, b), (c, d)) in enumerate(zip(*tiles, strict=True)):
            left, right = (b, c) if n % 2 == 0 else (a, d)
            self.assertAlmostEqual(left[1], right[1], delta=.001)
            self.assertAlmostEqual((left[0] - right[0]) * 25.4 / 72, 190, delta=.001)

import math
import unittest
from collections import Counter

import pymupdf

from app.services.pdf_renderer import render_pdf
from app.services.pdf_to_pdf import convert_pdf_to_pdf
from app.services.pdf_to_plt import convert_pdf_to_plt, read_pdf_layout_metadata
from app.services.plt_conversion_parser import parse_conversion_plt as parse_plt


def edges(plt):
    segments = Counter()
    for path in parse_plt(plt)['shapes']:
        if path['type'] != 'path':
            continue
        points = [(p['x'], p['y']) for p in path['points']]
        segments.update(tuple(sorted((a, b))) for a, b in zip(points, points[1:]) if a != b)
    return segments


def options(pdf):
    meta = read_pdf_layout_metadata(pdf)
    return dict(metadata_mode='original', rows=meta['rows'], columns=meta['columns'],
                order=meta['order'], page_slots=meta['page_slots'],
                **{f'crop_{k}_mm': v for k, v in meta['crop_margins_mm'].items()})


def readback(pdf, simple):
    return convert_pdf_to_plt(pdf, dict(options(pdf), simple_mode=simple),
                              independent_tool=True, merge_over_limit=True)[0]


class RoundTripInkTest(unittest.TestCase):
    def test_real_edges_and_no_print_furniture(self):
        for sx, sy, single in [(15600, 24000, True), (4000, 4000, False),
                               (4000, 0, True), (0, 4000, True),
                               (4000, 0, False), (0, 4000, False), (4000, 16, True)]:
            source = (f'IN;SP1;PU0,0;PD{sx},0,{sx},{sy},0,{sy},0,0;PU;' if sx and sy
                      else f'IN;SP1;PU0,0;PD{sx},{sy};PU;').encode()
            for margin in (0, 10):
                pdf, _ = render_pdf(parse_plt(source), dict(single_page_output=single,
                                    show_page_number=True, margin_mm=margin, paper_size='A4'))
                for simple in (False, True):
                    with self.subTest(size=(sx, sy), single=single, margin=margin, simple=simple):
                        self.assertEqual(edges(readback(pdf, simple)), edges(source))

    def test_repage_preserves_ink_length(self):
        for width, height in [(390, 600), (0, 100), (100, 0)]:
            source = (f'IN;SP1;PU0,0;PD15600,0,15600,24000,0,24000,0,0;PU;' if width and height
                      else f'IN;SP1;PU0,0;PD{width * 40},{height * 40};PU;').encode()
            pdf, _ = render_pdf(parse_plt(source), dict(single_page_output=True, margin_mm=10))
            for paper in ('SINGLE', 'A4'):
                with self.subTest(width=width, height=height, paper=paper):
                    out, _ = convert_pdf_to_pdf(pdf, dict(allow_pagewise_fallback=True,
                                                         metadata_mode='original', paper_size=paper))
                    length = 0
                    with pymupdf.open('pdf', out) as doc:
                        for page in doc:
                            for drawing in page.get_drawings():
                                if drawing['color'] != (0, 0, 0):
                                    continue
                                for kind, a, *rest in drawing['items']:
                                    if kind == 'l':
                                        length += math.dist(a, rest[0])
                                    elif kind in ('re', 'qu'):
                                        length += 2 * (a.width + a.height)
                    self.assertAlmostEqual(length * 25.4 / 72, 1980 if width and height else 100, delta=.05)

    def test_keep_user_text_even_if_identical_to_a_page_number(self):
        pdf, _ = render_pdf(parse_plt(b'IN;SP1;PU0,0;PD4000,4000;PU;'), dict(margin_mm=10))
        with pymupdf.open('pdf', pdf) as doc:
            doc[0].insert_text((50, 78), '1-1', fontsize=12)
            annotated = doc.tobytes()
        with_text = edges(readback(annotated, True))
        self.assertGreater(len(with_text), 1)
        self.assertLess(max(x for edge in with_text for x, y in edge), 4001)
        self.assertEqual(edges(readback(pdf, True)), edges(readback(pdf, False)))

    def test_empty_centre_tile_must_not_trace_the_page_number(self):
        source = b'IN;PU0,0;PD20908,0,20908,29442,0,29442,0,0;PU;'
        drawing = parse_plt(source)
        numbered, _ = render_pdf(drawing, dict(margin_mm=0, show_page_number=True))
        plain, _ = render_pdf(drawing, dict(margin_mm=0, show_page_number=False))
        for simple in (False, True):
            with self.subTest(simple=simple):
                self.assertEqual(edges(readback(numbered, simple)), edges(readback(plain, simple)))

    def test_line_completely_outside_the_rounding_band_is_not_added(self):
        from app.services.pdf_to_plt import clip_page_segment
        clip = pymupdf.Rect(10, 10, 110, 110)
        for y, visible in [(9.998, True), (9.99, False), (110.002, True), (110.01, False)]:
            pair = clip_page_segment(pymupdf.Point(10, y), pymupdf.Point(110, y), 120, 120, pymupdf, clip)
            self.assertEqual(pair is not None, visible)
            if pair:
                self.assertEqual(pair[0].y, 10 if y < 10 else 110)

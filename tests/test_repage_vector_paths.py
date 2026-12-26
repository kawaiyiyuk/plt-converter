"""Physical fidelity through paper conversion, including the intermediate PLT."""
import math
import unittest
from unittest.mock import patch

import pymupdf as fitz
from shapely import LineString, Point

from app.services.pdf_to_pdf import convert_pdf_to_pdf
from test_pdf_adaptive_paths import pdf_stream
from test_pdf_layout_asymmetric import tiled_pdf


def repage(data, paper='SINGLE'):
    with patch('app.services.pdf_mixed_visibility.MixedPageImages', side_effect=AssertionError('unexpected image tracing')):
        return convert_pdf_to_pdf(data, dict(paper_size=paper, allow_pagewise_fallback=True))


def ink(data):
    # MuPDF can return a closed three-edge path as a quadrilateral
    # with a repeated corner. Count the original visible line segments.
    result = []
    with fitz.open('pdf', data) as doc:
        for page in doc:
            for drawing in page.get_drawings():
                if drawing.get('color') != (0, 0, 0):
                    continue
                for kind, *points in drawing['items']:
                    if kind == 'qu':
                        quad = points[0]
                        points = [quad.ul, quad.ur, quad.lr, quad.ll, quad.ul]
                    elif kind == 're':
                        rect = points[0]
                        points = [rect.tl, rect.tr, rect.br, rect.bl, rect.tl]
                    elif kind != 'l':
                        raise AssertionError(kind)
                    result.extend((tuple(a),tuple(b)) for a,b in zip(points,points[1:]) if a != b)
    return result


def length(data):
    return sum(math.dist(a,b)*25.4/72 for a,b in ink(data))


class PaperVectorTests(unittest.TestCase):
    def test_single_and_a4_preserve_dash_gaps_and_implicit_triangle_edge(self):
        for paper in ('SINGLE','A4'):
            for ops, expected in ((b'[18 18] 0 d 18 90 m 234 90 l S', 38.1),
                                  (b'18 18 m 108 18 l 108 108 l f', (180+90*math.sqrt(2))*25.4/72),
                                  (b'18 36 m 234 36 l S 54 54 108 108 re 54 54 108 108 re f*', 76.2)):
                with self.subTest(paper=paper, ops=ops):
                    result,layout = repage(pdf_stream(ops,288),paper)
                    self.assertEqual(layout['output_page_count'],1)
                    self.assertAlmostEqual(length(result),expected,delta=.05)

    def test_single_visible_cubic_with_fixed_endpoints(self):
        result, _ = repage(pdf_stream(b'20 20 m 20 870.3937 870.3937 870.3937 870.3937 20 c S'))
        segments=ink(result)
        path=LineString([segments[0][0]]+[edge[1] for edge in segments])
        x,y=path.coords[0]
        for step in range(1001):
            t=step/1000
            p=Point(x+850.3937*(3*t*t-2*t**3),y-3*850.3937*t*(1-t))
            self.assertLess(p.distance(path)*25.4/72,1)

    def test_verified_grid_preserves_ink_after_stitching_and_retiling(self):
        with fitz.open('pdf',tiled_pdf()) as doc:
            base=doc.tobytes()
            p=doc[4]
            p.draw_line((100,150),(388,150),dashes='[24 12] 6')
            p.draw_polyline([(100,250),(260,250),(120,350)],color=None,fill=(0,0,0),closePath=False)
            variant=doc.tobytes()
        for paper in ('SINGLE','A4'):
            with self.subTest(paper=paper):
                before,_=repage(base,paper)
                after,layout=repage(variant,paper)
                self.assertEqual(layout['layout_confidence'],'high')
                self.assertEqual((layout['source_layout']['rows'],layout['source_layout']['columns']),(3,3))
                target=(192+160+math.hypot(140,100)+math.hypot(20,100))*25.4/72
                self.assertAlmostEqual(length(after)-length(before),target,delta=.12)

    def test_dash_too_dense_to_plot_can_still_be_printed_as_original_pdf(self):
        data = pdf_stream(b'[1 1] 0 d 18 90 m 234 90 l S', 288)
        with patch('app.services.pdf_dash_geometry._work_limit',return_value=8):
            result, layout = repage(data)
        self.assertEqual(layout['layout_source'], 'source_page')
        with fitz.open('pdf', result) as doc:
            drawings = doc[0].get_drawings()
            self.assertTrue(any(d.get('dashes', '').replace(' ', '') == '[11]0' for d in drawings))
            self.assertTrue(any(abs(d['rect'].width - 216) < .01 for d in drawings))

    def test_invalid_requests_do_not_fall_back_to_an_unrelated_page(self):
        with self.assertRaisesRegex(ValueError, '纸张'):
            repage(pdf_stream(b'10 10 m 100 100 l S', 200), 'unknown')

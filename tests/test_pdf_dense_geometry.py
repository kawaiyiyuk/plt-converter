import unittest

import pymupdf as fitz
from shapely import MultiLineString, box

from app.services.pdf_fill_geometry import fill_paths
from test_pdf_conversion_visibility import _convert
from test_pdf_paint_visibility import _pdf


class PdfDenseGeometryTest(unittest.TestCase):
    def test_tessellated_fill_has_only_its_exterior_and_hole(self):
        tiles = [('re', (x, y, x + 1, y + 1), 1)
                 for x in range(135) for y in range(131)
                 if not (40 <= x < 44 and 50 <= y < 52)]
        paths = fill_paths({'items': tiles, 'type': 'f'}, fitz)
        actual = MultiLineString([list(map(tuple, ring)) for ring in paths])
        expected = box(0, 0, 135, 131).difference(box(40, 50, 44, 52)).boundary
        self.assertEqual(len(paths), 2)
        self.assertTrue(actual.equals(expected))
        self.assertEqual(actual.length, expected.length)

    def test_tessellated_fill_does_not_turn_clip_edges_into_cut_lines(self):
        clip = b'q 11 15 99 116 re 13 48 6 12 re W* n '
        tiles = b' '.join(f'{x} {y} 1 1 re'.encode()
                          for x in range(15, 150) for y in range(12, 143)
                          if not (55 <= x < 59 and 62 <= y < 64))
        paths = MultiLineString(_convert(_pdf(clip + tiles + b' f Q'))[0])
        hole = box(55, 62, 59, 64).exterior.coords
        expected = MultiLineString([[(15, 15), (15, 48)], [(15, 60), (15, 131)], hole])
        self.assertTrue(paths.equals(expected))
        self.assertEqual(paths.length, expected.length)

    def test_many_curved_covers_keep_visible_gaps_and_newer_ink(self):
        # 曲线都与原实线相交，保留裁切中的内孔以及白色盖住后新画的笔迹。
        line = b'q 5 30 190 40 re 45 40 5 20 re W* n 10 50 m 190 50 l S Q '
        with fitz.open('pdf', _pdf(line)) as document:
            page = document[0]
            centers = list(range(20, 182, 3))
            for x in centers:
                page.draw_circle((x, 100), 1, color=None, fill=(1, 1, 1))
            page.draw_line((19.5, 100), (20.5, 100))
            source = document.tobytes()
        paths = MultiLineString(_convert(source)[0])
        intervals = [(10, 190)]
        for lo, hi in [(45, 50), *((x - 1, x + 1) for x in centers)]:
            intervals = [(a, b) for left, right in intervals
                         for a, b in ((left, min(lo, right)), (max(hi, left), right)) if a < b]
        expected = MultiLineString([[(lo, 50), (hi, 50)] for lo, hi in intervals]
                                   + [[(19.5, 50), (20.5, 50)]])
        self.assertTrue(paths.equals(expected), (paths.symmetric_difference(expected).length, paths.length))
        self.assertAlmostEqual(paths.length, expected.length)

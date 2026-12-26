import unittest

import pymupdf as fitz

from test_pdf_conversion_visibility import _convert


class ParallelScanTest(unittest.TestCase):
    def test_light_gutter_between_two_dark_strokes_is_not_a_thick_line(self):
        for vertical in (False, True):
            with self.subTest(vertical=vertical), fitz.open() as source, fitz.open() as doc:
                p = source.new_page(width=180, height=180)
                for center, width in [(50, .6), (50.9, .6), (99, 1.2)]:
                    a, b = (20, center), (160, center)
                    p.draw_line(a[::-1] if vertical else a, b[::-1] if vertical else b, width=width)
                pix = p.get_pixmap(matrix=fitz.Matrix(4, 4), colorspace=fitz.csGRAY)
                paper = doc.new_page(width=180, height=180)
                paper.insert_image(paper.rect, pixmap=pix)
                paths, result = _convert(doc.tobytes(), simple_mode=True)
                self.assertEqual(len(paths), 3)
                offsets = sorted(line[0][0] if vertical else 180 - line[0][1] for line in paths)
                for actual, expected in zip(offsets, (50, 50.9, 99)):
                    self.assertAlmostEqual(actual, expected, delta=.26)
                self.assertNotIn('mixed_image_omissions', result)

    def test_distant_a0_tiles_do_not_share_a_low_resolution_canvas(self):
        with fitz.open() as source, fitz.open() as doc:
            p = source.new_page(width=180, height=180)
            for y in (50, 51.2):
                p.draw_line((20, y), (160, y), width=.6)
            pix = p.get_pixmap(matrix=fitz.Matrix(4, 4), colorspace=fitz.csGRAY)
            w, h = 841 * 72 / 25.4, 1189 * 72 / 25.4
            paper = doc.new_page(width=w, height=h)
            paper.insert_image((0, 0, 180, 180), pixmap=pix)
            paper.insert_image((w-180, h-180, w, h), pixmap=pix)
            paths, info = _convert(doc.tobytes(), simple_mode=True)
            self.assertEqual(len(paths), 4)
            self.assertEqual((info['width_mm'], info['height_mm']), (841, 1189))
            for y, expected in zip(sorted(h - path[0][1] for path in paths), (50, 51.2, h-130, h-128.8)):
                self.assertAlmostEqual(y, expected, delta=.26)

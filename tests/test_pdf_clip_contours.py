import unittest

import pymupdf as fitz

from test_pdf_conversion_visibility import _convert


_OUTER = b'20 20 100 100 re'
_FULL = [[(20, 50), (120, 50)]]
_WITH_HOLE = [[(20, 50), (40, 50)], [(80, 50), (120, 50)]]


def _clipped_pdf(inner, rule, *, page_rotation=0, transform=b''):
    with fitz.open() as document:
        page = document.new_page(width=200, height=200)
        xref = document.get_new_xref()
        document.update_object(xref, '<<>>')
        document.update_stream(
            xref,
            b' '.join((b'q', transform, _OUTER, inner, rule, b'n 0 50 m 200 50 l S Q')),
        )
        page.set_contents(xref)
        page.set_rotation(page_rotation)
        return document.tobytes()


class PdfClipContoursTest(unittest.TestCase):
    def test_winding_and_even_odd_rules_use_the_path_direction(self):
        cases = (
            (b'40 40 40 40 re', _FULL),
            (b'40 40 m 40 80 l 80 70 l 80 40 l h', _WITH_HOLE),
            (b'40 40 m 80 40 l 80 70 l 40 80 l h', _FULL),
            (b'40 40 m 40 80 l 80 70 l 80 40 l 40 40 l h', _WITH_HOLE),
            (b'40 40 m 80 40 l 80 70 l 40 80 l 40 40 l h', _FULL),
            (b'80 40 -40 40 re', _WITH_HOLE),
            (b'40 80 40 -40 re', _WITH_HOLE),
            (b'80 80 -40 -40 re', _FULL),
        )
        for inner, winding_expected in cases:
            for rule, expected in ((b'W', winding_expected), (b'W*', _WITH_HOLE)):
                source = _clipped_pdf(inner, rule)
                for simple_mode in (False, True):
                    with self.subTest(inner=inner, rule=rule, simple_mode=simple_mode):
                        actual, _ = _convert(source, simple_mode=simple_mode)
                        self.assertEqual(actual, expected)

    def test_winding_is_preserved_through_every_page_rotation(self):
        expected = {
            0: [[(20, 50), (40, 50)], [(80, 50), (120, 50)]],
            90: [[(50, 180), (50, 160)], [(50, 120), (50, 80)]],
            180: [[(180, 150), (160, 150)], [(120, 150), (80, 150)]],
            270: [[(150, 20), (150, 40)], [(150, 80), (150, 120)]],
        }
        for rotation, paths in expected.items():
            with self.subTest(rotation=rotation):
                source = _clipped_pdf(b'80 40 -40 40 re', b'W', page_rotation=rotation)
                self.assertEqual(_convert(source)[0], paths)

    def test_winding_agrees_between_rectangles_and_lines_under_content_transforms(self):
        cases = (
            (b'-1 0 0 1 200 0 cm', [[(180, 50), (160, 50)], [(120, 50), (80, 50)]]),
            (b'1 0 0 -1 0 200 cm', [[(20, 150), (40, 150)], [(80, 150), (120, 150)]]),
            (b'0 1 -1 0 200 0 cm', [[(150, 20), (150, 40)], [(150, 80), (150, 120)]]),
        )
        for transform, expected in cases:
            with self.subTest(transform=transform):
                source = _clipped_pdf(b'40 40 m 40 80 l 80 80 l 80 40 l h',
                                      b'W', transform=transform)
                self.assertEqual(_convert(source)[0], expected)

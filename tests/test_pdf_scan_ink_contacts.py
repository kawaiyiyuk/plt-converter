import unittest

import pymupdf as fitz
from shapely import LineString

from app.services.pdf_to_plt import convert_pdf_to_plt
from app.services.plt_parser import parse_plt


_SIDE = 240
_PIXELS_PER_POINT = 96 / 72
_MM_PER_PIXEL = 25.4 / 96


def _scanned_stroke(*, vertical=False, extension=1, fork=False, pale_edge=False,
                    groove=None, weak_arm=None):
    pixels = bytearray(b'\xff' * (_SIDE * _SIDE))

    def fill(left, top, right, bottom, shade=0):
        for y in range(top, bottom):
            for x in range(left, right):
                pixels[x * _SIDE + y if vertical else y * _SIDE + x] = shade

    fill(30, 97, 190, 104)
    if extension:
        fill(108, 97 - extension, 121, 104 + extension)
    if fork:
        fill(112, 70, 117, 97)
    if pale_edge:
        fill(107, 70, 122, 97, shade=225)
    if groove:
        fill(*groove, shade=200)
    if weak_arm:
        shade, height, width = weak_arm
        fill(114, 96 - height, 114 + width, 96, shade=shade)
    scan = fitz.Pixmap(fitz.csGRAY, _SIDE, _SIDE, bytes(pixels), False)
    with fitz.open() as document:
        page = document.new_page(width=_SIDE / _PIXELS_PER_POINT, height=_SIDE / _PIXELS_PER_POINT)
        page.insert_image(page.rect, pixmap=scan)
        return document.tobytes(deflate=True)


def _convert(pdf, **options):
    return convert_pdf_to_plt(pdf, {'simple_mode': True, **options}, independent_tool=True, merge_over_limit=True)


class PdfScanInkContactsTest(unittest.TestCase):
    def test_uniform_open_stroke_keeps_one_straight_line_through_a_compact_thickening(self):
        for vertical in (False, True):
            with self.subTest(vertical=vertical):
                plt, layout = _convert(_scanned_stroke(vertical=vertical))
                shapes = parse_plt(plt)['shapes']
                self.assertEqual(len(shapes), 1)
                actual = LineString([(point['x'] / 40, point['y'] / 40) for point in shapes[0]['points']])
                ends = [(30.5, 100.5), (189.5, 100.5)]
                if vertical:
                    ends = [(y, x) for x, y in ends]
                expected = LineString([(x * _MM_PER_PIXEL, (_SIDE - y) * _MM_PER_PIXEL) for x, y in ends])
                self.assertLess(actual.hausdorff_distance(expected), 0.35)
                self.assertFalse(layout.get('mixed_image_omissions'))

    def test_visible_fork_larger_widening_and_pale_ink_remain_uncertain(self):
        for options in ({'extension': 3}, {'fork': True}, {'pale_edge': True}):
            with self.subTest(options=options):
                with self.assertRaisesRegex(ValueError, '第 1 页.*实心图形.*无法确认完整的裁片轮廓'):
                    _convert(_scanned_stroke(**options))

    def test_gray_groove_still_prevents_merging_parallel_strokes_at_an_ink_contact(self):
        for vertical in (False, True):
            groove = (30, 100, 190, 101)
            clean, _ = _convert(_scanned_stroke(vertical=vertical, extension=0, groove=groove))
            self.assertEqual(len(parse_plt(clean)['shapes']), 2)
            for section in (groove, (50, 100, 160, 101)):
                with self.subTest(vertical=vertical, section=section):
                    with self.assertRaisesRegex(ValueError, '第 1 页.*实心图形.*无法确认完整的裁片轮廓'):
                        _convert(_scanned_stroke(vertical=vertical, groove=section))

    def test_narrow_weak_branch_is_preserved_as_an_uncertain_contact(self):
        for vertical in (False, True):
            for weak_arm in ((225, 7, 1), (245, 30, 1), (245, 30, 3), (245, 30, 5)):
                with self.subTest(vertical=vertical, weak_arm=weak_arm):
                    with self.assertRaisesRegex(ValueError, '第 1 页.*实心图形.*无法确认完整的裁片轮廓'):
                        _convert(_scanned_stroke(vertical=vertical, weak_arm=weak_arm))

    def test_uncertain_page_is_required_until_the_caller_selects_the_other_page(self):
        with fitz.open() as document, fitz.open(stream=_scanned_stroke()) as straight, \
                fitz.open(stream=_scanned_stroke(fork=True)) as branched:
            document.insert_pdf(straight)
            document.insert_pdf(branched)
            pdf = document.tobytes(deflate=True)

        with self.assertRaisesRegex(ValueError, '第 2 页.*实心图形'):
            _convert(pdf, rows=1, columns=2, page_slots=[0, 1], enabled_pages=[0, 1])
        plt, _ = _convert(pdf, rows=1, columns=1, page_slots=[0], enabled_pages=[0])
        self.assertEqual(len(parse_plt(plt)['shapes']), 1)

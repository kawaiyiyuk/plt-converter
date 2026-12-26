import unittest

import pymupdf as fitz
from shapely import LineString

from app.services.pdf_to_plt import convert_pdf_to_plt
from app.services.plt_parser import parse_plt


_SHEET = (540, 560)
_MAIN_OUTLINE = (60, 60, 480, 430)
_SMALL_OUTLINE = (180, 470, 180 + 50 * 72 / 25.4, 470 + 20 * 72 / 25.4)


def _scan(mark, *, small_outline, rotation=0, shade=0, mark_above=True, oval=False):
    with fitz.open() as source, fitz.open() as document:
        image = source.new_page(width=_SHEET[0], height=_SHEET[1])
        if mark is not None:
            draw_mark = image.draw_oval if oval else image.draw_rect
            draw_mark(mark, color=None, fill=(shade,) * 3, overlay=mark_above)
        image.draw_rect(_MAIN_OUTLINE, width=1.2, overlay=not mark_above)
        if small_outline:
            image.draw_rect(_SMALL_OUTLINE, width=1)
        scan = image.get_pixmap(matrix=fitz.Matrix(2, 2), colorspace=fitz.csGRAY)
        page = document.new_page(width=_SHEET[0], height=_SHEET[1])
        page.insert_image(page.rect, pixmap=scan)
        page.set_rotation(rotation)
        return document.tobytes(deflate=True)


def _convert(pdf, simple_mode):
    return convert_pdf_to_plt(
        pdf, {'simple_mode': simple_mode, 'allow_plain_fallback': simple_mode},
        independent_tool=True, merge_over_limit=True,
    )


def _paths(plt):
    return sorted([
        LineString([(point['x'] / 40, point['y'] / 40) for point in shape['points']])
        for shape in parse_plt(plt)['shapes']
    ], key=lambda path: -path.length)


def _expected(rect, rotation):
    left, top, right, bottom = rect
    points = [(left, top), (right, top), (right, bottom), (left, bottom), (left, top)]
    if rotation == 90:
        points = [(_SHEET[1] - y, _SHEET[0] - x) for x, y in points]
    else:
        points = [(x, _SHEET[1] - y) for x, y in points]
    return LineString([(x * 25.4 / 72, y * 25.4 / 72) for x, y in points])


class PdfScanTouchingMarkTest(unittest.TestCase):
    def test_two_sided_measured_stroke_keeps_closed_outline_and_dimensions(self):
        for simple_mode in (False, True):
            for small_outline, rotation in ((False, 0), (True, 0), (True, 90)):
                with self.subTest(simple_mode=simple_mode, small_outline=small_outline, rotation=rotation):
                    source = _scan((148, 56, 158, 66), small_outline=small_outline, rotation=rotation)
                    plt, layout = _convert(source, simple_mode)
                    paths = _paths(plt)
                    expected = [_MAIN_OUTLINE, _SMALL_OUTLINE] if small_outline else [_MAIN_OUTLINE]
                    self.assertEqual(len(paths), len(expected))
                    for path, rectangle in zip(paths, expected):
                        self.assertTrue(path.is_ring)
                        self.assertLess(path.hausdorff_distance(_expected(rectangle, rotation)), 0.5)
                    self.assertEqual(layout['mixed_image_omissions'][0]['page_number'], 1)

    def test_corner_or_wide_mark_cannot_pass_on_the_strength_of_a_small_ring(self):
        for simple_mode in (False, True):
            for mark in ((476, 56, 486, 66), (120, 50, 180, 100)):
                with self.subTest(simple_mode=simple_mode, mark=mark):
                    with self.assertRaisesRegex(ValueError, '第 1 页.*实心图形.*无法确认完整的裁片轮廓.*PDF 纸张转换'):
                        _convert(_scan(mark, small_outline=True), simple_mode)


    def test_gray_cover_with_no_visible_ink_rejects_the_incomplete_result(self):
        for simple_mode in (False, True):
            for shade in (0.83, 0.88, 0.94):
                with self.subTest(simple_mode=simple_mode, shade=shade):
                    source = _scan((148, 56, 158, 66), small_outline=True, shade=shade)
                    with self.assertRaisesRegex(ValueError, '第 1 页.*无法确认完整的裁片轮廓.*PDF 纸张转换'):
                        _convert(source, simple_mode)

    def test_gray_ink_under_the_same_dark_band_keeps_both_rings(self):
        for simple_mode in (False, True):
            with self.subTest(simple_mode=simple_mode):
                source = _scan((148, 56, 158, 66), small_outline=True, shade=0.88, mark_above=False)
                plt, layout = _convert(source, simple_mode)
                paths = _paths(plt)
                self.assertEqual(len(paths), 2)
                for path, rectangle in zip(paths, (_MAIN_OUTLINE, _SMALL_OUTLINE)):
                    self.assertTrue(path.is_ring)
                    self.assertLess(path.hausdorff_distance(_expected(rectangle, 0)), 0.5)
                self.assertEqual(layout['mixed_image_omissions'][0]['page_number'], 1)

    def test_separate_gray_mark_does_not_block_the_outline(self):
        source = _scan((148, 80, 158, 90), small_outline=True, shade=0.88)
        plt, layout = _convert(source, True)
        self.assertEqual(len(_paths(plt)), 2)
        self.assertTrue(all(path.is_ring for path in _paths(plt)))
        self.assertEqual(layout['mixed_image_omissions'][0]['page_number'], 1)


    def test_pale_shapes_use_only_the_dark_outline(self):
        marks = (
            ((148, 58, 158, 62), False),
            ((148, 57.5, 164, 62.5), False),
            ((148, 57, 154, 63), True),
            ((148, 57, 164, 63), True),
        )
        for mark, oval in marks:
            for simple_mode in (False, True):
                with self.subTest(mark=mark, simple_mode=simple_mode):
                    covered = _scan(mark, small_outline=True, shade=0.88, oval=oval)
                    with self.assertRaisesRegex(ValueError, '第 1 页.*无法确认完整的裁片轮廓.*PDF 纸张转换'):
                        _convert(covered, simple_mode)
                    lining = _scan(mark, small_outline=True, shade=0.88, oval=oval, mark_above=False)
                    plt, layout = _convert(lining, simple_mode)
                    paths = _paths(plt)
                    self.assertEqual(len(paths), 2)
                    for path, rectangle in zip(paths, (_MAIN_OUTLINE, _SMALL_OUTLINE)):
                        self.assertTrue(path.is_ring)
                        self.assertLess(path.hausdorff_distance(_expected(rectangle, 0)), 0.5)
                    self.assertEqual(layout['mixed_image_omissions'][0]['page_number'], 1)


    def test_oversized_pale_region_keeps_only_a_verifiable_outline(self):
        mark = (100, 50, 370, 225)
        for simple_mode in (False, True):
            with self.subTest(simple_mode=simple_mode):
                covered = _scan(mark, small_outline=True, shade=0.88)
                with self.assertRaisesRegex(ValueError, '第 1 页.*无法确认完整的裁片轮廓.*PDF 纸张转换'):
                    _convert(covered, simple_mode)
                lining = _scan(mark, small_outline=True, shade=0.88, mark_above=False)
                plt, layout = _convert(lining, simple_mode)
                paths = _paths(plt)
                self.assertEqual(len(paths), 2)
                for path, rectangle in zip(paths, (_MAIN_OUTLINE, _SMALL_OUTLINE)):
                    self.assertTrue(path.is_ring)
                    self.assertLess(path.hausdorff_distance(_expected(rectangle, 0)), 0.5)
                self.assertEqual(layout['mixed_image_omissions'][0]['page_number'], 1)

    def test_oversized_separate_mark_still_allows_both_outlines(self):
        for shade in (0, 0.88):
            with self.subTest(shade=shade):
                source = _scan((100, 130, 370, 305), small_outline=True, shade=shade)
                plt, layout = _convert(source, True)
                paths = _paths(plt)
                self.assertEqual(len(paths), 2)
                self.assertTrue(all(path.is_ring for path in paths))
                self.assertEqual(layout['mixed_image_omissions'][0]['page_number'], 1)

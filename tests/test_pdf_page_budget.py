"""页外绘图只从 PDF 转 PLT 的对象预算排除。"""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import pymupdf as fitz

from app.services.pdf_layout_optimizer import optimize_conversion_layout, optimize_pdf_layout
from app.services.pdf_to_plt import convert_pdf_to_plt, inspect_pdf, validate_pdf_complexity
from app.services.plt_parser import parse_plt


def source(*, outside=0, touched=False, rotation=0, inside_count=0, user_unit=1):
    with fitz.open() as doc:
        page = doc.new_page(width=200, height=250)
        # Draw separate operators so MuPDF emits independently counted objects.
        ops = [b'1 w -10 60 m 210 60 l S 80 -40 m 80 290 l S']
        if outside:
            ops.extend([b'1 w -100 -80 m -110 -40 250 -70 270 -90 c S',
                        b'1 g -110 70 15 50 re B'] * (outside // 2))
        if touched:
            # The centerline is outside CropBox; the pen reaches into it.
            ops.append(b'8 w 201 70 m 201 135 l S')
        for y in range(inside_count):
            ops.append(f'1 w 10 {100+y/20} m 30 {100+y/20} l S'.encode())
        ref = doc.get_new_xref()
        doc.update_object(ref, '<<>>')
        doc.update_stream(ref, b'\n'.join(ops))
        page.set_contents(ref)
        if user_unit != 1:
            doc.xref_set_key(page.xref, 'UserUnit', str(user_unit))
        page.set_rotation(rotation)
        return doc.tobytes()


class PageBudgetTest(unittest.TestCase):
    def test_preview_and_conversion_ignore_off_page_budget_but_keep_crossings(self):
        for rotation, user_unit in ((0, 1), (90, 1), (180, 2), (270, 2)):
            with self.subTest(rotation=rotation, user_unit=user_unit), patch.dict(
                    os.environ, {'PDF_MAX_DRAWINGS': '1000'}):
                expected, meta = convert_pdf_to_plt(
                    source(rotation=rotation, user_unit=user_unit), independent_tool=True)
                pdf = source(outside=1010, rotation=rotation, user_unit=user_unit)
                with tempfile.TemporaryDirectory() as folder:
                    result = inspect_pdf(pdf, Path(folder), 'page-budget', independent_tool=True)
                    self.assertEqual(len(result), 1)
                out, layout = convert_pdf_to_plt(pdf, independent_tool=True)
                self.assertEqual((out, layout), (expected, meta))
                self.assertEqual(len(parse_plt(out)['shapes']), 2)

    def test_affine_and_square_cap_pen_can_reach_inside_the_page(self):
        from app.services.pdf_to_plt import _count_page_drawings

        for stroke in (
                b'4 w 1 j 2 J -2.5 10 m -9 16.5 l S',
                b'1 0 1 1 -2.5 50 cm 4 w 1 j 0 J 10 -10 m -10 10 l S'):
            with self.subTest(stroke=stroke), fitz.open() as doc:
                page = doc.new_page(width=60, height=100)
                ref = doc.get_new_xref()
                doc.update_object(ref, '<<>>')
                doc.update_stream(ref, stroke)
                page.set_contents(ref)
                # MuPDF 的日志框在这两种笔头例子中确实没有进入页面。
                self.assertGreaterEqual(len(page.get_bboxlog()), 1)
                self.assertLess(page.get_bboxlog()[0][1][2], 0)
                self.assertEqual(_count_page_drawings(page, page.get_cdrawings(), fitz), 1)

    def test_touching_or_crossing_ink_is_still_counted(self):
        with patch.dict(os.environ, {'PDF_MAX_DRAWINGS': '1000'}):
            for rotation in (0, 90, 180, 270):
                with self.subTest(rotation=rotation):
                    for touched in (False, True):
                        data = source(inside_count=998, touched=touched, rotation=rotation)
                        with fitz.open(stream=data, filetype='pdf') as doc:
                            if touched:
                                with self.assertRaisesRegex(ValueError, '矢量路径数量'):
                                    validate_pdf_complexity(doc, fitz=fitz, independent_tool=True)
                            else:
                                validate_pdf_complexity(doc, fitz=fitz, independent_tool=True)

    def test_empty_stroke_does_not_shift_the_next_visible_paint_match(self):
        from app.services.pdf_to_plt import _count_page_drawings
        with fitz.open() as doc:
            page = doc.new_page(width=100, height=100)
            ref = doc.get_new_xref()
            doc.update_object(ref, '<<>>')
            doc.update_stream(ref, b'10 10 m S 1 w -90 20 m -90 80 l S '
                                   b'8 w -2 20 m -2 80 l S')
            page.set_contents(ref)
            drawings = page.get_cdrawings()
            self.assertEqual(len(drawings), 2)
            self.assertEqual(_count_page_drawings(page, drawings, fitz), 1)
            # Put a just-touching fill and another off-page record on the same page.
            doc.update_stream(ref, doc.xref_stream(ref) + b' 70 50 40 30 re f 1 w -40 10 m -40 60 l S')
            drawings = page.get_cdrawings()
            self.assertEqual(_count_page_drawings(page, drawings, fitz), 2)


    def test_layout_suggestion_uses_the_same_budget_only_for_standalone_pdf_to_plt(self):
        pdf = source(outside=1010)
        with patch.dict(os.environ, {'PDF_MAX_DRAWINGS': '1000'}):
            result = optimize_conversion_layout(pdf)
            self.assertIn('source', result)
            with self.assertRaisesRegex(ValueError, '矢量路径数量'):
                optimize_pdf_layout(pdf, exact_clips=True)

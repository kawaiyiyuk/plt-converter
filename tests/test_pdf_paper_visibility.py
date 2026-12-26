"""Read back original image, paths, and text from real repagination output."""
import unittest
from unittest.mock import Mock, patch

import pymupdf as fitz

from app.services.pdf_layout_optimizer import optimize_pdf_layout
from app.services.pdf_renderer import MM_TO_PT as PT
from app.services.pdf_to_pdf import convert_pdf_to_pdf, pdf_page_count
from app.services.pdf_to_plt import PdfNativeClipError
from test_pdf_cover_filter import add_body_page


MARGIN = 10 * PT
BLUE = (0, 0, 255)
SCAN_BOX = fitz.Rect(20, 30, 100, 110)


def add_scan(page, *, mixed=True):
    scan = fitz.Pixmap(fitz.csRGB, 12, 12, bytes(BLUE) * 144, False)
    page.insert_image(SCAN_BOX, pixmap=scan)
    page.insert_text((16, 160), 'SLEEVE XL')
    if mixed:
        page.draw_line((20, 130), (80, 130), color=(0, 0, 0))


def color_at(page, x, y):
    return page.get_pixmap(clip=fitz.Rect(int(x), int(y), int(x) + 1, int(y) + 1)).pixel(0, 0)


class PdfPaperVisibilityTest(unittest.TestCase):
    def assert_coordinates(self, actual, expected):
        for value, target in zip(actual, expected, strict=True):
            self.assertAlmostEqual(value, target, places=2)

    def test_single_scan_or_mixed_keeps_original_ink_and_size_with_single_page_margin(self):
        for mixed in (False, True):
            for pagewise in (False, True):
                with self.subTest(mixed=mixed, pagewise=pagewise), fitz.open() as original:
                    add_scan(original.new_page(width=400, height=500), mixed=mixed)
                    data = original.tobytes()
                    pdf, layout = convert_pdf_to_pdf(
                        data, {'paper_size': 'SINGLE', 'allow_pagewise_fallback': pagewise},
                    )
                    self.assertNotIn('layout_fallback', layout)
                    self.assertEqual(layout['output_page_count'], 1)
                    self.assertAlmostEqual(layout['output_width_mm'], 400 / PT + 20, places=2)
                    self.assertAlmostEqual(layout['output_height_mm'], 500 / PT + 20, places=2)
                    with fitz.open('pdf', pdf) as output:
                        page = output[0]
                        self.assertIn('SLEEVE XL', page.get_text())
                        self.assert_coordinates(
                            page.get_image_info()[0]['bbox'], SCAN_BOX + (MARGIN,) * 4,
                        )
                        self.assertEqual(color_at(page, MARGIN + 40, MARGIN + 50), BLUE)
                        self.assertIn('5 cm / 50 mm', page.get_text())
                        self.assertEqual(layout['target_layout']['scale_marker_mm'], 50)
                        red_marks = [item for draw in page.get_drawings() if draw.get('color') == (1, 0, 0)
                                     for item in draw['items'] if item[0] == 'l']
                        self.assertAlmostEqual((red_marks[0][2].x - red_marks[0][1].x) / PT, 50, places=2)
                        self.assertLess(red_marks[0][1].y, MARGIN)
                        if mixed:
                            line = next(item for draw in page.get_drawings()
                                        if draw.get('color') == (0, 0, 0)
                                        for item in draw['items'] if item[0] == 'l')
                            self.assert_coordinates(line[1], (MARGIN + 20, MARGIN + 130))
                            self.assert_coordinates(line[2], (MARGIN + 80, MARGIN + 130))

    def test_full_a4_scan_with_vector_stays_on_one_sheet_and_retains_edge_content(self):
        with fitz.open() as original:
            page = original.new_page(width=595, height=842)
            add_scan(page)
            page.draw_line((4, 765), (590, 765))
            pdf, layout = convert_pdf_to_pdf(
                original.tobytes(), {'paper_size': 'A4', 'allow_pagewise_fallback': True},
            )
        self.assertEqual(layout['output_page_count'], 1)
        self.assertNotIn('layout_fallback', layout)
        with fitz.open('pdf', pdf) as output:
            page = output[0]
            self.assertEqual(page.get_text().strip(), 'SLEEVE XL')
            self.assertEqual(color_at(page, 40, 50), BLUE)
            self.assertTrue(any(
                item[0] == 'l' and abs(item[2].x - item[1].x - 586) < .01
                for path in page.get_drawings() for item in path['items']
            ))

    def test_transparent_scan_and_overlying_vector_remain_visible_at_same_coordinates(self):
        with fitz.open() as original:
            page = original.new_page(width=150, height=150)
            page.draw_rect((30, 30, 110, 110), fill=(0, 1, 0), color=None)
            scan = fitz.Pixmap(fitz.csRGB, 8, 8, bytes([0, 0, 128, 128]) * 64, True)
            page.insert_image((45, 45, 125, 125), pixmap=scan)
            page.draw_line((45, 70), (125, 70), color=(0, 0, 0), width=4)
            original_pixels = [color_at(page, *point) for point in ((60, 60), (60, 70), (100, 120))]
            self.assertEqual(original_pixels[1], (0, 0, 0))
            pdf, _result = convert_pdf_to_pdf(original.tobytes(), {'paper_size': 'SINGLE'})
        with fitz.open('pdf', pdf) as output:
            page = output[0]
            for (x, y), expected in zip(((60, 60), (60, 70), (100, 120)), original_pixels, strict=True):
                for actual_channel, expected_channel in zip(
                    color_at(page, x + MARGIN, y + MARGIN), expected, strict=True,
                ):
                    self.assertAlmostEqual(actual_channel, expected_channel, delta=1)
            self.assertEqual(color_at(page, MARGIN + 60, MARGIN + 70), (0, 0, 0))
            self.assert_coordinates(
                page.get_image_info()[0]['bbox'], fitz.Rect(45, 45, 125, 125) + (MARGIN,) * 4,
            )

    def test_original_page_rendering_keeps_existing_input_budget(self):
        with fitz.open() as original:
            add_scan(original.new_page(width=1100, height=1100))
            with patch.dict('os.environ', {'PDF_MAX_TOTAL_PIXELS': '1000000'}):
                with self.assertRaisesRegex(ValueError, '页面总像素量超过服务器限制'):
                    convert_pdf_to_pdf(original.tobytes(), {'paper_size': 'SINGLE'})

    def test_mixed_and_blank_pages_preserved_even_if_vector_seams_match(self):
        with fitz.open() as original:
            add_scan(original.new_page(width=400, height=500))
            original.new_page(width=350, height=420)
            for i in range(9):
                add_body_page(original, i).insert_text((76, 86), f'BODY {i+1}')
            data = original.tobytes()
        for paper in ('SINGLE', 'A4'):
            with self.subTest(paper=paper), patch('app.services.pdf_to_pdf.convert_pdf_to_plt') as to_plt:
                pdf, layout = convert_pdf_to_pdf(data, {'paper_size': paper, 'allow_pagewise_fallback': True})
                to_plt.assert_not_called()
                self.assertEqual(layout['layout_fallback'], 'pagewise')
                self.assertEqual(layout['skipped_page_indexes'], [])
                self.assertEqual(layout['output_page_count'], 11)
                with fitz.open('pdf', pdf) as output:
                    self.assertEqual([page.get_text().strip() for page in output],
                                     ['SLEEVE XL', '', *(f'BODY {i+1}' for i in range(9))])
                    self.assertEqual(output[0].get_image_info()[0]['width'], 12)
                    self.assertFalse(output[1].get_drawings())

    def test_rendered_image_stops_stitching_even_when_vector_seams_are_high_confidence(self):
        with fitz.open() as original:
            for i in range(9):
                page = add_body_page(original, i)
                if i == 4:
                    add_scan(page)
            data = original.tobytes()

        self.assertEqual(optimize_pdf_layout(data, shared_layout=True)['confidence'], 'high')
        with self.assertRaisesRegex(ValueError, '图片.*逐页'):
            convert_pdf_to_pdf(data, {'paper_size': 'A4'})
        rendered, layout = convert_pdf_to_pdf(data, {'paper_size': 'SINGLE', 'allow_pagewise_fallback': True})
        self.assertEqual(layout['layout_fallback'], 'pagewise')
        with fitz.open('pdf', rendered) as output:
            self.assertEqual(len(output), 9)
            self.assertEqual(output[4].get_text().strip(), 'SLEEVE XL')
            self.assertEqual(color_at(output[4], 50, 55), BLUE)
            paths = output[4].get_drawings()
            self.assertTrue(any(
                item[0] == 'l' and tuple(item[1]) == (20, 130) and tuple(item[2]) == (80, 130)
                for path in paths for item in path['items']
            ))
            self.assertGreater(len(paths), 4)

    def test_vertical_marker_and_small_sheet_without_space_for_marker(self):
        for width, height, expected in [(40, 130, 50), (50, 50, 0)]:
            with self.subTest(width=width, height=height), fitz.open() as original:
                page = original.new_page(width=width, height=height)
                scan = fitz.Pixmap(fitz.csRGB, 4, 4, bytes(BLUE) * 16, False)
                page.insert_image(fitz.Rect(5, 5, 25, 25), pixmap=scan)
                data, layout = convert_pdf_to_pdf(original.tobytes(), {'paper_size': 'SINGLE'})
                self.assertEqual(layout['target_layout']['scale_marker_mm'], expected)
                with fitz.open('pdf', data) as out:
                    page = out[0]
                    self.assert_coordinates(page.rect, (0, 0, width + 2 * MARGIN, height + 2 * MARGIN))
                    self.assertEqual(color_at(page, MARGIN + 10, MARGIN + 10), BLUE)
                    if expected:
                        red = next(draw for draw in page.get_drawings() if draw['color'] == (1, 0, 0))
                        first_mark = red['items'][0]
                        self.assertAlmostEqual((first_mark[2].y - first_mark[1].y) / PT, 50, places=2)
                        self.assertLess(first_mark[1].x, MARGIN)
                    else:
                        self.assertEqual(page.get_drawings(), [])

    def test_unreadable_page_tree_fails_preflight_at_first_missing_page(self):
        with fitz.open() as original:
            original.new_page()
            data = original.tobytes()
        self.assertEqual(pdf_page_count(data), 1)
        corrupt = data.replace(b'/Count 1', b'/Count 2')
        self.assertNotEqual(corrupt, data)
        with self.assertRaisesRegex(ValueError, '第 2 页无法读取，请检查 PDF 是否完整'):
            pdf_page_count(corrupt)

    def test_page_preflight_keeps_service_failures_distinct_and_closes_document(self):
        for failure in (MemoryError('memory exhausted'), TimeoutError('time budget exceeded')):
            with self.subTest(failure=type(failure)):
                document = Mock(page_count=1)
                document.load_page.side_effect = failure
                with patch('app.services.pdf_to_pdf.open_pdf_document', return_value=document):
                    with self.assertRaises(type(failure)) as raised:
                        pdf_page_count(b'synthetic')
                self.assertIs(raised.exception, failure)
                document.close.assert_called_once_with()

    def test_unsupported_native_clip_uses_source_pages_only_when_request_can_show_them(self):
        with fitz.open() as original:
            for index in range(9):
                add_body_page(original, index).insert_text((70, 70), f'VECTOR {index + 1}')
            data = original.tobytes()
        with patch('app.services.pdf_to_pdf.convert_pdf_to_plt', side_effect=PdfNativeClipError()) as to_plt:
            with self.assertRaises(PdfNativeClipError):
                convert_pdf_to_pdf(data, {'paper_size': 'SINGLE'})
            pdf, layout = convert_pdf_to_pdf(data, {'paper_size': 'SINGLE', 'allow_pagewise_fallback': True})
        self.assertTrue(to_plt.call_args.kwargs['respect_pdf_clips'])
        self.assertEqual(layout['layout_fallback'], 'pagewise')
        with fitz.open('pdf', pdf) as output:
            self.assertEqual([page.get_text().strip() for page in output], [f'VECTOR {i + 1}' for i in range(9)])

    def test_single_page_limit_includes_margins(self):
        with fitz.open() as original:
            add_scan(original.new_page(width=5060.05 * PT, height=500))
            with self.assertRaisesRegex(ValueError, '5080mm'):
                convert_pdf_to_pdf(
                    original.tobytes(), {'paper_size': 'SINGLE', 'allow_pagewise_fallback': True},
                )


if __name__ == '__main__':
    unittest.main()

import tempfile
import unittest

import pymupdf as fitz

from app.services.pdf_cover_filter import detect_leading_cover_pages
from app.services.pdf_metadata import encode_pdf_layout_metadata
from app.services.pdf_to_pdf import convert_pdf_to_pdf
from app.services.pdf_to_plt import inspect_pdf
from test_pdf_cover_filter import (
    BODY_HEIGHT,
    BODY_WIDTH,
    add_body_page,
    build_numbered_document,
    outline_pixmap,
)


def picture():
    samples = bytes(channel for y in range(96) for x in range(96)
                    for channel in (40 + 2 * x, 40 + 2 * y, 160 + y))
    return fitz.Pixmap(fitz.csRGB, 96, 96, samples, False)


def assembly_grid():
    samples = bytes(0 if x % 30 < 2 or y % 30 < 2 else 255
                    for y in range(121) for x in range(91))
    return fitz.Pixmap(fitz.csGRAY, 91, 121, samples, False)


def add_plot_series(document, *, wrong_number=False):
    for index in range(6):
        page = add_body_page(document, index)
        page.draw_line((100, 250), (465, 375))
        number = index + 1 if not wrong_number or index != 4 else 2
        page.insert_text((270, 770), f'第{number}页，共6页', fontname='china-s')


def make_illustrated_cover(*, include_pattern=False, scan=False, wrong_number=False):
    document = fitz.open()
    page = document.new_page(width=BODY_WIDTH, height=BODY_HEIGHT)
    page.insert_text((180, 120), '效果图', fontname='china-s')
    page.insert_text((180, 145), '按原尺寸打印并拼接', fontname='china-s')
    page.insert_image((170, 170, 440, 545), pixmap=outline_pixmap(235, 3) if scan else picture())
    page.draw_line((180, 154), (440, 154), width=0.3)
    if include_pattern:
        page.draw_polyline([(90, 700), (100, 610), (180, 590), (410, 653), (430, 720)])
    add_plot_series(document, wrong_number=wrong_number)
    return document


class PdfVerifiedCoversTest(unittest.TestCase):
    def test_preview_suggests_illustrated_print_instructions_with_decorative_line(self):
        with make_illustrated_cover() as document:
            self.assertEqual(detect_leading_cover_pages(document, fitz), [0])
            source = document.tobytes()

        with tempfile.TemporaryDirectory() as directory:
            pages = inspect_pdf(source, directory, 'verified-cover', independent_tool=True)

        self.assertEqual([p['index'] for p in pages], list(range(7)))
        self.assertEqual([p['index'] for p in pages if p.get('suggested_exclusion') == 'cover'], [0])
        self.assertEqual([p['index'] for p in pages if 'editor_preview_name' in p], [0, 1])

    def test_possible_cutting_ink_scan_or_incomplete_numbering_keeps_page(self):
        for options in ({'include_pattern': True}, {'scan': True}, {'wrong_number': True}):
            with self.subTest(options=options), make_illustrated_cover(**options) as document:
                self.assertEqual(detect_leading_cover_pages(document, fitz), [])

    def test_preview_retains_unexplained_cutting_outline_in_separate_strokes_or_dark_fill(self):
        corners = [(30, 620), (490, 620), (490, 725), (30, 725), (30, 620)]
        for variant in ('rectangle', 'separate_strokes', 'filled_sides', 'separate_curves', 'white_stroke_dark_fill'):
            with self.subTest(variant=variant), make_illustrated_cover() as document:
                page = document[0]
                if variant == 'rectangle':
                    page.draw_rect(fitz.Rect(corners[0], corners[2]))
                elif variant == 'filled_sides':
                    for a,b in zip(corners, corners[1:]):
                        page.draw_rect((min(a[0], b[0]), min(a[1], b[1]),
                                        max(a[0], b[0]) + .8, max(a[1], b[1]) + .8),
                                       color=None, fill=(0, 0, 0))
                elif variant == 'separate_curves':
                    for a, b in zip(corners, corners[1:]):
                        page.draw_bezier((a[0]+.45, a[1]), (a[0], a[1]+.3), (b[0]+.3, b[1]), b)
                elif variant == 'separate_strokes':
                    for first, second in zip(corners, corners[1:]):
                        page.draw_line(first, second)
                else:
                    page.draw_polyline(
                        [(30, 620), (490, 620), (480, 690), (325, 713), (40, 725), (30, 620)],
                        color=(1, 1, 1), fill=(0, 0, 0),
                    )
                source = document.tobytes()
                with tempfile.TemporaryDirectory() as directory:
                    pages = inspect_pdf(source, directory, 'verified-cover', independent_tool=True)

                self.assertEqual([p['index'] for p in pages], list(range(7)))
                self.assertFalse(any(p.get('suggested_exclusion') for p in pages))

    def test_photo_and_heavy_scan_on_same_first_page(self):
        with make_illustrated_cover() as document:
            document[0].insert_image((40, 555, 290, 805), pixmap=outline_pixmap(235, 5))
            self.assertEqual(detect_leading_cover_pages(document, fitz), [])

    def test_photo_and_scan_on_same_first_page_keep_the_scanned_pattern(self):
        with make_illustrated_cover() as document:
            document[0].insert_image((40, 555, 290, 805), pixmap=outline_pixmap(235, 2))
            source = document.tobytes()
            self.assertEqual(detect_leading_cover_pages(document, fitz), [])

        _, result = convert_pdf_to_pdf(source, {'paper_size': 'SINGLE', 'allow_pagewise_fallback': True})
        self.assertEqual(result['skipped_page_indexes'], [])
        self.assertEqual(result['source_page_count'], 7)

    def test_assembly_thumbnail_does_not_skip_past_an_ambiguous_first_page(self):
        with fitz.open() as document:
            first = document.new_page(width=BODY_WIDTH, height=BODY_HEIGHT)
            first.insert_image(first.rect, pixmap=outline_pixmap(245, 2))
            second = document.new_page(width=BODY_WIDTH, height=BODY_HEIGHT)
            second.insert_text((90, 110), '拼接示意图', fontname='china-s')
            second.insert_image((90, 135, 420, 686), pixmap=assembly_grid())
            add_plot_series(document)

            self.assertEqual(detect_leading_cover_pages(document, fitz), [])

    def test_verified_cover_and_assembly_thumbnail_are_both_suggested(self):
        with fitz.open() as document:
            cover = document.new_page(width=BODY_WIDTH, height=BODY_HEIGHT)
            cover.insert_text((180, 120), '效果图', fontname='china-s')
            cover.insert_text((180, 145), '按原尺寸打印并拼接', fontname='china-s')
            cover.insert_image((170, 170, 440, 545), pixmap=picture())
            overview = document.new_page(width=BODY_WIDTH, height=BODY_HEIGHT)
            overview.insert_text((90, 110), '拼接示意图', fontname='china-s')
            overview.insert_image((90, 135, 420, 686), pixmap=assembly_grid())
            add_plot_series(document)

            self.assertEqual(detect_leading_cover_pages(document, fitz), [0, 1])

    def test_assembly_thumbnail_with_printed_ink_annotation_is_retained(self):
        with make_illustrated_cover() as document:
            assembly = document.new_page(width=BODY_WIDTH, height=BODY_HEIGHT, pno=1)
            assembly.insert_text((90, 110), '拼接示意图', fontname='china-s')
            assembly.insert_image((90, 135, 420, 686), pixmap=assembly_grid())
            ink = assembly.add_ink_annot([[(30, 720), (50, 666), (360, 706), (548, 695)]])
            ink.set_flags(fitz.PDF_ANNOT_IS_PRINT)
            ink.update()

            self.assertEqual(detect_leading_cover_pages(document, fitz), [])

    def test_complete_embedded_layout_protects_all_pages(self):
        with build_numbered_document('封面') as document:
            document.set_metadata({'subject': encode_pdf_layout_metadata({
                'version': 1,
                'rows': 2,
                'columns': 5,
                'order': 'row',
                'page_slots': list(range(len(document))),
                'crop_margins_mm': dict.fromkeys(('left', 'right', 'top', 'bottom'), 0),
                'drawing_width_mm': 1050,
                'drawing_height_mm': 594,
                'complete_layout': True,
            })})
            self.assertEqual(detect_leading_cover_pages(document, fitz), [])


if __name__ == '__main__':
    unittest.main()

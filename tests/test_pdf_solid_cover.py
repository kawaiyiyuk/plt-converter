"""只提示人工复核有正文佐证的前置说明页，保持默认参与页。"""

import unittest

import pymupdf as fitz

from app.services.pdf_cover_filter import detect_cover_review_pages, detect_leading_cover_pages
from test_pdf_cover_filter import BODY_HEIGHT, BODY_WIDTH, outline_pixmap
from test_pdf_verified_covers import add_plot_series, picture


def add_tile(page, label):
    page.insert_text((270, 60), label)
    page.draw_polyline([(80, 140), (165, 111), (245, 130), (260, 250), (100, 245), (80, 140)])


def make_booklet():
    document = fitz.open()
    cover = document.new_page(width=BODY_HEIGHT, height=BODY_WIDTH)
    cover.insert_text((370, 150), 'Summer Jacket')
    cover.insert_image((100, 130, 320, 390), pixmap=picture())
    for heading in ('Printing Instructions', 'Assemble your pattern', 'Finishing the edges'):
        page = document.new_page(width=BODY_HEIGHT, height=BODY_WIDTH)
        page.insert_text((45, 75), heading)
        page.insert_text((45, 105), 'Keep the instructions and use the separate pattern pieces.')
        page.insert_text((45, 125), 'Checking full size before starting the next step.')
        page.insert_text((45, 165), 'Check the diagrams before sewing the pieces together.')
        if heading == 'Printing Instructions':
            page.insert_text((45, 145), 'Avoid printing the instructions pages. Actual size: 100%.')
    for index, marks in enumerate(('1A 2A', '1A 2B', '2A 3A', '2B 3A'), start=5):
        page = document.new_page(width=BODY_WIDTH, height=BODY_HEIGHT)
        add_tile(page, 'Cut 1 on fold')
        page.insert_text((70, 65), marks)
        page.insert_text((70, 770), f'Page {index}')
    return document


def make_numbered_body_overview(*, wrong_number=False, title='拼接示意图'):
    document = fitz.open()
    first = document.new_page(width=BODY_HEIGHT, height=BODY_WIDTH)
    first.insert_image(first.rect, pixmap=picture())
    overview = document.new_page(width=BODY_HEIGHT, height=BODY_WIDTH)
    overview.insert_text((80, 70), title, fontname='china-s')
    overview.insert_image((150, 125, 590, 460), pixmap=outline_pixmap(245, 2))
    add_plot_series(document, wrong_number=wrong_number)
    return document


def make_grid_with_image_front(*, wrong_number=False, changed_badge=False):
    document = fitz.open()
    badge = (BODY_WIDTH - 103, BODY_HEIGHT - 54, BODY_WIDTH - 15, BODY_HEIGHT - 20)
    first = document.new_page(width=BODY_WIDTH, height=BODY_HEIGHT)
    first.insert_image(first.rect, pixmap=picture())
    footer = first.insert_image(badge, pixmap=outline_pixmap(200, 1))
    for index in range(6):
        page = document.new_page(width=BODY_WIDTH, height=BODY_HEIGHT)
        add_tile(page, f'{index // 3 + 1}-{index % 3 + 1}' if not wrong_number or index != 5 else '2-2')
        if changed_badge and index == 4:
            page.insert_image(badge, pixmap=outline_pixmap(240, 1))
        else:
            page.insert_image(badge, xref=footer)
    return document


class SolidPageCoverTest(unittest.TestCase):
    def test_booklet_with_separate_printable_series_can_be_reviewed(self):
        with make_booklet() as document:
            self.assertEqual(detect_cover_review_pages(document, fitz), [0, 1, 2, 3])
            self.assertEqual(detect_leading_cover_pages(document, fitz), [])

    def test_booklet_with_cutting_vector_in_instructions_is_kept(self):
        with make_booklet() as document:
            add_tile(document[2], '5/6')
            self.assertEqual(detect_cover_review_pages(document, fitz), [])

    def test_booklet_with_independent_scan_in_front_is_kept(self):
        with make_booklet() as document:
            document[1].insert_image(document[1].rect, pixmap=outline_pixmap(240, 2))
            self.assertEqual(detect_cover_review_pages(document, fitz), [])

    def test_titled_overview_and_complete_numbered_body_can_be_reviewed(self):
        with make_numbered_body_overview() as document:
            self.assertEqual(detect_cover_review_pages(document, fitz), [0, 1])
            self.assertEqual(detect_leading_cover_pages(document, fitz), [])

    def test_full_sheet_first_image_is_never_default_excluded(self):
        with make_numbered_body_overview() as document:
            document[0].insert_image(document[0].rect, pixmap=outline_pixmap(245, 2))
            self.assertEqual(detect_cover_review_pages(document, fitz), [])
            self.assertEqual(detect_leading_cover_pages(document, fitz), [])

    def test_unverified_overview_or_incomplete_numbered_series_produces_no_hint(self):
        for options in ({'wrong_number': True}, {'title': '纸样'}):
            with self.subTest(options=options), make_numbered_body_overview(**options) as document:
                self.assertEqual(detect_cover_review_pages(document, fitz), [])

    def test_full_image_before_numbered_tiles_with_repeated_corner_badge_can_be_reviewed(self):
        with make_grid_with_image_front() as document:
            self.assertEqual(detect_cover_review_pages(document, fitz), [0])
            self.assertEqual(detect_leading_cover_pages(document, fitz), [])

    def test_grid_review_requires_complete_labels_and_same_corner_badge(self):
        for options in ({'wrong_number': True}, {'changed_badge': True}):
            with self.subTest(options=options), make_grid_with_image_front(**options) as document:
                self.assertEqual(detect_cover_review_pages(document, fitz), [])


if __name__ == '__main__':
    unittest.main()

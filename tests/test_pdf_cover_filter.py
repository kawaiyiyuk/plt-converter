import tempfile
import unittest

import pymupdf as fitz

from app.services.pdf_cover_filter import detect_leading_cover_pages
from app.services.pdf_layout_optimizer import optimize_pdf_layout
from app.services.pdf_to_pdf import automatic_layout_suggestion, convert_pdf_to_pdf
from app.services.pdf_to_plt import inspect_pdf


BODY_WIDTH = 595.28
BODY_HEIGHT = 841.89
BODY_RECT = fitz.Rect(56.69, 32.12, 538.58, 778.58)


def raster_pixmap():
    pixmap = fitz.Pixmap(fitz.csGRAY, fitz.IRect(0, 0, 120, 160), False)
    for y in range(160):
        for x in range(120):
            pixmap.set_pixel(x, y, ((x + y) * 255 // 278,))
    return pixmap


def add_cover_page(document, width=BODY_WIDTH, height=BODY_HEIGHT, lines=0):
    page = document.new_page(width=width, height=height)
    page.insert_image(page.rect, pixmap=raster_pixmap())
    for index in range(lines):
        page.draw_line((20, 20 + index * 30), (width - 20, 30 + index * 30))
    return page


def add_body_page(document, index, *, frame=BODY_RECT):
    """Same seam fixture as the optimizer tests, so a 3x3 grid is detected."""
    page = document.new_page(width=BODY_WIDTH, height=BODY_HEIGHT)
    page.draw_rect(frame)
    row, column = divmod(index, 3)
    if column:
        y = frame.y0 + 70 + (row * 2 + column - 1) * 50
        page.draw_line((frame.x0, y), (frame.x0 + 20, y + 7))
    if column < 2:
        y = frame.y0 + 70 + (row * 2 + column) * 50
        page.draw_line((frame.x1 - 20, y - 7), (frame.x1, y))
    if row:
        x = frame.x0 + 60 + ((row - 1) * 3 + column) * 45
        page.draw_line((x, frame.y0), (x + 7, frame.y0 + 20))
    if row < 2:
        x = frame.x0 + 60 + (row * 3 + column) * 45
        page.draw_line((x - 7, frame.y1 - 20), (x, frame.y1))
    return page


def build_document(cover_count=0, body_count=9, cover_width=BODY_WIDTH,
                   cover_height=BODY_HEIGHT):
    document = fitz.open()
    for _ in range(cover_count):
        add_cover_page(document, cover_width, cover_height)
    for index in range(body_count):
        add_body_page(document, index)
    return document


def build_numbered_document(title):
    document = fitz.open()
    cover = add_cover_page(document)
    cover.insert_text((30, 70), title, fontname='china-s' if not title.isascii() else 'helv')
    frame = fitz.Rect(30, 30, BODY_WIDTH - 30, BODY_HEIGHT - 30)
    for index in range(9):
        body = add_body_page(document, index, frame=frame)
        body.insert_text((20, 22), f'{index+1}/9')
    return document


def outline_pixmap(paper, thickness=1):
    data = bytes(
        0 if 0 <= min(x - 5, y - 5, 95 - x, 95 - y) < thickness else paper
        for y in range(100) for x in range(100)
    )
    return fitz.Pixmap(fitz.csGRAY, 100, 100, data, False)


def illustrated_document(title, subtitle, pictures):
    document = build_numbered_document(title)
    page = document[0]
    page.set_contents(page.get_contents()[-1])  # Only keep the title.
    page.insert_text((30, 90), subtitle, fontname='china-s')
    for index, picture in enumerate(pictures):
        y = 100 + index * 190
        page.insert_image((40, y, 210, y + 170), pixmap=picture)
    page.insert_text((30, 730), '本纸样仅限个人使用，禁止商用或传播', fontname='china-s')
    return document


class PdfCoverFilterTest(unittest.TestCase):
    def detect(self, source):
        with fitz.open(stream=source, filetype='pdf') as document:
            return detect_leading_cover_pages(document, fitz)

    def document_bytes(self, document):
        source = document.tobytes()
        document.close()
        return source

    def test_numbered_pages_with_image_only_leading_page_do_not_prove_a_cover(self):
        document = build_numbered_document(title='SLEEVE XL')
        source = self.document_bytes(document)

        self.assertEqual(self.detect(source), [])
        suggestion = automatic_layout_suggestion(source, allow_pagewise_fallback=True)
        self.assertEqual(suggestion['source'], 'pagewise')
        self.assertEqual(suggestion['skipped_page_indexes'], [])

    def test_reference_to_cover_is_not_a_cover_title(self):
        document = build_numbered_document(title='袖片印刷说明：请参见封面')
        source = self.document_bytes(document)

        self.assertEqual(self.detect(source), [])
        suggestion = automatic_layout_suggestion(source, allow_pagewise_fallback=True)
        self.assertEqual(suggestion['source'], 'pagewise')
        self.assertEqual(suggestion['skipped_page_indexes'], [])

    def test_possible_pattern_pages_keep_scans_at_original_positions(self):
        for title, subtitle, paper, count in (
            ('SLEEVE XL', '尺码表', 255, 1),
            ('JACKET', '效果图', 235, 1),
            ('SLEEVE XL', '袖片（90cm-120cm）', 235, 3),
            ('儿童外套', '（90cm-120cm）', 235, 3),
            ('封面', '尺码表', 235, 1),
            ('Cover', '（90cm-120cm）', 255, 1),
        ):
            with self.subTest(title=title, subtitle=subtitle):
                pictures = [outline_pixmap(paper)] * count
                source = self.document_bytes(illustrated_document(title, subtitle, pictures))
                self.assertEqual(self.detect(source), [])
                pdf, result = convert_pdf_to_pdf(
                    source, {'paper_size': 'SINGLE', 'allow_pagewise_fallback': True}
                )
                self.assertEqual(result['layout_source'], 'pagewise')
                self.assertEqual(result['skipped_page_indexes'], [])
                with fitz.open('pdf', pdf) as out:
                    self.assertEqual(len(out), 10)
                    self.assertEqual(len(out[0].get_image_info()), count)
                    self.assertEqual([p.get_text().strip() for p in out[1:]],
                                     [f'{n}/9' for n in range(1, 10)])

    def test_cover_heading_does_not_discard_dark_thick_outlines(self):
        for width in (2, 3, 5):
            with self.subTest(width=width):
                doc = illustrated_document('封面', '尺码表', [outline_pixmap(235, width)])
                self.assertEqual(self.detect(self.document_bytes(doc)), [])

    def test_first_title_and_piece_labels_override_otherwise_plausible_illustrations(self):
        gradient = raster_pixmap()
        for first, second in (
            ('JACKET', '尺码表'), ('JACKET', 'Cover Page'),
            ('封面', 'SLEEVE XL'), ('封面', '后片'), ('效果图', '袖片'),
        ):
            with self.subTest(first=first, second=second):
                doc = illustrated_document(first, second, [gradient])
                self.assertEqual(self.detect(self.document_bytes(doc)), [])

    def test_catalogue_requires_illustrations_independent_of_size_and_rights_text(self):
        colour = bytes(c for y in range(100) for x in range(100) for c in (2 * x, 2 * y, 200))
        photo = fitz.Pixmap(fitz.csRGB, 100, 100, colour, False)
        gradient = raster_pixmap()
        pictures = [photo, gradient, gradient]
        for first, second, images, expected in (
            ('儿童外套', '（90cm-120cm）', pictures, [0]),
            ('SLEEVE XL', '（90cm-120cm）', pictures, []),
            ('袖片', '（90cm-120cm）', pictures, []),
            ('儿童外套', '袖片（90cm-120cm）', pictures, []),
            ('儿童外套', '（90cm-120cm）', [gradient] * 3, []),
            ('儿童外套', '（90cm-120cm）', [photo, gradient, outline_pixmap(235)], []),
        ):
            with self.subTest(first=first, second=second, expected=expected):
                doc = illustrated_document(first, second, images)
                self.assertEqual(self.detect(self.document_bytes(doc)), expected)

    def test_same_size_image_page_without_cover_evidence_is_kept(self):
        source = self.document_bytes(build_document(cover_count=1))

        self.assertEqual(self.detect(source), [])

    def test_two_leading_image_pages_without_cover_evidence_are_kept(self):
        source = self.document_bytes(build_document(cover_count=2))

        self.assertEqual(self.detect(source), [])

    def test_image_page_with_three_vector_lines_is_not_a_cover(self):
        document = fitz.open()
        add_cover_page(document, lines=3)
        for index in range(9):
            add_body_page(document, index)
        source = self.document_bytes(document)

        self.assertEqual(self.detect(source), [])

    def test_image_page_with_one_compound_vector_path_is_not_a_cover(self):
        document = fitz.open()
        page = add_cover_page(document)
        shape = page.new_shape()
        for index in range(12):
            shape.draw_line((20, 20 + index * 30), (BODY_WIDTH - 20, 30 + index * 30))
        shape.finish(color=(0, 0, 0))
        shape.commit()
        self.assertEqual(len(page.get_drawings()), 1)
        for index in range(9):
            add_body_page(document, index)
        source = self.document_bytes(document)

        self.assertEqual(self.detect(source), [])

    def test_cover_title_alone_does_not_verify_following_pages(self):
        document = build_document(cover_count=1)
        document[0].insert_text((30, 70), '封面', fontname='china-s')
        self.assertEqual(self.detect(self.document_bytes(document)), [])

    def test_all_image_document_is_not_filtered(self):
        document = fitz.open()
        for _ in range(6):
            add_cover_page(document)
        source = self.document_bytes(document)

        self.assertEqual(self.detect(source), [])

    def test_document_below_four_pages_is_not_filtered(self):
        document = fitz.open()
        for _ in range(3):
            add_cover_page(document)
        source = self.document_bytes(document)

        self.assertEqual(self.detect(source), [])

    def test_non_leading_image_page_is_not_filtered(self):
        document = fitz.open()
        add_body_page(document, 0)
        add_cover_page(document)
        for index in range(1, 9):
            add_body_page(document, index)
        source = self.document_bytes(document)

        self.assertEqual(self.detect(source), [])

    def test_inspect_pdf_marks_verified_cover_and_keeps_first_body_preview(self):
        source = self.document_bytes(build_numbered_document(title='封面'))
        with tempfile.TemporaryDirectory() as folder:
            pages = inspect_pdf(source, folder, 'cover-preview')

        self.assertEqual(pages[0]['suggested_exclusion'], 'cover')
        self.assertNotIn('suggested_exclusion', pages[1])
        editor_indexes = [page['index'] for page in pages if page.get('editor_preview_name')]
        self.assertEqual(editor_indexes, [0, 1])

    def test_inspect_pdf_does_not_mark_scan_with_sleeve_label_as_cover(self):
        source = self.document_bytes(build_numbered_document(title='SLEEVE XL'))
        with tempfile.TemporaryDirectory() as folder:
            pages = inspect_pdf(source, folder, 'sleeve-preview', shared_layout=True)

        self.assertFalse(any('suggested_exclusion' in page for page in pages))
        self.assertEqual([page['index'] for page in pages if page.get('editor_preview_name')], [0])

    def test_inspect_pdf_without_cover_keeps_single_editor_preview(self):
        source = self.document_bytes(build_document())
        with tempfile.TemporaryDirectory() as folder:
            pages = inspect_pdf(source, folder, 'plain-preview')

        self.assertFalse(any('suggested_exclusion' in page for page in pages))
        editor_indexes = [page['index'] for page in pages if page.get('editor_preview_name')]
        self.assertEqual(editor_indexes, [0])

    def test_convert_pdf_to_pdf_skips_verified_cover(self):
        source = self.document_bytes(build_numbered_document(title='封面'))

        _pdf, result = convert_pdf_to_pdf(source, {'paper_size': 'A4', 'allow_pagewise_fallback': True})

        self.assertEqual(result['skipped_page_indexes'], [0])
        self.assertEqual(result['source_page_count'], 10)
        self.assertEqual(result['source_layout']['selected_count'], 9)

    def test_size_mismatch_reason_names_the_different_page(self):
        document = fitz.open()
        page = document.new_page(width=300, height=300)
        for index in range(3):
            page.draw_line((20, 20 + index * 30), (280, 30 + index * 30))
        for index in range(6):
            add_body_page(document, index)
        source = self.document_bytes(document)

        result = optimize_pdf_layout(source)

        self.assertEqual(result['confidence'], 'low')
        self.assertIn('第 1 页尺寸与其他页不同', result['reason'])


if __name__ == '__main__':
    unittest.main()

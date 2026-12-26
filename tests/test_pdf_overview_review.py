import tempfile
import unittest

import pymupdf as fitz

from app.services.pdf_to_plt import inspect_pdf
from test_pdf_solid_cover import add_tile, outline_pixmap, picture


class TiledOverviewReviewTest(unittest.TestCase):
    def test_mixed_paper_size_numbered_overview_is_reviewed_without_auto_exclusion(self):
        for wrong_number, different_badge in ((False, False), (True, False), (False, True)):
            with self.subTest(wrong_number=wrong_number, different_badge=different_badge), \
                    fitz.open() as doc, tempfile.TemporaryDirectory() as out:
                cover = doc.new_page(width=660, height=660)
                cover.insert_image(cover.rect, pixmap=picture())
                badge = cover.insert_image((554, 609, 640, 640), pixmap=outline_pixmap(200, 1))
                # A4 body sheets in a complete 1/6 ... 6/6 series.
                for number in range(1, 7):
                    page = doc.new_page(width=595, height=842)
                    add_tile(page, f'{5 if wrong_number and number == 6 else number}/6')
                    bbox = (489, 791, 575, 822)
                    if different_badge and number == 6:
                        page.insert_image(bbox, pixmap=outline_pixmap(240, 1))
                    else:
                        page.insert_image(bbox, xref=badge)
                pages = inspect_pdf(doc.tobytes(), out, 'review', independent_tool=True)
            self.assertEqual([p['index'] for p in pages if p.get('review_exclusion')=='instructions'],
                             [] if wrong_number or different_badge else [0])
            self.assertFalse(any('suggested_exclusion' in page for page in pages))

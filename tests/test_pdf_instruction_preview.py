import tempfile
import unittest
from unittest.mock import patch

from app.services.pdf_to_plt import inspect_pdf
from test_pdf_solid_cover import make_booklet, make_numbered_body_overview, make_grid_with_image_front


class InstructionPreviewTest(unittest.TestCase):
    def test_review_keeps_pages_and_only_labels_instructions(self):
        for maker, expected in [(make_booklet, [0,1,2,3]), (make_numbered_body_overview, [0,1]),
                                (make_grid_with_image_front, [0])]:
            with self.subTest(maker=maker),maker() as doc,tempfile.TemporaryDirectory() as out:
                pages=inspect_pdf(doc.tobytes(),out,'preview',independent_tool=True)
                self.assertEqual([p['index'] for p in pages if p.get('review_exclusion')=='instructions'],expected)
                self.assertEqual([p['index'] for p in pages],list(range(len(doc))))
                self.assertFalse(any('suggested_exclusion' in page for page in pages))

    def test_detection_failure_is_advisory(self):
        with make_booklet() as doc, tempfile.TemporaryDirectory() as out, \
                patch('app.services.pdf_cover_filter.detect_cover_review_pages', side_effect=ValueError):
            pages=inspect_pdf(doc.tobytes(),out,'preview',independent_tool=True)
            self.assertEqual(len(pages),len(doc))
            self.assertFalse(any('review_exclusion' in page for page in pages))

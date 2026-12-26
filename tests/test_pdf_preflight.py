import os
import tempfile
import unittest
from unittest.mock import patch

import pymupdf as fitz

from app import create_app
from app.services.pdf_layout_optimizer import _extract_vector_segments, optimize_pdf_layout
from app.services.pdf_preflight import common_frame_margins
from app.services.pdf_to_plt import inspect_pdf


class PdfPreflightTest(unittest.TestCase):
    def test_preview_reports_per_page_budget_evidence_and_rotated_frame(self):
        with fitz.open() as doc:
            page = doc.new_page(width=160, height=200)
            for start, end in [((10, 20), (130, 20)), ((130, 20), (130, 160)),
                               ((130, 160), (10, 160)), ((10, 160), (10, 20))]:
                page.draw_line(start, end)
            page.draw_bezier((40, 50), (50, 55), (60, 65), (65, 70))
            page.draw_bezier((40, 50), (50, 55), (60, 65), (65, 70))
            page.set_rotation(90)
            doc.new_page(width=160, height=200)
            source = doc.tobytes()
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {'PDF_MAX_OUTPUT_SEGMENTS':'2400'}):
            pages = inspect_pdf(source, folder, 'sample')
        first = pages[0]['preflight']
        self.assertEqual(first['output_segment_limit'], 2400)
        self.assertEqual(first['vector_segment_upper_bound'], 28)
        self.assertIs(first['has_repeated_geometry'], True)
        for side, points in dict(left=40, right=20, top=10, bottom=30).items():
            self.assertAlmostEqual(first['frame_margins_mm'][side], points * 25.4/72, places=3)
        self.assertIsNone(pages[1]['preflight']['vector_segment_upper_bound'])
        self.assertNotIn('frame_margins_mm', pages[1]['preflight'])

    def test_unclosed_or_ambiguous_border_is_not_reported(self):
        with fitz.open() as doc:
            p = doc.new_page(width=140,height=160)
            p.draw_line((10,10),(130,10))
            p.draw_line((10,10),(10,150))
            p = doc.new_page(width=140,height=160)
            p.draw_rect(fitz.Rect(8,8,132,152))
            p.draw_rect(fitz.Rect(10,10,130,150))
            source=doc.tobytes()
        with tempfile.TemporaryDirectory() as folder:
            pages = inspect_pdf(source,folder,'sample')
        for p in pages:
            self.assertNotIn('frame_margins_mm',p['preflight'])

    def test_repeated_intersections_are_only_counted_once_after_clipping(self):
        with fitz.open() as doc:
            page = doc.new_page(width=100,height=100)
            for _ in range(50):
                page.draw_line((10,10),(90,90))
            _, pages = _extract_vector_segments(doc,fitz)
        self.assertEqual(pages, [[((10.,10.),(90.,90.))]])


    def test_active_file_size_limit_uses_server_config_without_upload_or_account(self):
        with patch.dict(os.environ, {'PLT_MAX_UPLOAD_MB': '20', 'PDF_TO_PLT_MAX_UPLOAD_MB': '7'}):
            client = create_app().test_client()
            response = client.get('/api/v1/pdf/preview/limits')
            self.assertEqual(response.get_json(), {'max_upload_bytes': 7 * 1024**2})
            self.assertTrue(response.cache_control.no_store)

    def test_common_frame_needs_evidence_from_every_participating_page(self):
        frame = dict.fromkeys(('left','right','top','bottom'), 10)
        pages = [{'index': 0}, {'index': 1, 'preflight': {'frame_margins_mm': frame}},
                 {'index': 2, 'preflight': {'frame_margins_mm': frame}}]
        self.assertEqual(common_frame_margins(pages,[2,1]),frame)
        self.assertIsNone(common_frame_margins(pages,[1]))
        self.assertIsNone(common_frame_margins(pages,[0,1,2]))
        self.assertIsNone(common_frame_margins(pages,[1,2,3]))

    def test_identical_empty_rectangles_never_confirm_pattern_seams(self):
        with fitz.open() as doc:
            for _ in range(6):
                page=doc.new_page(width=90,height=120)
                page.draw_rect(fitz.Rect(10,10,80,110))
            source=doc.tobytes()
        result=optimize_pdf_layout(source, common_frame=dict.fromkeys(
            ('left','right','top','bottom'), 10 * 25.4/72))
        self.assertEqual(result['confidence'], 'low')
        self.assertEqual(result['matched_seams'], 0)

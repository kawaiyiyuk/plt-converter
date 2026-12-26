import unittest
from unittest.mock import patch
import pymupdf as fitz
from app.projection_page_filter import detect_page_filter
from app.projection_pdf_runtime import shared_layout


def numbered_fixture():
    doc=fitz.open()
    cover=doc.new_page(width=200,height=300)
    # Stub explicit first-page evidence, while exercising actual page labels.
    for n in range(1,7):
        page=doc.new_page(width=200,height=300)
        page.insert_text((100,260),f'{n} / 6')
    return doc


class LargeNumberedProjectionTest(unittest.TestCase):
    def test_consecutive_requires_one_unambiguous_label_per_page(self):
        with numbered_fixture() as doc:
            self.assertTrue(shared_layout._consecutive_pages(doc,list(range(1,7))))
            self.assertFalse(shared_layout._consecutive_pages(doc,[1,2,4,5,6]))
            doc[3].insert_text((70,245),'99 / 6')
            self.assertFalse(shared_layout._consecutive_pages(doc,list(range(1,7))))

    def test_cover_needs_unambiguous_nonpattern_evidence_and_full_numbered_body(self):
        with numbered_fixture() as doc:
            with patch('app._projection_pdf.pdf_shared_layout._looks_like_numbered_cover',return_value=True):
                pages=detect_page_filter(doc)
            self.assertEqual(pages['included_page_indexes'],[1,2,3,4,5,6])
            self.assertEqual(pages['excluded_pages'][0]['reason'],'cover')
        with numbered_fixture() as doc:
            with patch('app._projection_pdf.pdf_shared_layout._looks_like_numbered_cover',return_value=False):
                self.assertIn(0,detect_page_filter(doc)['included_page_indexes'])

    def test_fast_frame_matches_full_engine_with_clipping_and_color(self):
        from app._projection_pdf.pdf_shared_layout import _frame_seam_segments
        from app.projection_pdf_runtime import engine
        from importlib import import_module
        page_frame_margins = import_module(engine.__package__ + '.pdf_preflight').page_frame_margins
        # Source includes nested clip, near-frame paths, a guide, and an unrelated
        # line. Compare the evidence that selects layouts, not implementation counts.
        with fitz.open() as doc:
            page=doc.new_page(width=200,height=240)
            page.draw_rect(fitz.Rect(20,20,180,220))
            page.draw_line((10,50),(40,60),color=(0,0,0))
            page.draw_bezier((150,100),(170,80),(190,110),(195,120),color=(0,0,0))
            page.draw_line((20,20),(180,20),color=(1,0,0))
            page.draw_line((70,70),(120,130),color=(0,0,0))
            page.wrap_contents()
            xref=page.get_contents()[0]
            orig=doc.xref_stream(xref)
            doc.update_stream(xref,b'q 0 0 180 240 re W n\n'+orig+b'\nQ')
            drawings=page.get_cdrawings(extended=True)
            margins=page_frame_margins(page,drawings,fitz)
            self.assertIsNotNone(margins)
            actual=_frame_seam_segments(page,drawings,margins,fitz)
            _, reference=engine._extract_vector_segments(doc,fitz)
            actual_signatures=engine.build_edge_signatures([actual],200,240,margins)
            expected_signatures=engine.build_edge_signatures(reference,200,240,margins)
            self.assertEqual(actual_signatures,expected_signatures)

    def test_numbered_seam_uses_original_page_indices(self):
        from app._projection_pdf.pdf_shared_layout import sequential_frame_suggestion
        from test_pdf_layout_asymmetric import tiled_pdf
        with fitz.open(stream=tiled_pdf(uniform=True),filetype='pdf') as doc:
            for i, page in enumerate(doc):
                page.insert_text((300,400),f'{i+1} / 9')
            result=sequential_frame_suggestion(doc.tobytes(),list(range(9)))
        self.assertEqual(result['confidence'],'high')
        self.assertEqual(result['page_slots'],list(range(9)))
        self.assertEqual((result['rows'],result['columns']),(3,3))
        self.assertEqual(result['perfect_seams'],12)

    def test_cover_requires_disclaimer_multiple_images_and_zero_vector(self):
        from app._projection_pdf.pdf_shared_layout import _looks_like_numbered_cover
        class Page:
            def __init__(self, text, drawings, images):
                self.text, self.drawings, self.images = text, drawings, images
            def get_text(self):
                return self.text
            def get_cdrawings(self):
                return self.drawings
            def get_image_info(self):
                return self.images
        class Document:
            def __init__(self, page):
                self.page = page
            def __len__(self):
                return 7
            def __getitem__(self, index):
                return self.page
        good=Page('本纸样限个人使用，禁止商用', [], [{}, {}])
        with patch('app._projection_pdf.pdf_shared_layout._sequential_frame_for_document',return_value={'confidence':'high'}):
            self.assertTrue(_looks_like_numbered_cover(Document(good),fitz))
            for page in (Page('', [], [{}, {}]),
                         Page(good.text, [{'items': []}], [{}, {}]),
                         Page(good.text, [], [{}])):
                self.assertFalse(_looks_like_numbered_cover(Document(page),fitz))
            for title in ('封面', '效果图', '尺码表', '款式图'):
                self.assertTrue(_looks_like_numbered_cover(Document(Page(title, [], [{}])),fitz))
                self.assertFalse(_looks_like_numbered_cover(Document(Page(title, [], [])),fitz))
        with patch('app._projection_pdf.pdf_shared_layout._sequential_frame_for_document',return_value=None):
            self.assertFalse(_looks_like_numbered_cover(Document(good),fitz))

    def test_conflicting_and_missing_numbered_pages_never_produce_fast_suggestion(self):
        from app._projection_pdf.pdf_shared_layout import sequential_frame_suggestion
        from test_pdf_layout_asymmetric import tiled_pdf
        with fitz.open(stream=tiled_pdf(uniform=True),filetype='pdf') as doc:
            for index,page in enumerate(doc):
                page.insert_text((300,400),f'{index+1} / 9')
            data=doc.tobytes()
        self.assertIsNone(sequential_frame_suggestion(data,[0,1,2,4,5,6,7,8]))

    def test_numbered_frame_rejects_different_page_sizes(self):
        from app._projection_pdf.pdf_shared_layout import sequential_frame_suggestion
        with fitz.open() as doc:
            for index in range(6):
                width=200 if index != 4 else 215
                page=doc.new_page(width=width,height=240)
                page.draw_rect(fitz.Rect(20,20,width-20,220))
                page.insert_text((50,100),f'{index+1} / 6')
            result=sequential_frame_suggestion(doc.tobytes(),list(range(6)))
        self.assertIsNone(result)

    def test_numbered_blank_frames_are_not_page_seam_evidence(self):
        from app._projection_pdf.pdf_shared_layout import sequential_frame_suggestion
        with fitz.open() as doc:
            for index in range(6):
                page=doc.new_page(width=200,height=240)
                page.draw_rect(fitz.Rect(20,20,180,220))
                page.insert_text((50,100),f'{index+1} / 6')
            result=sequential_frame_suggestion(doc.tobytes(),list(range(6)))
        self.assertIsNone(result)

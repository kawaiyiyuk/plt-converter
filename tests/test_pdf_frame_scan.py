import unittest
from unittest.mock import patch

import pymupdf as fitz

from app.services.pdf_preflight import page_frame_margins
from app.services.pdf_paint_visibility import _knockouts


class FrameScanTests(unittest.TestCase):
    def test_paints_before_first_possible_frame_do_not_mask_the_frame(self):
        with fitz.open() as doc:
            p = doc.new_page(width=300, height=420)
            p.draw_line((100, 200), (200, 200))
            for k in range(80):
                p.draw_rect((110, 130+k, 180, 131+k), color=None, fill=(.4, .4, .4))
            p.draw_rect((20, 20, 280, 400))
            with patch('app.services.pdf_paint_visibility._knockouts', wraps=_knockouts) as masks:
                result = page_frame_margins(p, p.get_cdrawings(extended=True), fitz, independent_tool=True)
                self.assertIsNotNone(result)
                masks.assert_not_called()
            # 后画的不透明遮挡仍能打断页框。
            p.draw_rect((18, 90, 22, 140), color=None, fill=(1, 1, 1))
            self.assertIsNone(page_frame_margins(p, p.get_cdrawings(extended=True), fitz, independent_tool=True))

    def test_earlier_clip_and_split_edges_survive_screen(self):
        for rotation in (0, 90, 180, 270):
            with self.subTest(rotation=rotation), fitz.open() as doc:
                p = doc.new_page(width=300, height=420)
                p.draw_line((100, 200), (200, 200))
                points = [(20, 30), (280, 30), (280, 390), (20, 390), (20, 30)]
                for a,b in zip(points,points[1:]):
                    p.draw_line(a,b)
                p.set_rotation(rotation)
                self.assertIsNotNone(page_frame_margins(p,p.get_cdrawings(extended=True),fitz,independent_tool=True))
                p.wrap_contents()
                p.clean_contents()
                ref=p.get_contents()[0]
                doc.update_stream(ref,b'q 50 50 200 300 re W n '+doc.xref_stream(ref)+b' Q')
                self.assertIsNone(page_frame_margins(p,p.get_cdrawings(extended=True),fitz,independent_tool=True))

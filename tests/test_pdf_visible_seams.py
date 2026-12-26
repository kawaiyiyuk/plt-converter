import os
import unittest
from unittest.mock import patch

import pymupdf as fitz

from app.services import pdf_layout_optimizer as opt
from app.services.pdf_to_pdf import convert_pdf_to_pdf
from test_pdf_layout_native_clips import stream_page


class VisibleSeamsTest(unittest.TestCase):
    def test_hidden_corners_do_not_establish_a_grid(self):
        with fitz.open() as doc:
            for i in range(7):
                stream_page(doc, b'q 0 50 m 50 0 l 100 50 l 50 100 l h W n '
                            b'0 10 m 100 10 l S 0 20 m 100 20 l S '
                            b'45 45 m 55 54 l S Q')
            data = doc.tobytes()
        for simple in (False, True):
            result = opt.optimize_conversion_layout(data, shared_layout=True, simple_mode=simple)
            self.assertEqual(result['confidence'], 'low')
        pdf, layout = convert_pdf_to_pdf(data, dict(paper_size='SINGLE', allow_pagewise_fallback=True))
        self.assertEqual(layout.get('layout_fallback'), 'pagewise')
        with fitz.open('pdf', pdf) as result:
            self.assertEqual(len(result), 7)

    def test_intermediate_plt_limit_preserves_original_paper(self):
        with fitz.open() as doc:
            page = doc.new_page(width=300, height=500)
            for i in range(120):
                page.draw_line((20, 10+i*3), (280, 10+i*3))
            data = doc.tobytes()
        with patch.dict(os.environ, {'PLT_MAX_PATHS':'100'}):
            pdf, layout = convert_pdf_to_pdf(data, dict(paper_size='SINGLE', allow_pagewise_fallback=True))
        self.assertEqual(layout['layout_source'], 'source_page')
        with fitz.open('pdf', pdf) as result:
            self.assertEqual(sum(abs(d['rect'].width-260) < .01 for d in result[0].get_drawings()),120)

    def test_disclaimer_and_two_images_are_not_a_cover(self):
        from test_pdf_cover_filter import build_numbered_document, raster_pixmap, detect_leading_cover_pages
        with build_numbered_document('SLEEVE XL') as doc:
            first = doc[0]
            first.insert_image((50, 420, 100, 470), pixmap=raster_pixmap())
            first.insert_text((10, 740), '本纸样仅限个人使用，禁止商用或传播', fontname='china-s')
            self.assertEqual(detect_leading_cover_pages(doc, fitz), [])

    def test_hidden_frames_never_remove_visible_edge_marks(self):
        from test_pdf_layout_asymmetric import tiled_pdf
        for hidden in ('hole', 'white', 'transparent'):
            with self.subTest(hidden=hidden), fitz.open('pdf', tiled_pdf()) as doc:
                for page in doc:
                    body = page.read_contents()
                    if hidden == 'hole':
                        body = b'q 0 0 595.28 841.89 re 10 10 575 821 re W* n\n' + body + b'\nQ'
                    elif hidden == 'white':
                        body = body.replace(b'0 G S', b'1 G S')
                    else:
                        page.draw_line((0,0),(1,1),stroke_opacity=0)
                        name = page.read_contents().split(b'/')[-1].split(b' gs')[0]
                        body = b'q /' + name + b' gs\n' + body + b'\nQ'
                    ref = doc.get_new_xref()
                    doc.update_object(ref, '<<>>')
                    doc.update_stream(ref, body + b'\n100 500 m 200 500 l S\n15 400 m 35 400 l S\n')
                    page.set_contents(ref)
                pdf, layout = convert_pdf_to_pdf(doc.tobytes(), dict(paper_size='SINGLE', allow_pagewise_fallback=True))
                self.assertEqual(layout.get('layout_fallback'), 'pagewise')
                with fitz.open('pdf', pdf) as result:
                    self.assertEqual(len(result), 9)
                    for page in result:
                        sizes = [round(abs(item[2] - item[1])) for path in page.get_drawings()
                                 for item in path['items'] if item[0] == 'l' and path.get('color') == (0, 0, 0)]
                        self.assertEqual(sizes[-2:], [100, 20])

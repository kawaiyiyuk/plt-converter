import unittest

import pymupdf as fitz
from shapely import LineString
from app.services.pdf_to_plt import convert_pdf_to_plt
from app.services.plt_parser import parse_plt


def sample(kind, shade):
    with fitz.open() as source, fitz.open() as pdf:
        p = source.new_page(width=400, height=500)
        p.draw_rect((30, 50, 260, 410), width=1.5, fill=(.8,) * 3)
        if kind == 'cover':
            p.draw_line((30, 310), (260, 310), width=1.5)
            p.draw_rect((100, 43, 125, 56), color=None, fill=(shade,) * 3)
        else:
            rect = (100, 80, 180, 240) if kind == 'inside' else (300, 80, 365, 240)
            p.draw_rect(rect, width=3, color=(shade,) * 3)
        pm = p.get_pixmap(colorspace=fitz.csGRAY, matrix=fitz.Matrix(2, 2))
        page = pdf.new_page(width=400, height=500)
        page.insert_image(page.rect, pixmap=pm)
        return pdf.tobytes(deflate=True)


class PanelTest(unittest.TestCase):
    def test_inner_and_outer_gray_pieces_remain_closed(self):
        for kind, shade in [('inside', .74), ('inside', .765), ('inside', .77), ('outside', .79), ('outside', .84), ('outside', .86)]:
            with self.subTest(kind=kind, shade=shade):
                data, _ = convert_pdf_to_plt(sample(kind, shade), {}, independent_tool=True)
                lines = [LineString([(p['x']/40, p['y']/40) for p in line['points']])
                         for line in parse_plt(data)['shapes']]
                self.assertEqual(len(lines), 2)
                self.assertTrue(all(line.is_ring for line in lines))
                self.assertAlmostEqual(min(line.length for line in lines),
                                       (480 if kind == 'inside' else 450)*25.4/72, delta=1.5)

    def test_unrelated_face_cannot_hide_outer_gap(self):
        for shade in (.8, .88, 1):
            with self.subTest(shade=shade), self.assertRaisesRegex(ValueError, '无法确认'):
                convert_pdf_to_plt(sample('cover', shade), {}, independent_tool=True)

    def test_same_color_layer_cannot_restore_a_line_underneath_it(self):
        with fitz.open() as source, fitz.open() as pdf:
            p = source.new_page(width=400, height=500)
            p.draw_rect((30, 50, 260, 410), width=1.5, fill=(.8,)*3)
            p.draw_line((30, 260), (260, 260), width=1.5)
            page = pdf.new_page(width=400, height=500)
            page.insert_image(page.rect, pixmap=p.get_pixmap(colorspace=fitz.csGRAY, matrix=fitz.Matrix(2, 2)))
            page.draw_rect((100, 240, 180, 280), color=None, fill=(.74,)*3)
            for mode in (True, False):
                with self.subTest(mode=mode), self.assertRaisesRegex(ValueError, '灰底区域有遮挡'):
                    convert_pdf_to_plt(pdf.tobytes(), {'simple_mode': mode}, independent_tool=True)

"""检测真实的扫描边缘和灰块，不能凭小闭环放行截断的大框。"""
import unittest
import pymupdf as fitz
from shapely import MultiLineString, LineString
from app.services.pdf_to_plt import convert_pdf_to_plt
from app.services.plt_parser import parse_plt


def image_pdf(gray=None, occlude=False):
    with fitz.open() as draft, fitz.open() as doc:
        p = draft.new_page(width=400, height=500)
        points = [(45,50),(350,50),(350,400),(45,400),(45,50)]
        if gray is not None:
            p.draw_rect((45,50,350,400),color=None,fill=(gray,)*3)
        p.draw_polyline(points, width=1.5)
        p.draw_line((45,160),(145,210),width=1.5)
        p.draw_line((45,250),(350,250),width=1.5)
        if occlude:
            p.draw_rect((180,45,199,57),fill=(.88,)*3,color=None)
        pm = p.get_pixmap(colorspace=fitz.csGRAY,matrix=fitz.Matrix(2,2))
        samples = bytearray(pm.samples)
        if gray is None:
            # 半色调边缘比主体向外多延续一两个像素。
            for x in range(200,350,3):
                samples[96*pm.width+x] = 222
                samples[97*pm.width+x] = 221
        page = doc.new_page(width=400,height=500)
        page.insert_image(page.rect,pixmap=fitz.Pixmap(fitz.csGRAY,pm.width,pm.height,bytes(samples),False))
        return doc.tobytes(deflate=True)


class ScanFringeTest(unittest.TestCase):
    def test_measured_branch_keeps_its_original_outline(self):
        for gray in (None, .81):
            for simple in (False,True):
                with self.subTest(gray=gray,simple=simple):
                    raw,_ = convert_pdf_to_plt(image_pdf(gray),dict(simple_mode=simple),independent_tool=True)
                    strokes=MultiLineString([[(p['x']/40,p['y']/40) for p in shape['points']]
                                             for shape in parse_plt(raw)['shapes']])
                    expected=MultiLineString([[(x*25.4/72,(500-y)*25.4/72) for x,y in part] for part in
                                [[(45,50),(350,50),(350,400),(45,400),(45,50)],[(45,160),(145,210)],[(45,250),(350,250)]]])
                    self.assertLess(strokes.hausdorff_distance(expected),.6)
                    self.assertAlmostEqual(strokes.length,expected.length,delta=2)

    def test_pale_cover_still_cannot_be_bridged(self):
        with self.assertRaisesRegex(ValueError,'无法确认'):
            convert_pdf_to_plt(image_pdf(occlude=True),{},independent_tool=True)

    def test_gray_backing_must_not_hide_a_second_lighter_piece(self):
        with fitz.open() as draft, fitz.open() as doc:
            p = draft.new_page(width=400, height=500)
            p.draw_rect((30, 50, 260, 410), width=1.5, fill=(.8,)*3)
            p.draw_rect((300, 80, 365, 240), width=2, color=(.79,)*3)
            pm = p.get_pixmap(colorspace=fitz.csGRAY, matrix=fitz.Matrix(2, 2))
            page = doc.new_page(width=400,height=500)
            page.insert_image(page.rect, pixmap=pm)
            output, _ = convert_pdf_to_plt(doc.tobytes(), {}, independent_tool=True)
            paths = MultiLineString([[(p['x']/40, p['y']/40) for p in shape['points']]
                                     for shape in parse_plt(output)['shapes']])
            self.assertAlmostEqual(paths.bounds[2], 365*25.4/72, delta=.5)

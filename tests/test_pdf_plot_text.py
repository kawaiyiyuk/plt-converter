import unittest

import pymupdf as fitz

from app.services.pdf_plot_text import text_outline_page


class TextOutlineTest(unittest.TestCase):
    def test_mixed_page_keeps_visible_text_and_excludes_hidden_text_and_graphics(self):
        with fitz.open() as source:
            page = source.new_page(width=300, height=200)
            page.draw_line((10, 10), (290, 190))
            page.insert_text((30, 70), "Sleeve 90", fontsize=18)
            page.insert_text((30, 130), "hidden", fontsize=20, render_mode=3)
            pdf = source.tobytes()
        with fitz.open("pdf", pdf) as source:
            document, result = text_outline_page(source[0], fitz)
            with document:
                drawings = result.get_drawings(extended=True)
                points = [
                    item for d in drawings if d["type"] in ("s", "f", "fs") for item in d["items"]
                ]
                self.assertTrue(points)
                self.assertTrue(
                    all(d["rect"].y1 < 90 for d in drawings if d["type"] in ("s", "f", "fs"))
                )
                self.assertEqual(tuple(result.rect), tuple(source[0].rect))

    def test_rotated_page_follows_display_coordinates(self):
        with fitz.open() as source:
            page = source.new_page(width=300, height=200)
            page.insert_text((30, 70), "Sleeve", fontsize=18)
            page.set_rotation(90)
            pdf = source.tobytes()
        with fitz.open("pdf", pdf) as source:
            document, result = text_outline_page(source[0], fitz)
            with document:
                expected = source[0].get_texttrace()[0]["bbox"]
                expected = fitz.Rect(expected) * source[0].rotation_matrix
                actual = fitz.EMPTY_RECT()
                for drawing in result.get_drawings():
                    actual |= drawing["rect"]
                self.assertEqual(tuple(result.rect), tuple(source[0].rect))
                self.assertTrue(expected.intersects(actual))

    def test_chinese_and_multiline_use_embedded_glyphs(self):
        with fitz.open() as source:
            page = source.new_page(width=250, height=250)
            page.insert_text((30, 60), "袖口剪口", fontname="china-s", fontsize=18)
            page.insert_text((30, 100), "SIZE 90", fontsize=12)
            document, result = text_outline_page(page, fitz)
            with document:
                marks = [d["rect"] for d in result.get_drawings()]
                self.assertTrue(any(r.y1 < 70 for r in marks))
                self.assertTrue(any(80 < r.y0 < 110 for r in marks))

    def test_non_text_page_returns_none(self):
        with fitz.open() as source:
            page = source.new_page()
            page.draw_line((10, 10), (20, 20))
            self.assertIsNone(text_outline_page(page, fitz))

    def test_transparent_text_is_not_exported(self):
        with fitz.open() as source:
            page = source.new_page()
            page.insert_text((30, 70), "Hidden", fontsize=18, fill_opacity=0)
            self.assertIsNone(text_outline_page(page, fitz))

    def test_invisible_text_is_not_exposed_when_page_also_has_visible_text(self):
        with fitz.open() as source:
            page = source.new_page()
            page.insert_text((30, 70), "Visible", fontsize=18)
            page.insert_text((30, 130), "Hidden", fontsize=18, fill_opacity=0)
            document, result = text_outline_page(page, fitz)
            with document:
                self.assertTrue(all(d["rect"].y1 < 90 for d in result.get_drawings()))

    def test_white_text_on_white_background_is_invisible(self):
        with fitz.open() as source:
            page = source.new_page(width=200, height=100)
            page.insert_text((30, 70), "Hidden", fontsize=18, color=(1, 1, 1))
            self.assertIsNone(text_outline_page(page, fitz))

    def test_white_text_on_dark_background_becomes_plot_visible(self):
        with fitz.open() as source:
            page = source.new_page(width=200, height=100)
            page.draw_rect((20, 40, 120, 80), fill=(0, 0, 0), color=None)
            page.insert_text((30, 70), "Visible", fontsize=18, color=(1, 1, 1))
            document, result = text_outline_page(page, fitz)
            with document:
                drawings = result.get_drawings()
                self.assertTrue(drawings)
                self.assertTrue(all(d["fill"] == (0, 0, 0) for d in drawings))

    def test_opaque_cover_of_text_does_not_leak(self):
        with fitz.open() as source:
            page = source.new_page(width=200, height=100)
            page.insert_text((30, 70), "Secret", fontsize=18)
            page.draw_rect((20, 40, 120, 80), fill=(1, 1, 1), color=None)
            self.assertIsNone(text_outline_page(page, fitz))

    def test_fill_path_bounding_box_encloses_text_without_touching_it(self):
        with fitz.open() as source:
            page = source.new_page(width=200, height=100)
            page.insert_text((70, 55), "A", fontsize=18)
            shape = page.new_shape()
            shape.draw_rect((10, 10, 190, 90))
            shape.draw_rect((30, 25, 160, 75))
            shape.finish(fill=(0, 0, 0), color=None, even_odd=True)
            shape.commit()
            document, result = text_outline_page(page, fitz)
            with document:
                drawings = result.get_drawings()
                self.assertGreater(len(drawings), 0)
                self.assertTrue(
                    any(item[0] == "c" for d in drawings for item in d["items"])
                    or any(len(d["items"]) < 30 for d in drawings)
                )

    def test_partially_covered_text_keeps_only_visible_pixels(self):
        with fitz.open() as source:
            page = source.new_page(width=180, height=100)
            page.insert_text((30, 70), "Secret", fontsize=18)
            page.draw_rect((20, 40, 55, 80), fill=(1, 1, 1), color=None)
            document, result = text_outline_page(page, fitz)
            with document:
                drawings = result.get_drawings()
                self.assertTrue(drawings)
                self.assertGreater(min(d["rect"].x0 for d in drawings), 54)


    def test_dark_text_on_matching_background_stays_invisible(self):
        with fitz.open() as doc:
            page = doc.new_page(width=160, height=80)
            page.draw_rect((0, 0, 160, 80), color=None, fill=(0, 0, 0))
            page.insert_text((10, 40), "Invisible black", color=(0, 0, 0))
            self.assertIsNone(text_outline_page(page, fitz))


if __name__ == "__main__":
    unittest.main()

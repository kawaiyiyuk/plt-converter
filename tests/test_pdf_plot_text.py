import re
import unittest
from collections import Counter

import pymupdf as fitz

from app.services.pdf_plot_text import text_outline_page, without_internal_print_text
from app.services.pdf_renderer import render_pdf
from app.services.pdf_to_plt import convert_pdf_to_plt, read_pdf_layout_metadata
from app.services.plt_parser import parse_plt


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


class RoundtripPrintTextTest(unittest.TestCase):
    square = b"IN;PU0,0;PD4000,0,4000,4000,0,4000,0,0;PU;"

    def render(self, source=None, **options):
        data, _ = render_pdf(parse_plt(source or self.square), options)
        return data

    def paths(self, data, *, simple_mode, metadata_mode="original"):
        metadata = read_pdf_layout_metadata(data)
        options = {key: metadata[key] for key in ("rows", "columns", "order", "page_slots")}
        options.update({f"crop_{side}_mm": value for side, value in metadata["crop_margins_mm"].items()})
        plt, _ = convert_pdf_to_plt(
            data, dict(options, simple_mode=simple_mode, metadata_mode=metadata_mode),
            independent_tool=True, merge_over_limit=True,
        )
        start = (0, 0)
        edges = []
        for command in plt.decode().split(";"):
            if command[:2] not in ("PU", "PD"):
                continue
            coords = list(map(int, re.findall(r"-?\d+", command)))
            for end in zip(coords[::2], coords[1::2]):
                if command[:2] == "PD" and end != start:
                    edges.append((start, end))
                start = end
        return edges

    def test_rewritten_pages_do_not_add_plotter_paths(self):
        original = self.render()
        with fitz.open("pdf", original) as source:
            lossless = source.tobytes(garbage=4, deflate=True)
            page = source[0]
            contents = page.get_contents()[0]
            source.update_stream(contents, source.xref_stream(contents).replace(b"\n", b"\r\n"))
            crlf = source.tobytes()
            cleaned = source.tobytes(garbage=4, deflate=True, clean=True)
        expected = Counter([((0, 0), (0, 4000)), ((0, 4000), (4000, 4000)),
                            ((4000, 0), (4000, 4000)), ((0, 0), (4000, 0))])
        for name, data in (("original", original), ("lossless", lossless), ("CRLF", crlf), ("cleaned", cleaned)):
            for simple in (False, True):
                with self.subTest(name=name, simple_mode=simple):
                    edges = self.paths(data, simple_mode=simple)
                    self.assertEqual(Counter(tuple(sorted(edge)) for edge in edges), expected)
        self.assertGreater(len(self.paths(cleaned, simple_mode=True, metadata_mode="current")), 4)

    def test_text_arrays_and_stream_comments_do_not_add_plotter_paths(self):
        original = self.render()
        expected = self.paths(original, simple_mode=False)
        show_text = rb"<([0-9A-F]+)> Tj"
        for name, rewrite in (
            ("one string", lambda raw: re.sub(show_text, rb"[<\1>] TJ", raw)),
            ("split string", lambda raw: re.sub(show_text, lambda m: b"[<" + m[1][:2] + b"> <" + m[1][2:] + b">] TJ", raw)),
            ("zero displacement and escaped string", lambda raw: re.sub(
                show_text, lambda m: b"[(\\%03o) -0.0 %% intra-array\r\n<%s>] TJ" % (int(m[1][:2], 16), m[1][2:]), raw,
            )),
            ("comments between operations", lambda raw: raw.replace(b" rg\nBT", b" rg % editor note\r\nBT")),
        ):
            with self.subTest(rewrite=name), fitz.open("pdf", original) as document:
                page = document[0]
                pixels = page.get_pixmap(matrix=fitz.Matrix(2, 2)).samples
                xref = page.get_contents()[0]
                raw = document.xref_stream(xref)
                altered = rewrite(raw)
                self.assertNotEqual(raw, altered)
                document.update_stream(xref, altered)
                rewritten = document.tobytes()
                with fitz.open("pdf", rewritten) as changed:
                    self.assertEqual(changed[0].get_pixmap(matrix=fitz.Matrix(2, 2)).samples, pixels)
                self.assertEqual(self.paths(rewritten, simple_mode=False), expected)
                self.assertEqual(self.paths(rewritten, simple_mode=True), expected)

    def test_text_array_that_changes_glyph_positions_is_preserved(self):
        with fitz.open("pdf", self.render()) as source:
            page = source[0]
            xref = page.get_contents()[0]
            content = source.xref_stream(xref)
            content = content.replace(b"<3520636D202F203530206D6D> Tj", b"[<35> -125 <20636D202F203530206D6D>] TJ")
            source.update_stream(xref, content)
            data = source.tobytes()
        with fitz.open("pdf", data) as source:
            with without_internal_print_text(source[0], fitz) as cleaned:
                self.assertEqual(cleaned[0].get_text().strip(), "5 cm / 50 mm")

    def test_user_labels_survive_same_text_and_overlap(self):
        with fitz.open("pdf", self.render()) as source:
            page = source[0]
            page.insert_text((18, 78), "1-1", fontname="helv", fontsize=48)
            page.insert_text((220, 140), "5 cm / 50 mm", fontsize=10, color=(1, 0, 0))
            data = source.tobytes(garbage=4, deflate=True, clean=True)
        with fitz.open("pdf", data) as source:
            with without_internal_print_text(source[0], fitz) as cleaned:
                letters = [
                    ("".join(chr(char[0]) for char in span["chars"]), span["color"])
                    for span in cleaned[0].get_texttrace()
                ]
                self.assertEqual(letters, [("1-1", (0, 0, 0)), ("5 cm / 50 mm", (1, 0, 0))])
            self.assertEqual(len(source[0].get_texttrace()), 5)
        edges = self.paths(data, simple_mode=True)
        self.assertGreater(len(edges), 4)
        self.assertEqual(edges[:4], self.paths(self.render(), simple_mode=False))

    def test_partial_tiled_pdf_uses_original_slot_and_keeps_source_annotations(self):
        original = self.render(b"IN;PU0,0;PD12000,0,12000,4000;PU;", enabled_pages=[1])
        with fitz.open("pdf", original) as source:
            page = source[0]
            page.add_ink_annot([[(50, 200), (100, 200)]])
            data = source.tobytes(garbage=4, deflate=True, clean=True)
        with fitz.open("pdf", data) as source:
            self.assertIn("1-2", source[0].get_text())
            with without_internal_print_text(source[0], fitz) as cleaned:
                self.assertEqual(cleaned[0].get_text(), "")
                self.assertEqual(len(list(cleaned[0].annots())), 1)
            self.assertIn("1-2", source[0].get_text())

    def test_scale_only_single_sheet_keeps_unrelated_page_number(self):
        data = self.render(single_page_output=True, show_page_number=False)
        with fitz.open("pdf", data) as source:
            page = source[0]
            xref = page.get_contents()[0]
            raw = source.xref_stream(xref)
            y = page.mediabox.height - 78
            extra = f"\nq .16 .24 .27 rg BT /F2 48 Tf 1 0 0 1 18 {y:.3f} Tm (1-1) Tj ET Q"
            source.update_stream(xref, raw + extra.encode())
            cleaned_data = source.tobytes(clean=True)
        with fitz.open("pdf", cleaned_data) as source:
            with without_internal_print_text(source[0], fitz) as cleaned:
                self.assertEqual(cleaned[0].get_text().strip(), "1-1")


if __name__ == "__main__":
    unittest.main()

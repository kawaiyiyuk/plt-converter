import unittest

import pymupdf as fitz

from app.services.pdf_plot_text import without_internal_print_text
from app.services.pdf_renderer import MM_TO_PT, render_pdf
from app.services.pdf_to_plt import convert_pdf_to_plt, read_pdf_layout_metadata
from app.services.plt_parser import parse_plt


class LegacyPrintLabelsTest(unittest.TestCase):
    drawing = b"IN;PU0,0;PD4000,0,4000,4000,0,4000,0,0;PU;"
    label = "50 mm x 50 mm"
    red = (1, 0, 0)

    def _pdf(self, paper="A4"):
        data, _ = render_pdf(parse_plt(self.drawing), {"paper_size": paper})
        return data

    def _add_label(self, source, *, frame_origin_mm=(69, 181), side_mm=50,
                   font_size=11, dx_mm=8, frame_width=0.7, intervening_ink=False,
                   separate_body_label=False, include_label=True):
        with fitz.open("pdf", source) as document:
            page = document[0]
            left, top = (pos * MM_TO_PT for pos in frame_origin_mm)
            side = side_mm * MM_TO_PT
            page.draw_rect((left, top, left + side, top + side), color=self.red, width=frame_width)
            if intervening_ink:
                page.draw_line((30, 220), (40, 220))
            if include_label:
                page.insert_text((left + dx_mm * MM_TO_PT, top + side + 5 * MM_TO_PT),
                                 self.label, fontsize=font_size, color=self.red)
            if separate_body_label:
                page.insert_text((60, 180), self.label, fontsize=11, color=self.red)
            return document.tobytes()

    def _convert(self, data, *, simple=True, mode="original"):
        metadata = read_pdf_layout_metadata(data)
        options = {key: metadata[key] for key in ("rows", "columns", "order", "page_slots")}
        options.update({f"crop_{side}_mm": value for side, value in metadata["crop_margins_mm"].items()})
        return convert_pdf_to_plt(
            data, dict(options, simple_mode=simple, metadata_mode=mode),
            independent_tool=True, merge_over_limit=True,
        )

    def test_legacy_print_label_adds_no_plotter_ink_or_extent_in_original_layout(self):
        for paper, origin in (("A1", (528, 16)), ("A4", (69, 181))):
            with self.subTest(paper=paper):
                plain = self._pdf(paper)
                printed = self._add_label(plain, frame_origin_mm=origin)
                with fitz.open("pdf", printed) as document:
                    rewritten = document.tobytes(garbage=4, deflate=True, clean=True)
                expected, _ = self._convert(plain, simple=False)
                for data in (printed, rewritten):
                    result, layout = self._convert(data)
                    self.assertEqual(result, expected)
                    metrics = parse_plt(result)["metrics"]
                    self.assertAlmostEqual(metrics["width_mm"], layout["width_mm"])
                    self.assertAlmostEqual(metrics["height_mm"], layout["height_mm"])

    def test_similar_body_labels_are_preserved(self):
        plain = self._pdf()
        for different in ({"side_mm": 49}, {"frame_width": 1}, {"font_size": 10},
                          {"dx_mm": 9}, {"intervening_ink": True}):
            with self.subTest(different=different):
                with fitz.open("pdf", self._add_label(plain, **different)) as source:
                    with without_internal_print_text(source[0], fitz) as cleaned:
                        self.assertEqual(cleaned[0].get_text().strip(), self.label)
        with fitz.open("pdf", self._add_label(plain, separate_body_label=True)) as source:
            with without_internal_print_text(source[0], fitz) as cleaned:
                self.assertEqual(cleaned[0].get_text().strip(), self.label)
                self.assertAlmostEqual(cleaned[0].get_texttrace()[0]["chars"][0][2][0], 60)
            self.assertEqual(source[0].get_text().count(self.label), 2)

    def test_current_content_keeps_the_legacy_label(self):
        plain = self._pdf()
        with_label, _ = self._convert(self._add_label(plain), mode="current")
        without_label, _ = self._convert(self._add_label(plain, include_label=False), mode="current")
        self.assertGreater(with_label.count(b"PD"), without_label.count(b"PD"))


if __name__ == "__main__":
    unittest.main()

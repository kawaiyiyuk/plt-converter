import unittest

import pymupdf as fitz

from app.services.pdf_print_text import detect_print_text
from app.services.pdf_plot_text import text_outline_page


def make_source(labels, also_label=False, rotated=False):
    doc = fitz.open()
    for index, label in enumerate(labels):
        page = doc.new_page(width=200, height=200)
        page.draw_line((10, 10), (190, 190))
        page.insert_text((78, 180), label, fontsize=14, color=(0.5, 0.5, 0.5))
        page.insert_text((25, 70), "Sleeve", fontsize=12)
        if also_label:
            page.insert_text((25, 110), label, fontsize=10)
        if rotated:
            page.set_rotation(90)
    return doc


class PrintedTextTest(unittest.TestCase):
    def test_grid_page_numbers_are_detected_and_other_text_preserved(self):
        with make_source(["1-1", "1-2", "2-1", "2-2"], also_label=True) as source:
            cells = {index: divmod(index, 2) for index in range(4)}
            detected = detect_print_text(source, cells, fitz)
            self.assertEqual(set(detected), set(range(4)))
            for index in range(4):
                self.assertEqual(len(detected[index]), 1)
                doc, page = text_outline_page(source[index], fitz, detected[index])
                with doc:
                    self.assertTrue(page.get_drawings())
                    self.assertTrue(all(d["rect"].y1 < 120 for d in page.get_drawings()))

    def test_diagonal_repeated_watermark_and_same_words_in_label(self):
        doc = fitz.open()
        try:
            for _ in range(4):
                page = doc.new_page(width=250, height=250)
                page.insert_text(
                    (30, 80),
                    "copyright pattern",
                    fontsize=12,
                    morph=(fitz.Point(30, 80), fitz.Matrix(1, 1).prerotate(30)),
                )
                page.insert_text((30, 170), "copyright pattern", fontsize=12)
            selected = detect_print_text(doc, {i: divmod(i, 2) for i in range(4)}, fitz)
            self.assertEqual(len(selected), 4)
            for index in range(4):
                self.assertEqual(len(selected[index]), 1)
                converted = text_outline_page(doc[index], fitz, selected[index])
                self.assertIsNotNone(converted)
                with converted[0] as output:
                    self.assertTrue(all(d["rect"].y0 > 140 for d in output[0].get_drawings()))
        finally:
            doc.close()

    def test_inconsistent_numbers_keep_all(self):
        with make_source(["1-1", "9-2", "2-1", "2-2"]) as source:
            cells = {index: divmod(index, 2) for index in range(4)}
            self.assertFalse(detect_print_text(source, cells, fitz))

    def test_sequence_numbers_require_total_and_original_page_order(self):
        with make_source(["1/4", "2/4", "3/4", "4/4"]) as source:
            cells = {index: divmod(index, 2) for index in range(4)}
            self.assertEqual(len(detect_print_text(source, cells, fitz)), 4)
        with make_source(["1/4", "3/4", "2/4", "4/4"]) as source:
            cells = {index: divmod(index, 2) for index in range(4)}
            self.assertFalse(detect_print_text(source, cells, fitz))

    def test_single_page_keeps_number(self):
        with make_source(["1-1"]) as source:
            self.assertFalse(detect_print_text(source, {0: (0, 0)}, fitz))

    def test_overlapping_other_text_keeps_page_number(self):
        with make_source(["1-1", "1-2", "2-1", "2-2"]) as source:
            source[0].insert_text((78, 180), "label", fontsize=14)
            self.assertFalse(detect_print_text(source, {i: divmod(i, 2) for i in range(4)}, fitz))

    def test_redaction_keeps_rotated_page_geometry(self):
        with make_source(["1-1", "1-2", "2-1", "2-2"], also_label=True, rotated=True) as source:
            cells = {index: divmod(index, 2) for index in range(4)}
            detected = detect_print_text(source, cells, fitz)
            self.assertEqual(len(detected), 4)
            doc, page = text_outline_page(source[0], fitz, detected[0])
            with doc:
                self.assertEqual(tuple(page.rect), tuple(source[0].rect))
                self.assertTrue(page.get_drawings())


if __name__ == "__main__":
    unittest.main()

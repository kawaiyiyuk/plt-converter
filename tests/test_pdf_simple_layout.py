import unittest
from unittest.mock import patch

import pymupdf as fitz

from app.services.pdf_layout_optimizer import _extract_vector_segments, build_edge_signatures, optimize_pdf_layout
from app.services.pdf_simple_layout import choose_numbered_layout


class SimpleLayoutTest(unittest.TestCase):
    def test_numbered_layout_uses_seams_to_reorder_pages(self):
        # Synthetic 2×3 grid, where source order deliberately differs from layout.
        classes = [(0, 0), (1, 2), (0, 2), (1, 0), (0, 1), (1, 1)]
        signatures = [
            {'left': [], 'right': [10], 'top': [], 'bottom': [21]},
            {'left': [50], 'right': [], 'top': [23], 'bottom': []},
            {'left': [30], 'right': [], 'top': [], 'bottom': [23]},
            {'left': [], 'right': [40], 'top': [21], 'bottom': []},
            {'left': [10], 'right': [30], 'top': [], 'bottom': [22]},
            {'left': [40], 'right': [50], 'top': [22], 'bottom': []},
        ]
        layout = choose_numbered_layout(classes, signatures)
        self.assertIsNotNone(layout)
        self.assertEqual(layout['page_slots'], [0, 4, 2, 3, 5, 1])

    def test_ambiguous_or_unverified_seams_are_rejected(self):
        classes = [(0, 0), (0, 1), (1, 0), (1, 1)]
        signatures = [dict.fromkeys(('left', 'right', 'top', 'bottom'), []) for _ in classes]
        self.assertIsNone(choose_numbered_layout(classes, signatures))

    def test_default_and_simple_options_are_supported(self):
        # Invalid source reaches the existing PDF validation in both modes.
        with self.assertRaises(ValueError):
            optimize_pdf_layout(b'bad')
        with self.assertRaises(ValueError):
            optimize_pdf_layout(b'bad', simple_mode=True)

    def test_unrecognized_pages_keep_ordinary_result_with_mixed_curves(self):
        with fitz.open() as doc:
            for index in range(6):
                page = doc.new_page(width=180, height=260)
                page.draw_line((0, 30 + index), (180, 40 + index))
                page.draw_bezier((30, 60), (160, 60), (10, 200), (150, 200))
                for offset in range(10):
                    page.draw_line((80, 85 + offset), (100, 85 + offset))
            source = doc.tobytes()
        self.assertEqual(optimize_pdf_layout(source), optimize_pdf_layout(source, simple_mode=True))

    def test_boundary_filter_preserves_signatures_including_bezier_extrema(self):
        with fitz.open() as doc:
            for offset in range(4):
                page = doc.new_page(width=240, height=300)
                page.draw_bezier((80, 90), (0, 70 + offset), (220, 170), (130, 210))
                page.draw_rect(fitz.Rect(20, 30, 220, 270))
                page.draw_line((35, 70), (210, 260))
                for index in range(20):
                    page.draw_line((100, 100 + index), (120, 110 + index))
            sizes, original = _extract_vector_segments(doc, fitz)
            margins = {'left': 20, 'right': 15, 'top': 10, 'bottom': 17}
            sizes_filtered, filtered = _extract_vector_segments(doc, fitz, boundary_margins=margins)
            self.assertEqual(sizes, sizes_filtered)
            for crop in [dict.fromkeys(margins, 0), dict.fromkeys(margins, 7.5), margins]:
                self.assertEqual(build_edge_signatures(original, 240, 300, crop),
                                 build_edge_signatures(filtered, 240, 300, crop))

"""Performance invariants for unchanged physical seam and preview data."""
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import pymupdf as fitz

from app.services import pdf_layout_optimizer as layout
from app.services.pdf_to_plt import transparent_preview


class CountingPage:
    rotation_matrix = None

    def __init__(self, angle):
        self.angle = angle
        self.rect_calls = self.rotation_calls = 0

    @property
    def rect(self):
        self.rect_calls += 1
        return fitz.Rect(0, 0, 100, 120)

    @property
    def rotation(self):
        self.rotation_calls += 1
        return self.angle

    def get_drawings(self, **_):
        return [dict(type='s', color=(0, 0, 0), rect=(0, 0, 100, 120),
                     items=[('l', (0, y), (100, y)) for y in range(1, 101)])]


class PreviewSeamPerformanceTests(unittest.TestCase):
    def test_seam_metadata_reads_bounded_by_pages_not_items(self):
        for angle in (0, 90):
            with self.subTest(angle=angle):
                page = CountingPage(angle)
                document = SimpleNamespace(page_count=1, load_page=lambda _: page)
                sizes, segments = layout._extract_vector_segments(
                    document, fitz, boundary_margins=dict.fromkeys(layout.EDGE_NAMES, 0))
                self.assertEqual(sizes, [(100, 120)])
                self.assertEqual(segments, [[((0, y), (100, y)) for y in range(1, 101)]])
                self.assertLessEqual(page.rect_calls, 2)
                self.assertEqual(page.rotation_calls, 1)

    def test_numbered_template_scanned_once_even_if_not_found(self):
        with fitz.open() as document:
            for _ in range(6):
                document.new_page()
            source = document.tobytes()
        for shared in (False, True):
            with self.subTest(shared=shared), patch(
                'app.services.pdf_simple_layout.simple_numbered_suggestion', return_value=None
            ) as probe:
                result = layout.optimize_pdf_layout(source, simple_mode=True, shared_layout=shared)
                self.assertEqual(result['confidence'], 'low')
                self.assertEqual(probe.call_count, 1)

    def test_rgb_minimum_can_be_any_channel_across_rows(self):
        pixels = [(v, 194, 180) for v in range(256)]
        colors = [tuple(row[shift:] + row[:shift]) for shift in range(3) for row in pixels]
        raw = bytes(c for row in colors for c in row)
        expected = bytes(c - min(row) for row in colors for c in (*row, 255))
        pixmap = fitz.Pixmap(fitz.csRGB, 256, 3, raw, False)
        self.assertEqual(transparent_preview(pixmap, fitz).samples, expected)

import importlib.util
import sys
import unittest
from unittest.mock import patch
from xml.etree import ElementTree

import pymupdf as fitz

from app.services import pdf_plot_text as text


class _Pixmap:
    def __init__(self, width, height, channels, data):
        self.width = width
        self.height = height
        self.n = channels
        self.stride = width * channels
        self.data = data
        self.allow_sample_copy = True
        self.allow_sample_view = True

    @property
    def samples(self):
        if not self.allow_sample_copy:
            raise AssertionError("the fast path should read the existing pixel buffer")
        return bytes(self.data)

    @property
    def samples_mv(self):
        if not self.allow_sample_view:
            raise AttributeError("pixel buffer unavailable")
        return memoryview(self.data)


def _layers(width, height, changed, coverage):
    full = bytearray(width * height * 3)
    background = bytes(len(full))
    letters = bytearray(width * height * 4)
    for x, y, channel in changed:
        full[(y * width + x) * 3 + channel] = 1
    for x, y in coverage:
        letters[(y * width + x) * 4 + 3] = 1
    return (
        _Pixmap(width, height, 3, full),
        _Pixmap(width, height, 3, background),
        _Pixmap(width, height, 4, letters),
    )


def _run(layers, force_raster=False):
    full, _, _ = layers
    svg = ElementTree.fromstring("<svg/>")
    with patch.object(text, "_render_svg", side_effect=layers):
        result = text._visible_overlap_text(
            svg, svg, fitz, full.width / 4, full.height / 4, force_raster
        )
    if result is None or result is False:
        return result
    with result:
        return result[0].read_contents()


def _reference_contents(width, height, runs):
    with fitz.open() as document:
        page = document.new_page(width=width / 4, height=height / 4)
        shape = page.new_shape()
        for x0, x1, y in runs:
            shape.draw_rect(fitz.Rect(x0 / 4, y / 4, x1 / 4, (y + 1) / 4))
        shape.finish(fill=(0, 0, 0), color=None)
        shape.commit()
        return page.read_contents()


class TextPerformanceTest(unittest.TestCase):
    @unittest.skipUnless(importlib.util.find_spec("numpy"), "NumPy unavailable")
    def test_pixel_blocks_match_reference_without_copying_samples(self):
        changed = [(0, 0, 0), (1, 0, 1), (4, 0, 2),
                   (0, 64, 0), (2, 64, 1), (3, 64, 2), (4, 64, 0)]
        coverage = [(x, y) for x, y, _ in changed if (x, y) != (0, 64)] + [(1, 64)]
        layers = _layers(5, 65, changed, coverage)
        for layer in layers:
            layer.allow_sample_copy = False
        self.assertEqual(
            _run(layers), _reference_contents(5, 65, [(0, 2, 0), (4, 5, 0), (2, 5, 64)])
        )

    @unittest.skipUnless(importlib.util.find_spec("numpy"), "NumPy unavailable")
    def test_unchanged_rgb_block_skips_run_indexing(self):
        import numpy as np

        layers = _layers(4, 65, [(3, 64, 1)], [(0, 0), (3, 64)])
        with patch.object(np, "count_nonzero", wraps=np.count_nonzero) as count_edges:
            self.assertEqual(_run(layers), _reference_contents(4, 65, [(3, 4, 64)]))
        self.assertEqual(count_edges.call_count, 1)

    def test_color_difference_at_end_of_pixel_buffer_is_visible(self):
        for width in range(1, 9):
            byte_count = width * 3
            remaining = byte_count % 8
            for index in range(byte_count - max(1, remaining), byte_count):
                with self.subTest(remaining=remaining, index=index):
                    x, channel = divmod(index, 3)
                    layers = _layers(width, 1, [(x, 0, channel)], [(x, 0)])
                    self.assertEqual(_run(layers, True), _reference_contents(width, 1, [(x, x + 1, 0)]))

    @unittest.skipUnless(importlib.util.find_spec("numpy"), "NumPy unavailable")
    def test_fully_covered_text_across_blocks_creates_no_runs(self):
        import numpy as np

        layers = _layers(4, 129, [], [(0, 0), (1, 64), (3, 128)])
        with patch.object(np, "count_nonzero", wraps=np.count_nonzero) as count_edges:
            self.assertIs(_run(layers, True), False)
        count_edges.assert_not_called()

    def test_pixel_buffer_compatibility_falls_back(self):
        expected = _reference_contents(4, 2, [(0, 1, 0), (3, 4, 1)])
        for name, value in (
            ("allow_sample_view", False), ("n", 4), ("stride", 16), ("data", b""),
        ):
            with self.subTest(attribute=name):
                layers = _layers(4, 2, [(0, 0, 1), (3, 1, 2)], [(0, 0), (3, 1)])
                if name == "data":
                    with patch.object(_Pixmap, "samples_mv", value):
                        self.assertEqual(_run(layers, True), expected)
                else:
                    setattr(layers[0], name, value)
                    self.assertEqual(_run(layers, True), expected)
        with patch.dict(sys.modules, {"numpy": None}):
            self.assertEqual(
                _run(_layers(4, 2, [(0, 0, 1), (3, 1, 2)], [(0, 0), (3, 1)]), True),
                expected,
            )

    def test_empty_pixels_and_run_limit_keep_existing_results(self):
        self.assertIs(_run(_layers(0, 3, [], [])), False)
        self.assertIs(_run(_layers(2, 1, [(0, 0, 1)], [(0, 0)])), None)
        self.assertIs(_run(_layers(2, 1, [(0, 0, 1)], [(1, 0)])), False)
        layers = _layers(4, 65, [(0, 0, 1), (0, 64, 1)], [(0, 0), (0, 64)])
        with patch.object(text, "_MAX_RASTER_RUNS", 2):
            self.assertEqual(_run(layers, True), _reference_contents(4, 65, [(0, 1, 0), (0, 1, 64)]))
        with patch.object(text, "_MAX_RASTER_RUNS", 1):
            with self.assertRaisesRegex(text.TextOutlineLimit, "PDF 文字遮挡区域过于复杂，无法安全提取可见文字"):
                _run(layers, True)

    @unittest.skipUnless(fitz.VersionBind == "1.28.2", "unverified Shape implementation")
    def test_rectangle_batches_keep_one_identical_drawing(self):
        points = [(x, 0) for x in range(0, 2049, 2)]
        runs = [(x, x + 1, y) for x, y in points]
        layers = _layers(2050, 1, [(x, y, 2) for x, y in points], points)
        expected = _reference_contents(2050, 1, runs)
        draw_rect = fitz.Shape.draw_rect
        buffered_lengths = []

        def capture(shape, rect):
            buffered_lengths.append(len(shape.draw_cont))
            return draw_rect(shape, rect)

        with patch.object(fitz.Shape, "draw_rect", capture):
            self.assertEqual(_run(layers, True), expected)
        self.assertEqual(len(buffered_lengths), len(runs))
        self.assertLess(max(buffered_lengths), len(expected) / 2)
        with patch.object(fitz, "VersionBind", "1.24.0"), patch.object(fitz.Shape, "draw_rect", capture):
            buffered_lengths.clear()
            self.assertEqual(_run(layers, True), expected)
        self.assertGreater(max(buffered_lengths), len(expected) / 2)

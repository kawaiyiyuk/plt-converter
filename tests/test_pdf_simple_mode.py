import unittest

import pymupdf as fitz

from app.routes import parse_pdf_render_options
from app.services.pdf_to_plt import convert_pdf_to_plt


class SimpleConversionTest(unittest.TestCase):
    def test_mode_is_opt_in_and_normal_options_stay_cache_compatible(self):
        self.assertNotIn("simple_mode", parse_pdf_render_options({}))
        self.assertNotIn("simple_mode", parse_pdf_render_options({"simple_mode": "false"}))
        self.assertIs(parse_pdf_render_options({"simple_mode": "true"})["simple_mode"], True)
        with self.assertRaisesRegex(ValueError, "simple_mode"):
            parse_pdf_render_options({"simple_mode": "maybe"})

    def test_uncertain_lines_repeated_notes_and_scale_boxes_survive(self):
        with fitz.open() as doc:
            for _ in range(4):
                page = doc.new_page(width=180, height=260)
                page.draw_rect(fitz.Rect(30, 45, 80, 95), color=(0.7, 0.7, 0.7))
                page.draw_line((14, 20), (168, 20), color=(1, 0, 0))
                page.draw_bezier((35, 85), (70, 95), (105, 145), (40, 180))
                page.draw_polyline([(60, 70), (62, 74), (64, 69)])
            source = doc.tobytes()
        options = {"rows": 2, "columns": 2, "output_rotation": 90}
        normal, layout = convert_pdf_to_plt(source, options)
        simple, simple_layout = convert_pdf_to_plt(source, dict(options, simple_mode=True))
        self.assertEqual(simple, normal)
        self.assertNotIn("simplification", layout)
        self.assertEqual(simple_layout["simplification"]["removed_objects"], 0)

    def test_only_repeated_marks_in_explicit_watermark_layer_are_removed(self):
        from app.services.plt_parser import parse_plt

        with fitz.open() as doc:
            watermark = doc.add_ocg("Watermark")
            for _ in range(2):
                p = doc.new_page(width=200, height=180)
                p.draw_rect((20, 20, 60, 30), color=(0.6, 0.6, 0.6), oc=watermark)
                p.draw_rect((65, 55, 105, 65), color=(0.6, 0.6, 0.6))
            source = doc.tobytes()
        options = {"columns": 2, "simple_mode": True}
        result, layout = convert_pdf_to_plt(source, options)
        self.assertEqual(layout["simplification"]["by_kind"], {"watermark": 2})
        self.assertEqual(parse_plt(result)["metrics"]["path_count"], 2)

    def test_no_twenty_thousand_segment_target_is_enforced(self):
        with fitz.open() as doc:
            page = doc.new_page()
            shape = page.new_shape()
            points = [(i % 350, 45 + (i % 2) * 18 + (i // 350)) for i in range(20_101)]
            shape.draw_polyline(points)
            shape.finish(closePath=False)
            shape.commit()
            source = doc.tobytes()
        _, layout = convert_pdf_to_plt(source, {"simple_mode": True})
        self.assertGreater(layout["simplification"]["output_segments"], 20_000)
        self.assertEqual(layout["simplification"]["removed_objects"], 0)

    def test_visible_native_text_and_vector_notch_on_same_page_are_both_exported(self):
        from app.services.plt_parser import parse_plt

        with fitz.open() as doc:
            p = doc.new_page(width=240, height=160)
            p.draw_polyline([(10, 20), (12, 26), (14, 20)])
            p.insert_text((95, 90), "袖口 90", fontname="china-s")
            source = doc.tobytes()
        output, stats = convert_pdf_to_plt(source, {"simple_mode": True})
        ordinary, _ = convert_pdf_to_plt(source, {})
        parsed = parse_plt(output)["metrics"]
        self.assertGreater(parsed["max_x"], parse_plt(ordinary)["metrics"]["max_x"] + 1000)
        self.assertEqual(parsed["min_x"], parse_plt(ordinary)["metrics"]["min_x"])
        self.assertEqual(stats["simplification"]["removed_objects"], 0)

    def test_over_limit_repeated_native_text_keeps_each_distinct_plot_edge(self):
        import os
        from unittest.mock import patch

        from app.services.plt_parser import parse_plt

        with fitz.open() as doc:
            page = doc.new_page(width=160, height=120)
            page.draw_line((4, 4), (30, 8))
            for _ in range(3):
                page.insert_text((24, 60), 'Size 90', fontsize=16)
            source = doc.tobytes()

        def plotted_edges(data):
            edges = []
            for shape in parse_plt(data)['shapes']:
                points = [(p['x'], p['y']) for p in shape['points']]
                edges.extend(tuple(sorted((a, b))) for a, b in zip(points, points[1:]) if a != b)
            return edges

        with patch.dict(os.environ, {'PDF_MAX_OUTPUT_SEGMENTS': '20000'}):
            original, _ = convert_pdf_to_plt(source, {'simple_mode': True}, merge_over_limit=True)
        expected = plotted_edges(original)
        self.assertGreater(len(expected), 1000)
        self.assertLess(len(set(expected)), 1000)
        with patch.dict(os.environ, {'PDF_MAX_OUTPUT_SEGMENTS': '1000'}):
            merged, layout = convert_pdf_to_plt(source, {'simple_mode': True}, merge_over_limit=True)
        actual = plotted_edges(merged)
        self.assertIs(layout['merged_overlaps'], True)
        self.assertEqual(set(actual), set(expected))
        self.assertEqual(len(actual), len(set(expected)))
        self.assertEqual(layout['simplification']['output_segments'], len(actual))

    def test_native_footer_removed_without_changing_other_annotations(self):
        from app.services.plt_parser import parse_plt
        with fitz.open() as doc:
            for index in range(4):
                page = doc.new_page(width=220, height=260)
                page.draw_line((30, 30), (60, 50))
                page.insert_text((80, 80), 'Keep 90')
                row, col = divmod(index, 2)
                page.insert_text((100, 230), f'{row+1}-{col+1}')
            data = doc.tobytes()
        result, layout = convert_pdf_to_plt(data, {'rows': 2, 'columns': 2, 'simple_mode': True})
        self.assertEqual(layout['simplification']['by_kind'], {'page_number': 4})
        self.assertGreater(parse_plt(result)['metrics']['path_count'], 8)

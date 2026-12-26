"""真实裁边、落笔和任务内重试。"""
import os
import unittest
from unittest.mock import patch

import pymupdf as fitz

from app.services import pdf_to_plt as plot
from app.services import pdf_mixed_visibility as mixed


def source():
    with fitz.open() as doc:
        for i in range(2):
            p = doc.new_page(width=120, height=120)
            x = 0 if i else 120
            pen = p.new_shape()
            for _ in range(285):
                pen.draw_line((x, 40), (x, 70))
                pen.draw_line((x, 70), (x, 40))
            pen.finish(closePath=False)
            pen.commit()
            p.draw_line((18, 60), (32, 62))
            p.draw_line((32, 62), (65, 91))
        return doc.tobytes()


class ReplayTests(unittest.TestCase):
    def test_reuse_completed_first_tile_with_placed_seam_and_separate_pen_lifts(self):
        data = source()
        with patch.dict(os.environ, {'PDF_MAX_OUTPUT_SEGMENTS': '1000'}):
            for gap, count in [(0, 5), (3, 6)]:
                with self.subTest(gap=gap), patch.object(
                        mixed, 'exact_native_regions', wraps=mixed.exact_native_regions) as regions:
                    out, meta = plot.convert_pdf_to_plt(
                        data, dict(columns=2, margin_mm=gap), merge_over_limit=True, independent_tool=True)
                    self.assertTrue(meta['merged_overlaps'])
                    self.assertEqual(out.count(b'PD'), count)
                    self.assertEqual(regions.call_count, 3)

    def test_fully_inside_paths_keep_original_interpolation_and_boundary_snap(self):
        p = fitz.Point
        box = fitz.Rect(0, 0, 100, 100)
        path = [p(99.99999991, 70), p(1e-12, 22), p(30, 30)]
        with patch.object(plot, 'clip_page_segment', wraps=plot.clip_page_segment) as slow:
            result = plot.clip_page_polyline(path, 100, 100, fitz, box)
            self.assertEqual(result[0][1].x, path[0].x + (path[1].x - path[0].x))
            self.assertEqual(slow.call_count, 0)
            path[0].x = -.003
            self.assertEqual(plot.clip_page_polyline(path, 100, 100, fitz, box)[0][0].x, 0)
            self.assertGreater(slow.call_count, 0)

    def test_thin_pen_cannot_hide_thick_fringe_with_same_centerline(self):
        with fitz.open() as doc:
            page = doc.new_page(width=150, height=150)
            ref = doc.get_new_xref()
            doc.update_object(ref, '<<>>')
            # 两条线的中心都在框外。只有后画的 6pt 粗线伸入原生裁区。
            doc.update_stream(ref, b'q 20 0 130 150 re W n 1 w 18.5 30 m 18.5 110 l S '
                              b'6 w 18.5 30 m 18.5 110 l S Q ' + b'40 50 m 40 60 l S ' * 1002)
            page.set_contents(ref)
            data = doc.tobytes()
        for mode in ['independent_tool', 'physical_vector_paths']:
            with self.subTest(mode=mode), patch.dict(os.environ, {'PDF_MAX_OUTPUT_SEGMENTS': '1000'}):
                out, layout = plot.convert_pdf_to_plt(
                    data, dict(units_per_inch=720), merge_over_limit=True, **{mode: True})
                self.assertTrue(layout['merged_overlaps'])
                self.assertEqual(out.count(b'PD208,300,208,1100;'), 1)
                self.assertEqual(out.count(b'PD'), 2)

    def test_replay_is_optional_and_exhaustion_keeps_bytes_and_layout(self):
        data = source()
        with patch.dict(os.environ, {'PDF_MAX_OUTPUT_SEGMENTS': '1000'}):
            for angle in [0, 90, 180, 270]:
                def convert():
                    return plot.convert_pdf_to_plt(
                        data, dict(columns=2, output_rotation=angle, page_slots=[1, 0]),
                        merge_over_limit=True, independent_tool=True)
                expected = convert()
                for capacity in (0, 99, 23000):
                    with self.subTest(angle=angle, capacity=capacity), patch(
                            'app.services.pdf_vector_replay._MAX_BYTES', capacity):
                        self.assertEqual(convert(), expected)

    def test_edge_index_keeps_last_bit_but_collapses_signed_zero(self):
        from math import nextafter
        seen = set()
        a, b = (0., 0.), (1., 2.)
        edges = list(plot.unique_visible_runs(
            [a, b, (-0., 0.), (nextafter(1., 2.), 2.)], seen, lambda p: p))
        self.assertEqual(len(edges), 2)
        self.assertEqual(len(seen), 2)
        self.assertTrue(all(isinstance(edge, bytes) and len(edge) == 32 for edge in seen))

    def test_same_boundary_uses_one_grid_coordinate_only_at_exact_seam(self):
        with fitz.open() as doc:
            for i in range(7):
                page = doc.new_page(width=110, height=150)
                if i == 0:
                    pen = page.new_shape()
                    for n in range(1, 996):
                        pen.draw_line((10, n / 10), (20, n / 10))
                    pen.finish(closePath=False)
                    pen.commit()
                elif i < 5:
                    page.draw_line((10, 50), (20, 50))
                else:
                    x = 110 if i == 5 else 0
                    page.draw_line((x, 40), (x, 70))
            data = doc.tobytes()
        with patch.dict(os.environ, {'PDF_MAX_OUTPUT_SEGMENTS': '1000'}):
            for capacity in (0, 8_000_000):
                with self.subTest(capacity=capacity), patch(
                        'app.services.pdf_vector_replay._MAX_BYTES', capacity):
                    out, _ = plot.convert_pdf_to_plt(
                        data, dict(columns=7), independent_tool=True, merge_over_limit=True)
                    self.assertEqual(out.count(b'PD'), 1000)
                    with self.assertRaises(plot.GeneratedPltCapacityLimit):
                        plot.convert_pdf_to_plt(data, dict(columns=7, margin_mm=.1),
                                                independent_tool=True, merge_over_limit=True)

    def test_flat_cubics_with_visible_pen_width_but_invisible_center(self):
        from test_pdf_paint_visibility import _pdf, _LINE
        for y, expected in [(28, 2), (28.5, 2), (24, 1)]:
            center = min(28, y)
            curve = f'55 {center} m 70 {y} 90 {y} 105 {center} c S Q'.encode()
            out, _ = plot.convert_pdf_to_plt(
                _pdf(_LINE + b'q 40 30 80 40 re W n 8 w ' + curve),
                dict(units_per_inch=720), independent_tool=True, merge_over_limit=True)
            self.assertEqual(out.count(b'PD'), expected)
            if expected == 2:
                self.assertIn(b'PU550,310;PD550,310,1050,310;', out)

    def test_clipped_curve_uses_normal_pen_scale_and_preserves_subdivisions(self):
        from test_pdf_paint_visibility import _pdf, _LINE
        for sx, sy, y, visible in [(4, 1, 28.5, False), (1, 4, 27, True), (1, 4, 26, False)]:
            for angle in [0, 90, 180, 270]:
                with self.subTest(sx=sx, sy=sy, y=y, angle=angle):
                    curve = (f'{sx} 0 0 {sy} 0 0 cm 2 w {55/sx} {y/sy} m '
                             f'{70/sx} {y/sy} {90/sx} {y/sy} {105/sx} {y/sy} c S Q').encode()
                    out, _ = plot.convert_pdf_to_plt(
                        _pdf(_LINE + b'q 40 30 80 40 re W n ' + curve, angle),
                        independent_tool=True, merge_over_limit=True)
                    self.assertEqual(out.count(b'PD'), 1 + visible)
        options = dict(units_per_inch=720)
        prefix = _LINE + b'q 40 30 80 40 re W n 8 w 55 28 m '
        for suffix in (b'62 28 72 28 80 28 c 88 28 98 28 105 28 c', b'70 28 90 28 105 28 c 175 100 m 180 110 l'):
            out, _ = plot.convert_pdf_to_plt(_pdf(prefix + suffix + b' S Q'), options, independent_tool=True)
            self.assertIn(b'PU550,310;', out)
            self.assertIn(b'1050,310;', out)

    def test_sheared_butt_ends_and_retraced_compound_do_not_add_pen_runs(self):
        from test_pdf_paint_visibility import _pdf, _LINE
        for stroke, count in [
            (b'1 0 1 1 -24 0 cm 16 w 115 24 m 116 24 118 24 119 24 c S', 1),
            (b'8 w 55 28 m 70 28 95 28 105 28 c 55 28 m 105 28 l S', 3),
        ]:
            with self.subTest(stroke=stroke):
                output, _ = plot.convert_pdf_to_plt(
                    _pdf(_LINE + b'q 40 30 80 40 re W n ' + stroke + b' Q'), independent_tool=True)
                self.assertEqual(output.count(b'PD'), count)

    def test_transformed_straight_and_fill_stroke_curve_use_real_pen(self):
        from test_pdf_paint_visibility import _pdf, _LINE
        for stroke, count in [
            (b'4 0 0 1 0 0 cm 2 w 13.75 28.5 m 26.25 28.5 l S', 1),
            (b'1 0 0 4 0 0 cm 2 w 55 6.75 m 105 6.75 l S', 2),
            (b'8 w 55 28 m 70 28 90 28 105 28 c B', 2),
            (b'8 w 55 28 m 70 28 90 28 105 28.125 c S', 2),
            (b'8 w 55 28 m 70 29 90 29 105 28 c S', 2),
        ]:
            with self.subTest(stroke=stroke):
                output, _ = plot.convert_pdf_to_plt(_pdf(_LINE + b'q 40 30 80 40 re W n ' + stroke + b' Q'),
                                                      independent_tool=True)
                self.assertEqual(output.count(b'PD'), count)

    def test_almost_parallel_and_dashed_cubic_restore_only_visible_dash_runs(self):
        from test_pdf_paint_visibility import _pdf, _LINE
        clip = _LINE + b'q 40 30 80 40 re W n 8 w '
        opts = dict(units_per_inch=720)
        for op in (b'55 28 m 70 28 90 28 105 28.5 c', b'55 28 m 70 28 90 28 105 28 c'):
            out, _ = plot.convert_pdf_to_plt(_pdf(clip + op + b' S Q'), opts, independent_tool=True)
            self.assertEqual(out.count(b'PD'), 2)
        dashed = b'[10 5] 0 d 55 28 m 70 28 90 28 105 28 c S Q'
        out, _ = plot.convert_pdf_to_plt(_pdf(clip + dashed), opts, independent_tool=True)
        self.assertEqual(out.count(b'PD'), 5)
        for left, right in ((550, 650), (700, 800), (850, 950), (1000, 1050)):
            self.assertIn(f'PD{left},310,{right},310;'.encode(), out)
        invisible = dashed.replace(b' 28 ', b' 26 ')
        out, _ = plot.convert_pdf_to_plt(_pdf(clip + invisible), opts, independent_tool=True)
        self.assertEqual(out.count(b'PD'), 1)

    def test_rectangular_clip_keeps_draw_order_when_curve_needs_no_fringe(self):
        from test_pdf_paint_visibility import _pdf
        from app.services import pdf_path_boundaries as bounds
        sample = _pdf(b'q 40 30 80 40 re W n 8 w 55 28 m 105 28 l '
                      b'60 40 m 62 41 65 45 70 50 c S Q')
        with patch.object(bounds, '_needs_pen_axes', return_value=False):
            reference = plot.convert_pdf_to_plt(sample, independent_tool=True)
        self.assertEqual(plot.convert_pdf_to_plt(sample, independent_tool=True), reference)

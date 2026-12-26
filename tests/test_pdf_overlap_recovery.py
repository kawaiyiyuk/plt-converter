import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import pymupdf

from app.services.pdf_to_plt import convert_pdf_to_plt, extract_layout_pages
from app.services.plt_conversion_parser import parse_conversion_plt as parse_plt
from app.tasks import _execute


OUTPUT_LIMITS = {
    'PDF_MAX_OUTPUT_SEGMENTS': '1000',
    'PLT_MAX_PATHS': '100000',
    'PLT_MAX_POINTS': '500000',
    'PLT_MAX_COMMANDS': '250000',
}
CAPACITY_CASES = (
    ('PLT_MAX_PATHS', '100', 'PLT 路径过多'),
    ('PLT_MAX_POINTS', '1000', 'PLT 坐标点过多'),
    ('PLT_MAX_COMMANDS', '1000', 'PLT 命令数量过多'),
)


def drawing_page(document, lines):
    page = document.new_page(width=120, height=120)
    shape = page.new_shape()
    for start, end in lines:
        shape.draw_line(start, end)
    shape.finish(closePath=False)
    shape.commit()


class PdfOverlapRecoveryTest(unittest.TestCase):
    def convert_job(self, source, options):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'pattern.pdf'
            path.write_bytes(source)
            record = dict(job_id='overlap', job_type='pdf_to_plt', input_path=str(path),
                          filename=path.name, options=options)
            with patch('app.tasks._update_job_progress'):
                result = _execute(record, None)
            return Path(result['result_path']).read_bytes(), result['layout']

    def test_only_over_limit_merges_both_directions_without_joining_unrelated_lines(self):
        with pymupdf.open() as document:
            a, b, c = (10, 10), (20, 20), (40, 40)
            nearby = ((10, 10.1), (20, 20.1))
            other = ((80, 10), (90, 5))
            drawing_page(document, [(a, b), (b, a)] * 350 + [nearby, other])
            drawing_page(document, [(a, b), (b, c)] * 350)
            source = document.tobytes()
        options = dict(rows=1, columns=2, units_per_inch=720)
        with patch.dict(os.environ, {'PDF_MAX_OUTPUT_SEGMENTS': '2000'}):
            normal, layout = self.convert_job(source, options)
            self.assertNotIn('merged_overlaps', layout)
            self.assertEqual(normal, convert_pdf_to_plt(source, options)[0])
            self.assertGreater(normal.count(b'200,1000'), 100)
        with patch.dict(os.environ, {'PDF_MAX_OUTPUT_SEGMENTS': '1000'}):
            merged, layout = self.convert_job(source, options)
            self.assertIs(layout['merged_overlaps'], True)
            self.assertIn(b'PD100,1100,200,1000;', merged)
            self.assertIn(b'PD100,1099,200,999;', merged)
            self.assertIn(b'PD800,1100,900,1150;', merged)
            self.assertIn(b'PD1300,1100,1400,1000,1600,800;', merged)
            self.assertEqual(merged.count(b'PD'), 4)

    def test_placed_edges_merge_across_seams_and_respect_page_spacing(self):
        with pymupdf.open() as document:
            drawing_page(document, [((120, 40), (120, 70))] * 600)
            drawing_page(document, [((0, 70), (0, 40))] * 600)
            source = document.tobytes()
        with patch.dict(os.environ, {'PDF_MAX_OUTPUT_SEGMENTS': '1000'}):
            for gap, expected in [(0, 1), (3, 2)]:
                with self.subTest(gap=gap):
                    plt, _ = self.convert_job(source, dict(rows=1, columns=2, margin_mm=gap))
                    self.assertEqual(plt.count(b'PD'), expected)

    def test_curves_in_opposite_directions_and_separate_native_clips(self):
        with pymupdf.open() as document:
            page = document.new_page(width=100, height=100)
            stream = document.get_new_xref()
            document.update_object(stream, '<<>>')
            forward = b'10 50 m 15 75 85 25 90 50 c S\n'
            backward = b'90 50 m 85 25 15 75 10 50 c S\n'
            # Different clips expose disjoint sections of the same source curve.
            content = b''.join(b'q ' + clip + b' re W n\n' + (forward + backward) * 100 + b'Q\n'
                               for clip in (b'0 0 35 100', b'65 0 35 100'))
            document.update_stream(stream, content)
            page.set_contents(stream)
            source = document.tobytes()
        options = dict(preserve_outer_edges=True)
        with patch.dict(os.environ, {'PDF_MAX_OUTPUT_SEGMENTS': '9000'}):
            original, _ = self.convert_job(source, options)
        with patch.dict(os.environ, {'PDF_MAX_OUTPUT_SEGMENTS': '1000'}):
            merged, layout = self.convert_job(source, options)
            self.assertTrue(layout['merged_overlaps'])

        def ink(plt):
            edges = set()
            for path in parse_plt(plt)['shapes']:
                points = [(p['x'], p['y']) for p in path['points']]
                edges.update(tuple(sorted((a, b))) for a, b in zip(points, points[1:]) if a != b)
            return edges

        self.assertEqual(ink(original), ink(merged))
        self.assertEqual(merged.count(b'PD'), 2)

    def test_distinct_geometry_still_hits_the_limit(self):
        with pymupdf.open() as document:
            drawing_page(document, [((1, i / 10), (80, i / 10)) for i in range(1001)])
            source = document.tobytes()
        with patch.dict(os.environ, {'PDF_MAX_OUTPUT_SEGMENTS': '1000'}):
            with self.assertRaisesRegex(ValueError, '线条数量'):
                self.convert_job(source, {})

    def test_path_point_and_command_limits_recover_only_when_enabled(self):
        a, b = (10, 10), (20, 20)
        nearby = ((10, 10.1), (20, 20.1))
        partial = ((15, 15), (40, 40))
        with pymupdf.open() as document:
            drawing_page(document, [(a, b)] * 510 + [(b, a), nearby, partial])
            source = document.tobytes()

        options = {'units_per_inch': 720}
        for limit, threshold, message in CAPACITY_CASES:
            with self.subTest(limit=limit), patch.dict(os.environ, {**OUTPUT_LIMITS, limit: threshold}), \
                    patch('app.services.pdf_to_plt.extract_layout_pages', wraps=extract_layout_pages) as extract:
                with self.assertRaisesRegex(ValueError, message):
                    convert_pdf_to_plt(source, options)
                self.assertEqual(extract.call_count, 1)
                extract.reset_mock()

                plt, layout = self.convert_job(source, options)
                self.assertEqual(extract.call_count, 2)
                self.assertIs(layout['merged_overlaps'], True)
                expected = (
                    b'IN;WU0;SP1;PW1;PU100,1100;PD100,1100,200,1000;'
                    b'PU100,1099;PD100,1099,200,999;PU150,1050;PD150,1050,400,800;PU;SP0;'
                )
                self.assertEqual(plt, expected)
                self.assertEqual(len(parse_plt(plt, 720)['shapes']), 3)
                self.assertEqual((layout['width_mm'], layout['height_mm']), (42.33, 42.33))

    def test_distinct_geometry_still_hits_each_plt_capacity_after_one_retry(self):
        with pymupdf.open() as document:
            drawing_page(document, [((10, i / 5 + 1), (80, i / 5 + 1)) for i in range(510)])
            source = document.tobytes()

        for limit, threshold, message in CAPACITY_CASES:
            with self.subTest(limit=limit), patch.dict(os.environ, {**OUTPUT_LIMITS, limit: threshold}), \
                    patch('app.services.pdf_to_plt.extract_layout_pages', wraps=extract_layout_pages) as extract:
                with self.assertRaisesRegex(ValueError, f'合并完全重合的线段后.*{message}'):
                    self.convert_job(source, {})
                self.assertEqual(extract.call_count, 2)

    def test_exceeding_physical_dimensions_does_not_trigger_recovery(self):
        with pymupdf.open() as document:
            page = document.new_page(width=400, height=120)
            page.draw_line((10, 10), (350, 10))
            source = document.tobytes()

        with patch.dict(os.environ, {**OUTPUT_LIMITS, 'PLT_MAX_DIMENSION_MM': '100'}), \
                patch('app.services.pdf_to_plt.extract_layout_pages', wraps=extract_layout_pages) as extract:
            with self.assertRaisesRegex(ValueError, 'PLT 尺寸过大'):
                self.convert_job(source, {})
            self.assertEqual(extract.call_count, 1)

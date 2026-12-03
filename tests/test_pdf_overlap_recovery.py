import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import pymupdf

from app.services.plt_parser import parse_plt
from app.tasks import _execute
from app.services.pdf_to_plt import convert_pdf_to_plt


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

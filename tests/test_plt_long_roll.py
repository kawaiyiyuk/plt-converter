import os
import tempfile
import unittest
from collections import Counter
from pathlib import Path
from unittest.mock import patch

import fakeredis
import pymupdf

from app.job_queue import load_job, submit_job
from app.services.pdf_metadata import decode_pdf_layout_metadata
from app.services.plt_metadata import inspect_plt
from app.tasks import execute_job
import test_conversion_inputs as fixtures
from test_direct_plt_tiles import MARGIN, PT_TO_MM, ink, segment
from test_job_queue import MemoryLock


DASH_LIMIT_CASES = (
    (b'IN;LT2,10;PU0,0;PD400001,400;', True, '最长边略超过 10 米上限'),
    (b'IN;LT2,10;PU0,0;PD416000,400;', True, '最长边约 10.4 米，超过 10 米上限'),
    (b'IN;IP0,0,420000,400;LT2,10;PU0,0;PD416000,400;', False,
     '最长边约 10.4 米，超过 10 米上限'),
    (b'IN;LT2,1050,1;PU0,0;PD416000,400;', False, '最长边约 10.4 米，超过 10 米上限'),
)
SC_BOUNDARY_SOURCE = b'IN;IP0,0,400000,400;SC0,48,0,1;PU100,0;PD148,1;'
WINDOWED_DASH_SOURCE = (b'IN;IP0,0,420000,400;LT2,10;IW0,0,120000,1000;'
                        b'PU0,0;PD416000,400;IW;PU600000,0;SP0;PD800000,0;')


def rectangle_source(width, height):
    """生成长卷矩形和不等长标记，覆盖跨页及原点平移。"""
    def native(x, y):
        return f'{round((x + 17.5) * 40)},{round((-y - 8.25) * 40)}'

    def stroke(points):
        start, *rest = [native(x, y) for x, y in points]
        return f'PU{start};PD{",".join(rest)};'

    return ('IN;SP1;' + stroke([(0, 0), (width, 0), (width, height),
                                (0, height), (0, 0)])
            + stroke([(30, 30), (130, 30), (130, 105)])).encode('ascii')


class PltLongRollTest(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {
            'PLT_TEMP_FOLDER': folder, 'PLT_MAX_DIMENSION_MM': '10000',
            'PLT_MAX_OUTPUT_PAGES': '80', 'PLT_RATE_LIMIT_PER_MINUTE': '120',
            'PLT_QUEUE_MAX_PENDING': '40',
        }))
        self.redis = fakeredis.FakeRedis()
        self.redis.lock = lambda *args, **kwargs: MemoryLock()
        self.enterContext(patch('app.tasks.redis_connection', return_value=self.redis))

    def convert(self, source, **options):
        job_id = self.submit(source, **options)
        result = execute_job(job_id)
        self.assertEqual(load_job(job_id, self.redis)['status'], 'done')
        return Path(result['result_path']).read_bytes(), result['layout']

    def submit(self, source, **options):
        record = submit_job('plt_to_pdf', source, 'synthetic-roll.plt', options,
                            'local-worker-test', connection=self.redis)
        return record['job_id']

    def assert_tile_ink(self, pdf, slots, columns, rows, paper, width, height):
        pitch_x, pitch_y = (side - 2 * MARGIN for side in paper)
        self.assertEqual(len(pdf), len(slots))
        for page, slot in zip(pdf, slots, strict=True):
            self.assertAlmostEqual(page.rect.width * PT_TO_MM, paper[0], delta=.001)
            self.assertAlmostEqual(page.rect.height * PT_TO_MM, paper[1], delta=.001)
            row, column = divmod(slot, columns)
            x0, y0 = column * pitch_x, row * pitch_y
            x1, y1 = min(x0 + pitch_x, width), min(y0 + pitch_y, height)
            expected = Counter()
            if row == 0:
                expected[segment((x0, 0), (x1, 0))] += 1
            if row == rows - 1:
                expected[segment((x0, height), (x1, height))] += 1
            if column == 0:
                expected[segment((0, y0), (0, y1))] += 1
            if column == columns - 1:
                expected[segment((width, y0), (width, y1))] += 1
            if slot == 0:
                expected.update((segment((30, 30), (130, 30)), segment((130, 30), (130, 105))))
            self.assertEqual(ink(page, (x0, y0)), expected, f'原图页 {slot}')

    def test_worker_outputs_long_rolls_at_actual_scale_and_keeps_global_slots(self):
        height = 1460.1
        column_counts = (53, 37, 25, 18, 13)
        for width in (9998.725, 10000):
            source = rectangle_source(width, height)
            papers = (('A4', (210, 297), 6), ('A3', (297, 420), 4), ('A2', (420, 594), 3),
                      ('A1', (594, 841), 2), ('A0', (841, 1189), 2))
            for (name, paper, rows), columns in zip(papers, column_counts, strict=True):
                count = columns * rows
                for first in range(0, count, 80):
                    with self.subTest(width=width, paper=name, first=first):
                        slots = list(range(first, min(first + 80, count)))
                        options = {'enabled_pages': slots} if count > 80 else {}
                        content, layout = self.convert(
                            source, paper_size=name, preview_columns=columns, preview_rows=rows,
                            **options,
                        )
                        self.assertEqual((layout['columns'], layout['rows']), (columns, rows))
                        self.assertEqual(layout['page_count'], len(slots))
                        self.assertEqual(bool(layout.get('roundtrip_unavailable')), max(columns, rows) > 24)
                        with pymupdf.open('pdf', content) as pdf:
                            self.assertEqual(decode_pdf_layout_metadata(pdf.metadata['subject']),
                                             layout.get('embedded_layout'))
                            self.assert_tile_ink(pdf, slots, columns, rows, paper, width, height)

    def test_worker_preserves_page_limit_and_preview_validation(self):
        source = rectangle_source(9998.725, 1460.1)
        for message, options in (
            ('最多 80 页', {}),
            ('最多 80 页', {'enabled_pages': list(range(81))}),
            ('预览与实际分页不一致', {'preview_columns': 54, 'preview_rows': 6, 'enabled_pages': [0]}),
            ('选中的页码超出预览范围', {'preview_columns': 53, 'preview_rows': 6, 'enabled_pages': [318]}),
        ):
            with self.subTest(message=message, options=options):
                job_id = self.submit(source, **options)
                with self.assertRaisesRegex(ValueError, message):
                    execute_job(job_id)
                record = load_job(job_id, self.redis)
                self.assertEqual(record['status'], 'failed')
                self.assertIsNone(record.get('result_path'))

    def test_worker_rejects_over_limit_before_rendering_even_with_selected_pages(self):
        cases = (
            (rectangle_source(10498.725, 1460.1), '最长边约 10.499 米，超过 10 米上限'),
            (rectangle_source(1460.1, 11577.9), '最长边约 11.578 米，超过 10 米上限'),
            (b'IN;IP0,0,400000.001,1000;SC0,1,0,1;PU0,0;PD1,1;',
             '最长边略超过 10 米上限'),
        )
        for source, message in cases:
            for options in ({}, {'single_page_output': True}, {'enabled_pages': [0]}):
                with self.subTest(message=message, options=options):
                    job_id = self.submit(source, **options)
                    with patch('app.tasks.render_pdf') as render:
                        with self.assertRaisesRegex(ValueError, message):
                            execute_job(job_id)
                        render.assert_not_called()
                    record = load_job(job_id, self.redis)
                    self.assertEqual(record['status'], 'failed')
                    self.assertIn('拆成较小的图纸后重新导出', record['error'])
                    self.assertNotIn('分页', record['error'])
                    self.assertIsNone(record.get('result_path'))

    def test_worker_rejects_dashed_strokes_that_exceed_limit_including_gaps(self):
        for source, estimate, reason in DASH_LIMIT_CASES:
            with self.subTest(source=source):
                job_id = self.submit(source, enabled_pages=[0], allow_dash_estimate=estimate)
                with self.assertRaisesRegex(ValueError, reason):
                    execute_job(job_id)
                self.assertEqual(load_job(job_id, self.redis)['status'], 'failed')

    def test_worker_scaled_exact_limit_is_printable_and_has_roundtrip_metadata(self):
        content, layout = self.convert(SC_BOUNDARY_SOURCE, paper_size='A0')
        self.assertNotIn('roundtrip_unavailable', layout)
        self.assertEqual(layout['embedded_layout']['drawing_width_mm'], 10000.0)
        with pymupdf.open('pdf', content) as pdf:
            self.assertEqual(decode_pdf_layout_metadata(pdf.metadata['subject']), layout['embedded_layout'])

    def test_long_roll_keeps_point_and_path_budgets(self):
        with patch.dict(os.environ, {'PLT_MAX_POINTS': '1000', 'PLT_MAX_PATHS': '100'}):
            points = ','.join(f'{420000 + i},{i % 2}' for i in range(1000))
            paths = b'PU0,0;PD420000,10;' + b'PU0,0;PD10,10;' * 100
            for extra, message in ((f'PD{points};'.encode('ascii'), '坐标点过多'),
                                   (paths, '路径过多')):
                with self.subTest(message=message), self.assertRaisesRegex(ValueError, message):
                    execute_job(self.submit(b'IN;' + extra, enabled_pages=[0]))

    def test_roundtrip_keeps_existing_configured_dimension_limit(self):
        source = rectangle_source(10498.725, 1460.1)
        with patch.dict(os.environ, {'PLT_MAX_DIMENSION_MM': '12000'}):
            content, layout = self.convert(source, paper_size='A0')
            with pymupdf.open('pdf', content) as pdf:
                self.assertEqual(decode_pdf_layout_metadata(pdf.metadata['subject']), layout['embedded_layout'])
        self.assertNotIn('roundtrip_unavailable', layout)
        self.assertAlmostEqual(layout['embedded_layout']['drawing_width_mm'], 10498.725)


class PltLimitAdmissionTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {
            'PLT_MAX_DIMENSION_MM': '10000', 'PLT_MAX_COMMANDS': '250000',
        }))
        self.request = fixtures.InputContractTests()
        self.addCleanup(self.request.doCleanups)
        self.request.setUp()

    def test_every_upload_mode_rejects_over_limit_before_authorization(self):
        cases = (
            (rectangle_source(10498.725, 1460.1), '最长边约 10.499 米，超过 10 米上限'),
            (rectangle_source(1460.1, 11577.9), '最长边约 11.578 米，超过 10 米上限'),
            (b'IN;IP0,0,400000.001,1000;SC0,1,0,1;PU0,0;PD1,1;',
             '最长边略超过 10 米上限'),
        )
        self.assertEqual(inspect_plt(cases[-1][0])['width_mm'], 10000)
        entries = (
            ('plt/preview', {}),
            ('plt/jobs', {}),
            ('plt/jobs', {'single_page_output': 'true'}),
            ('plt/jobs', {'enabled_pages': '[0]'}),
        )
        submit = self.enterContext(patch('app.routes.submit_job', wraps=submit_job))
        for source, reason in cases:
            for route, options in entries:
                for transport, original in (('roll.plt', None), ('wx.tmp', 'roll.plt')):
                    with self.subTest(reason=reason, route=route, options=options, transport=transport):
                        response = self.request.post(route, source, transport, original, **options)
                        self.assertEqual(response.status_code, 422, response.json)
                        message = response.json['error']
                        self.assertIn(reason, message)
                        self.assertIn('核对图纸尺寸和导出单位', message)
                        self.assertIn('拆成较小的图纸后重新导出', message)
                        self.assertNotIn('分页', message)
        self.request.authorize.assert_not_called()
        self.request.complete.assert_not_called()
        submit.assert_not_called()

    def test_exact_limit_at_both_unit_scales_can_preview_and_convert(self):
        for units, source in (
            (1016, b'IN;PU10,20;PD310,400020;'),
            (2032, b'IN;PU10,20;PD800010,80;'),
        ):
            with self.subTest(units=units):
                settings = {'name': 'roll.plt', 'units_per_inch': str(units)}
                preview = self.request.post('plt/preview', source, **settings)
                self.assertEqual(preview.status_code, 200, preview.json)
                metadata = preview.json['metadata']
                self.assertEqual(max(metadata['width_mm'], metadata['height_mm']), 10000)
                job = self.request.post('plt/jobs', source, enabled_pages='[0]', **settings)
                self.assertEqual(job.status_code, 200, job.json)
                result = execute_job(job.json['job_id'])
                self.assertEqual(result['layout']['page_count'], 1)
        self.assertEqual(self.request.authorize.call_count, 2)

    def test_dashed_strokes_that_exceed_limit_are_rejected_before_admission(self):
        for source, estimate, reason in DASH_LIMIT_CASES:
            with self.subTest(source=source):
                self.assertLess(inspect_plt(source, allow_dash_estimate=estimate)['width_mm'], 10000)
                for route in ('plt/preview', 'plt/jobs'):
                    result = self.request.post(route, source, name='plot.plt', enabled_pages='[0]',
                                               allow_dash_estimate=str(estimate).lower())
                    self.assertEqual(result.status_code, 422, result.json)
                    self.assertIn(reason, result.json['error'])
        self.request.authorize.assert_not_called()

    def test_window_limits_dashes_and_pen_up_or_pen_zero_moves_do_not_count(self):
        source = WINDOWED_DASH_SOURCE
        preview = self.request.post('plt/preview', source, name='plot.plt')
        self.assertEqual(preview.status_code, 200, preview.json)
        self.assertEqual(preview.json['metadata'], inspect_plt(source))
        self.assertEqual(preview.json['metadata']['width_mm'], 2625)
        job = self.request.post('plt/jobs', source, name='plot.plt', paper_size='A0')
        self.assertEqual(job.status_code, 200, job.json)
        result = execute_job(job.json['job_id'])
        self.assertAlmostEqual(result['layout']['drawing_width_mm'], 2625, delta=0.001)

    def test_scaled_exact_limit_can_preview_and_queue(self):
        source = SC_BOUNDARY_SOURCE
        preview = self.request.post('plt/preview', source, name='plot.plt')
        self.assertEqual(preview.status_code, 200, preview.json)
        self.assertEqual(preview.json['metadata']['width_mm'], 10000)
        job = self.request.post('plt/jobs', source, name='plot.plt', paper_size='A0')
        self.assertEqual(job.status_code, 200, job.json)

    def test_excess_commands_report_the_limit_for_both_names_before_authorization(self):
        source = b'IN;PU0,0;PD10,10;' + b'SP1;' * 1_190_000
        submit = self.enterContext(patch('app.routes.submit_job', wraps=submit_job))
        for route in ('plt/preview', 'plt/jobs'):
            for transport, original in (('roll.plt', None), ('wx.tmp', 'roll.plt')):
                with self.subTest(route=route, transport=transport):
                    response = self.request.post(route, source, transport, original)
                    self.assertEqual(response.status_code, 422, response.json)
                    message = response.json['error']
                    self.assertIn('PLT 命令数量过多，最多支持 250000 条', message)
                    self.assertIn('检查是否有重复图形，或拆分后重新导出', message)
        self.request.authorize.assert_not_called()
        self.request.complete.assert_not_called()
        submit.assert_not_called()

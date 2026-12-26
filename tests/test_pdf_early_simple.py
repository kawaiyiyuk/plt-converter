import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import fakeredis
import pymupdf as fitz
from app import create_app
from app.job_queue import load_job, update_job, enqueue_pdf_layout_suggestion
from app.tasks import execute_job


class LocalLock:
    def acquire(self, blocking=True):
        return True

    def release(self):
        pass


class EarlySimpleTest(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {'PLT_TEMP_FOLDER': folder}))
        self.redis = fakeredis.FakeRedis()
        self.redis.lock = lambda *a, **k: LocalLock()
        for target in ('app.routes', 'app.tasks', 'app.job_queue'):
            self.enterContext(patch(target + '.redis_connection', return_value=self.redis))
        self.client = create_app().test_client()
        self.device = {'X-Client-Key': 'fixture-phone'}
        with fitz.open() as doc:
            page = doc.new_page()
            page.draw_line((20, 50), (80, 70))
            self.source = doc.tobytes()

    def preview(self, simple=True):
        data = {'file': (io.BytesIO(self.source), 'source.pdf'), 'selection_id': 'test-selection'}
        if simple:
            data['simple_mode'] = 'true'
        result = self.client.post('/api/v1/pdf/preview', data=data, headers=self.device)
        self.assertEqual(result.status_code, 200)
        job_id = result.json['job_id']
        execute_job(job_id)
        return job_id

    def test_early_mode_owns_preview_inputs_and_reuses_uploaded_bytes(self):
        job_id = self.preview()
        self.assertTrue(load_job(job_id, self.redis)['options'].get('simple_mode'))
        poll = self.client.get('/api/v1/pdf/preview/jobs/'+job_id, headers=self.device)
        self.assertIs(poll.json['supports_simple_layout'], True)
        with patch('app.routes.authorize_job', return_value={'user_id': 8, 'request_id': 'local'}), patch('app.routes.commit_conversion'):
            result = self.client.post('/api/v1/pdf/jobs', data={'preview_id': job_id,'simple_mode':'true','selection_id':'test-selection'}, headers=self.device)
        self.assertEqual(result.status_code, 200, result.data)
        record = load_job(result.json['job_id'], self.redis)
        self.assertEqual(Path(record['input_path']).read_bytes(), self.source)
        self.assertTrue(record['options']['simple_mode'])
        self.assertNotIn('preview_id', record['options'])

    def test_text_overflow_reuses_one_job_one_completion_and_identical_layout(self):
        from app.services.pdf_to_plt import convert_pdf_to_plt
        with fitz.open() as doc:
            for index in range(2):
                page = doc.new_page()
                page.draw_line((20, 10 + 10 * index), (120, 150))
                page.insert_text((30, 250), "PATTERN TEST SLEEVE 1234567890" * 2, fontsize=10)
            self.source = doc.tobytes()
        preview_id = self.preview()
        form = {'preview_id': preview_id, 'selection_id': 'test-selection', 'simple_mode': 'true', 'allow_plain_fallback': 'true',
                'rows': '1', 'columns': '2', 'page_slots': '[1,0]', 'enabled_pages': '[0,1]',
                'output_rotation': '90', 'crop_left_mm': '2'}
        with patch('app.routes.authorize_job', return_value={
                'user_id': 8, 'request_id': 'local', 'access_method': 'free'}) as auth, \
                patch('app.routes.commit_conversion') as reserve:
            response = self.client.post('/api/v1/pdf/jobs', data=form, headers=self.device)
        self.assertEqual(response.status_code, 200)
        job_id = response.json['job_id']
        auth.assert_called_once_with('pdf_to_plt')
        reserve.assert_called_once_with(8, 'local', job_id)
        options = load_job(job_id, self.redis)['options']
        with patch.dict(os.environ, {'PDF_MAX_OUTPUT_SEGMENTS': '1000'}), \
                patch('app.tasks.commit_conversion') as completed:
            with self.assertRaisesRegex(ValueError, '线条数量'):
                convert_pdf_to_plt(self.source, dict(options, allow_plain_fallback=False), merge_over_limit=True)
            execute_job(job_id)
            completed.assert_called_once_with(8, 'local', job_id, completed=True)
        record = load_job(job_id, self.redis)
        self.assertEqual(record['status'], 'done')
        layout = record['result']['layout']
        self.assertEqual(layout['plain_fallback'], 'text_capacity')
        self.assertNotIn('simplification', layout)
        expected, _ = convert_pdf_to_plt(self.source, dict(options, simple_mode=False))
        self.assertEqual(Path(record['result_path']).read_bytes(), expected)

    def test_plain_retry_only_for_text_capacity(self):
        from app.services.pdf_plot_text import TextOutlineLimit
        from app.services.pdf_to_plt import convert_pdf_to_plt, extract_layout_pages
        options = dict(simple_mode=True, allow_plain_fallback=True)
        with patch('app.services.pdf_plot_text.text_outline_page', side_effect=TextOutlineLimit('limit')):
            data, layout = convert_pdf_to_plt(self.source, options, merge_over_limit=True)
            self.assertEqual(layout['plain_fallback'], 'text_capacity')
            self.assertEqual(data, convert_pdf_to_plt(self.source)[0])
        with patch('app.services.pdf_plot_text.text_outline_page', side_effect=ValueError('invalid')):
            with self.assertRaisesRegex(ValueError, 'invalid'):
                convert_pdf_to_plt(self.source, options, merge_over_limit=True)
        with fitz.open() as doc:
            page = doc.new_page()
            shape = page.new_shape()
            for i in range(1001):
                shape.draw_line((10, i / 2), (120, i / 2))
            shape.finish(closePath=False)
            shape.commit()
            source = doc.tobytes()
        with patch.dict(os.environ, {'PDF_MAX_OUTPUT_SEGMENTS': '1000'}), \
                patch('app.services.pdf_to_plt.extract_layout_pages', wraps=extract_layout_pages) as extract:
            with self.assertRaisesRegex(ValueError, '线条数量'):
                convert_pdf_to_plt(source, options, merge_over_limit=True)
            self.assertEqual(extract.call_count, 2)

    def test_other_clients_and_expired_previews_cannot_be_reused(self):
        job_id = self.preview()
        with patch('app.routes.authorize_job') as authorize:
            for preview_id,client in ((job_id,'different'),('0'*32,'fixture-phone')):
                result = self.client.post('/api/v1/pdf/jobs',data={'simple_mode':'true','preview_id':preview_id},
                                          headers={'X-Client-Key':client})
                self.assertEqual(result.json.get('code'), 'preview_source_unavailable')
                self.assertIn(result.status_code,(403,404,410))
            authorize.assert_not_called()

    def test_changing_layout_mode_invalidates_analysis_and_disallows_old_attempt(self):
        job_id = self.preview(False)
        normal = enqueue_pdf_layout_suggestion(job_id, 'fixture-phone', connection=self.redis)
        old = normal['result']['layout_suggestion_attempt']
        update_job(job_id, self.redis, result={**normal['result'], 'layout_suggestion_status':'done',
                                               'layout_suggestion': {'marker':'old'}})
        simple = enqueue_pdf_layout_suggestion(job_id,'fixture-phone',connection=self.redis,simple_mode=True)
        current = simple['result']
        self.assertGreater(current['layout_suggestion_attempt'],old)
        self.assertTrue(current['layout_suggestion_simple_mode'])
        self.assertNotIn('layout_suggestion',current)

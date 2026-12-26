"""Exercise the actual multipart and cached source boundaries without network access."""
import io
import os
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import fakeredis
import pymupdf
from werkzeug.test import EnvironBuilder

from app import create_app
from app.job_queue import load_job, update_job
from app.tasks import execute_job


MIB = 1024 * 1024
PDF_ENTRY_POINTS = ('pdf/preview', 'pdf/jobs')
LEGACY_ENTRY_POINTS = ('plt/preview', 'plt/jobs', 'pdf/repage/inspect', 'pdf/repage/jobs')


class LocalLock:
    def acquire(self, blocking=True):
        return True

    def release(self):
        pass


class PdfToPltUploadLimitTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {
            'PLT_TEMP_FOLDER': folder, 'PLT_MAX_UPLOAD_MB': '20',
            'PLT_UPLOAD_RATE_LIMIT_PER_MINUTE': '100',
            'PLT_UPLOAD_IP_RATE_LIMIT_PER_MINUTE': '100',
        }))
        os.environ.pop('PDF_TO_PLT_MAX_UPLOAD_MB', None)
        self.redis = fakeredis.FakeRedis()
        self.redis.lock = lambda *args, **kwargs: LocalLock()
        for module in ('app.routes', 'app.tasks', 'app.job_queue'):
            self.enterContext(patch(module + '.redis_connection', return_value=self.redis))
        self.authorize = self.enterContext(patch('app.routes.authorize_job', side_effect=lambda kind: {
            'user_id': 8, 'request_id': kind + str(self.authorize.call_count), 'access_method': 'free',
        }))
        self.enterContext(patch('app.routes.commit_conversion'))
        self.client = create_app().test_client()
        with pymupdf.open() as document:
            page = document.new_page(width=250, height=350)
            page.draw_line((30, 50), (210, 60))
            self.pdf = document.tobytes()

    def pdf_of_size(self, size):
        # 在交叉引用表之后补空白，偏移和绘图对象保持有效。
        head, trailer = self.pdf.rsplit(b'\nstartxref\n', 1)
        return head + b' ' * (size - len(self.pdf)) + b'\nstartxref\n' + trailer

    def post(self, endpoint, source=None, **fields):
        if source is not None:
            filename = 'source.plt' if endpoint.startswith('plt/') else 'source.pdf'
            fields['file'] = (io.BytesIO(source), filename)
        if endpoint == 'pdf/repage/jobs':
            fields['paper_size'] = 'A4'
        with closing(EnvironBuilder('/api/v1/' + endpoint, method='POST', data=fields,
                                    headers={'X-Client-Key': 'upload-limit'})) as builder:
            request = builder.get_request()
            with request.environ['wsgi.input']:
                return self.client.open(request)

    def test_public_limit_has_an_independent_default(self):
        response = self.client.get('/api/v1/pdf/preview/limits')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json, {'max_upload_bytes': 40 * MIB})
        self.assertTrue(response.cache_control.no_store)
        self.authorize.assert_not_called()

    def test_exact_limit_accepts_real_multipart_and_preserves_source(self):
        source = self.pdf_of_size(40 * MIB)
        for endpoint in PDF_ENTRY_POINTS:
            with self.subTest(endpoint=endpoint):
                response = self.post(endpoint, source, selection_id='current')
                self.assertEqual(response.status_code, 200, response.json)
                record = load_job(response.json['job_id'], self.redis)
                self.assertEqual(Path(record['input_path']).read_bytes(), source)

    def test_one_byte_over_exact_limit_is_rejected_before_billing(self):
        source = self.pdf_of_size(40 * MIB + 1)
        for endpoint in PDF_ENTRY_POINTS:
            with self.subTest(endpoint=endpoint):
                response = self.post(endpoint, source)
                self.assertEqual(response.status_code, 413, response.json)
                self.assertEqual(response.json, {'error': '上传文件不能超过 40 MiB'})
        self.authorize.assert_not_called()

    def test_request_body_limits_include_multipart_allowance(self):
        for endpoint in PDF_ENTRY_POINTS + LEGACY_ENTRY_POINTS:
            scoped = endpoint in PDF_ENTRY_POINTS
            for within in (True, False):
                limit = (41 if scoped else 21) * MIB
                size = limit if within else limit + 1
                with self.subTest(endpoint=endpoint, content_length=size):
                    response = self.client.post(
                        '/api/v1/' + endpoint, content_type='multipart/form-data; boundary=example',
                        environ_overrides={'CONTENT_LENGTH': str(size)},
                    )
                    if within:
                        # 请求上限允许读取。空的测试流随后作为不完整表单返回 400。
                        self.assertEqual(response.status_code, 400, response.json)
                    else:
                        self.assertEqual(response.status_code, 413, response.json)
                        self.assertEqual(response.json, {
                            'error': '上传文件不能超过 40 MiB' if scoped else '上传文件不能超过 20MB',
                        })
        self.authorize.assert_not_called()

    def test_legacy_routes_keep_exact_limit_and_attachment_stays_unavailable(self):
        for endpoint in LEGACY_ENTRY_POINTS:
            if endpoint.startswith('plt/'):
                drawing = b'IN;SP1;PU10,10;PD100,100;PU;'
                source = drawing.rjust(20 * MIB, b' ')
            else:
                source = self.pdf_of_size(20 * MIB)
            with self.subTest(endpoint=endpoint):
                response = self.post(endpoint, source)
                self.assertEqual(response.status_code, 200, response.json)
                response = self.post(endpoint, source + b'\n')
                self.assertEqual(response.status_code, 413, response.json)
                self.assertEqual(response.json, {'error': '上传文件不能超过 20MB'})
        self.assertEqual(self.post('pdf/attachment/jobs', self.pdf_of_size(40 * MIB)).status_code, 410)
        self.assertEqual(self.authorize.call_count, 2)

    def test_completed_preview_reuse_checks_current_limit_before_billing(self):
        source = self.pdf_of_size(40 * MIB)
        response = self.post('pdf/preview', source, selection_id='current')
        self.assertEqual(response.status_code, 200, response.json)
        preview_id = response.json['job_id']
        execute_job(preview_id)
        self.assertEqual(load_job(preview_id, self.redis)['status'], 'done')

        with patch.dict(os.environ, {'PDF_TO_PLT_MAX_UPLOAD_MB': '39'}):
            self.client = create_app().test_client()
        response = self.post('pdf/jobs', preview_id=preview_id, selection_id='current')
        self.assertEqual(response.status_code, 413, response.json)
        self.assertEqual(response.json, {'error': '上传文件不能超过 39 MiB'})
        self.authorize.assert_not_called()

        self.client = create_app().test_client()
        response = self.post('pdf/jobs', preview_id=preview_id, selection_id='current')
        self.assertEqual(response.status_code, 200, response.json)
        record = load_job(response.json['job_id'], self.redis)
        self.assertEqual(Path(record['input_path']).read_bytes(), source)
        self.authorize.assert_called_once_with('pdf_to_plt')

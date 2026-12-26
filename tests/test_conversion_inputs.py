"""End-to-end checks at the conversion admission boundary, without external services."""
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import fakeredis
import pymupdf

from app import create_app
from app.job_queue import load_job, store_source_upload
from app.tasks import execute_job


class MemoryLock:
    def acquire(self, blocking=True):
        return True

    def release(self):
        pass


class InputContractTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {
            'PLT_TEMP_FOLDER': folder, 'PLT_RATE_LIMIT_PER_MINUTE': '120',
            'PLT_UPLOAD_RATE_LIMIT_PER_MINUTE': '120', 'PLT_UPLOAD_IP_RATE_LIMIT_PER_MINUTE': '120',
            'PLT_PREVIEW_RATE_LIMIT_PER_MINUTE': '120',
        }))
        self.redis = fakeredis.FakeRedis()
        self.redis.lock = lambda *args, **kwargs: MemoryLock()
        for module in ('app.routes', 'app.tasks', 'app.job_queue'):
            self.enterContext(patch(module + '.redis_connection', return_value=self.redis))
        self.authorize = self.enterContext(patch('app.routes.authorize_job', side_effect=lambda kind: {
            'user_id': 8, 'request_id': kind + str(self.authorize.call_count), 'access_method': 'free'}))
        self.enterContext(patch('app.routes.commit_conversion'))
        self.complete = self.enterContext(patch('app.tasks.commit_conversion'))
        self.client = create_app().test_client()
        with pymupdf.open() as doc:
            page = doc.new_page(width=250, height=350)
            page.draw_line((30, 50), (210, 60))
            self.pdf = doc.tobytes()
            self.png = page.get_pixmap().tobytes('png')
            self.jpg = page.get_pixmap().tobytes('jpg')
            self.locked = doc.tobytes(encryption=pymupdf.PDF_ENCRYPT_AES_256,
                                      owner_pw='fixture-owner', user_pw='fixture-user')

    def post(self, path, source=None, transport='wx.tmp', name='纸样(1).PDF', **fields):
        if source is not None:
            fields['file'] = (io.BytesIO(source), transport)
        if name is not None:
            fields['original_filename'] = name
        if path == 'pdf/repage/jobs':
            fields['paper_size'] = 'A4'
        return self.client.post('/api/v1/' + path, data=fields, headers={'X-Client-Key': 'phone'})

    def test_real_pdf_each_upload_entry_allows_temporary_name(self):
        for path in ('pdf/preview', 'pdf/repage/inspect', 'pdf/jobs', 'pdf/repage/jobs'):
            for transport in ('wxfile', 'tmp.tmp', 'tmp.bin', 'source.PDF ', 'source.PDF'):
                with self.subTest(path=path, transport=transport):
                    r = self.post(path, self.pdf, transport, name=' 纸样(1).PDF ')
                    self.assertEqual(r.status_code, 200, r.json)
                    job_id = r.json.get('job_id') or r.json['source_id']
                    job = load_job(job_id, self.redis)
                    self.assertEqual(job['filename'], '纸样(1).pdf')
                    self.assertEqual(Path(job['input_path']).read_bytes(), self.pdf)
                    if 'job_id' in r.json:
                        execute_job(job_id)
                        self.assertEqual(load_job(job_id, self.redis)['status'], 'done')
        self.assertEqual(self.complete.call_count, 10)

    def test_invalid_extension_content_and_locked_files_stop_before_billing(self):
        for path in ('pdf/preview', 'pdf/repage/inspect', 'pdf/jobs', 'pdf/repage/jobs'):
            for source, transport, name, status in (
                (self.pdf, 'file.tmp', None, 415),
                (self.pdf, 'file.bin', 'name.p-d-f', 415),
                (self.pdf, 'wrong.zip', 'valid.pdf', 415),
                (self.pdf, 'file.pdf', 'wrong.png', 415),
                (self.png, 'file.pdf', 'name.pdf', 422),
                (self.jpg, 'wx.tmp', 'name.pdf', 422),
                (self.locked, 'file.pdf', 'name.pdf', 422),
                (b'%PDF-1.4 invalid', 'file.pdf', 'name.pdf', 422),
                (b'', 'file.pdf', 'name.pdf', 422),
            ):
                with self.subTest(path=path, transport=transport, status=status):
                    resp = self.post(path, source, transport, name)
                    self.assertEqual(resp.status_code, status, resp.json)
                    if source is self.locked:
                        self.assertIn('密码', resp.json['error'])
                    self.assertNotIn('source_id', resp.json)
                    self.assertNotIn('job_id', resp.json)
        self.authorize.assert_not_called()

    def test_preview_identity_is_bound_to_selection_even_for_same_name(self):
        r = self.post('pdf/preview', self.pdf, 'file.pdf', selection_id='selection-a')
        self.assertEqual(r.status_code, 200)
        jid = r.json['job_id']
        execute_job(jid)
        for wrong in ('selection-b', ''):
            bad = self.post('pdf/jobs', preview_id=jid, selection_id=wrong)
            self.assertEqual(bad.status_code, 409, bad.json)
        mismatch = self.post('pdf/jobs', name='different.pdf', preview_id=jid, selection_id='selection-a')
        self.assertEqual(mismatch.status_code, 409)
        self.authorize.assert_not_called()
        ok = self.post('pdf/jobs', preview_id=jid, selection_id='selection-a')
        self.assertEqual(ok.status_code, 200, ok.json)
        self.assertEqual(Path(load_job(ok.json['job_id'], self.redis)['input_path']).read_bytes(), self.pdf)

    def test_legacy_preview_falls_back_to_upload_before_billing(self):
        r = self.post('pdf/preview', self.pdf, 'tmp.pdf', None)
        jid = r.json['job_id']
        execute_job(jid)
        missing = self.post('pdf/jobs', preview_id=jid)
        self.assertEqual(missing.status_code, 404)
        self.assertEqual(missing.json['code'], 'preview_source_unavailable')
        self.authorize.assert_not_called()
        actual = self.post('pdf/jobs', self.pdf, 'new.tmp', 'B.pdf', preview_id=jid)
        self.assertEqual(actual.status_code, 200, actual.json)
        self.assertEqual(load_job(actual.json['job_id'], self.redis)['filename'], 'B.pdf')
        self.authorize.assert_called_once_with('pdf_to_plt')

    def test_missing_second_page_is_not_accepted_as_a_two_page_source(self):
        corrupt = self.pdf.replace(b'/Count 1', b'/Count 2')
        self.assertNotEqual(corrupt, self.pdf)
        for path in ('pdf/preview', 'pdf/repage/inspect', 'pdf/jobs', 'pdf/repage/jobs'):
            result = self.post(path, corrupt, 'doc.pdf')
            self.assertEqual(result.status_code, 422, result.json)
            self.assertIn('页', result.json['error'])
        self.authorize.assert_not_called()

    def test_cached_invalid_pdf_must_not_be_authorized(self):
        for source in (self.png, self.locked):
            old = store_source_upload('pdf_to_pdf_source', source, 'old.pdf',
                                      {'source_page_count': 1}, 'phone', connection=self.redis)
            r = self.post('pdf/repage/jobs', source_id=old['job_id'])
            self.assertEqual(r.status_code, 422, r.json)
            with patch('app.routes.read_completed_pdf_preview', return_value=('old.pdf', source)):
                self.assertEqual(self.post('pdf/jobs', preview_id='a' * 32).status_code, 422)
        self.authorize.assert_not_called()

    def test_plt_text_and_temporary_names_reject_corrupt_coordinates(self):
        for path in ('plt/preview', 'plt/jobs'):
            for transport in ('sample.plt', 'sample.txt', 'wx.tmp'):
                for source in (b'IN;PU1\x002,34;PD100,200;', b'IN;PU0,0;PD1,2;\x00\x00',
                               b'IN;PD1,2;'.decode().encode('utf-16'), self.pdf, b'ordinary text'):
                    with self.subTest(path=path, name=transport, prefix=source[:4]):
                        response = self.post(path, source, transport, 'drawing.plt')
                        self.assertIn(response.status_code, (415, 422), response.json)
        self.authorize.assert_not_called()

    def test_compact_and_trailing_padding_use_the_same_real_coordinates(self):
        for transport in ('sample.plt', 'sample.txt', 'wxfile.tmp'):
            response = self.post('plt/preview', b'INSP1;PU100,100PD500,500;PU;\x00', transport, '绘图.plt')
            self.assertEqual(response.status_code, 200, response.json)
            self.assertAlmostEqual(response.json['metadata']['width_mm'], 10)

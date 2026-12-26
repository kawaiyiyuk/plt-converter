"""Exercise the multipart filename separately from the file chooser's name."""
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import fakeredis

from app import create_app
from app.job_queue import load_job
from app.tasks import execute_job


class LocalLock:
    def acquire(self, blocking=True):
        return True

    def release(self):
        pass


class PltUploadNameTests(unittest.TestCase):
    drawing = b'IN;DF;SP1;PA;PU10,20;PD100,20,100,80;PU;PG;'
    name = '春季纸样 (2).PLT'

    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {'PLT_TEMP_FOLDER': folder,
                                                'PLT_UPLOAD_RATE_LIMIT_PER_MINUTE': '100',
                                                'PLT_UPLOAD_IP_RATE_LIMIT_PER_MINUTE': '100',
                                                'PLT_PREVIEW_RATE_LIMIT_PER_MINUTE': '100'}))
        self.db = fakeredis.FakeRedis()
        self.db.lock = lambda *args, **kwargs: LocalLock()
        for module in ('app.routes', 'app.tasks', 'app.job_queue'):
            self.enterContext(patch(module + '.redis_connection', return_value=self.db))
        self.auth = self.enterContext(patch('app.routes.authorize_job', return_value={
            'user_id': 7, 'request_id': 'one-local-request', 'access_method': 'free'}))
        self.reserve = self.enterContext(patch('app.routes.commit_conversion'))
        self.complete = self.enterContext(patch('app.tasks.commit_conversion'))
        self.client = create_app().test_client()

    def post(self, endpoint, transport, original=None, body=None):
        data = {'file': (io.BytesIO(self.drawing if body is None else body), transport)}
        if original is not None:
            data['original_filename'] = original
        return self.client.post('/api/v1/plt/' + endpoint, data=data,
                                headers={'X-Client-Key': 'fixture'})

    def test_upload_name_recovery_preserves_full_input_output_and_single_charge(self):
        response = self.post('jobs', 'tmp_42.bin', self.name)
        self.assertEqual(response.status_code, 200, response.json)
        job_id = response.json['job_id']
        record = load_job(job_id, self.db)
        self.assertEqual(record['filename'], '春季纸样 (2).plt')
        self.assertEqual(Path(record['input_path']).read_bytes(), self.drawing)
        self.auth.assert_called_once_with('plt_to_pdf')
        self.reserve.assert_called_once_with(7, 'one-local-request', job_id)
        execute_job(job_id)
        result = load_job(job_id, self.db)
        self.assertEqual(result['status'], 'done')
        self.assertEqual(result['result']['filename'], '春季纸样 (2).pdf')
        self.complete.assert_called_once_with(7, 'one-local-request', job_id, completed=True)

    def test_preview_accepts_original_suffix_and_retains_label_and_coordinates(self):
        for transport in ('wxfile', 'wxfile.tmp', 'wxfile.BIN', 'wxfile.plt '):
            for ext in ('plt', 'HPGL', 'txt'):
                with self.subTest(transport=transport, extension=ext):
                    source = 'IN;PU0,0;LB袖口\x03PU100,0;PD200,600;PU;'.encode('gb18030')
                    response = self.post('preview', transport, '纸样(2).' + ext, source)
                    self.assertEqual(response.status_code, 200, response.json)
                    self.assertEqual(response.json['filename'], '纸样(2).' + ext.lower())
                    self.assertEqual(response.json['labels'][0]['text'], '袖口')
                    self.assertEqual(response.json['metadata']['max_y'], 600)
        self.auth.assert_not_called()

    def test_legacy_and_nonstandard_hpgl(self):
        for transport, original, source in (
            ('name.PLT', None, self.drawing),
            ('name.hpgl', None, self.drawing),
            ('name.txt', None, self.drawing),
            ('file.tmp', self.name, b'pu0,0;pd10,10;pu;\x00'),
            ('file.tmp', self.name, b'IN;PU100,0;PD;AA0,0,90;'),
            ('file.tmp', self.name, b'IN;PU100,100;CI80;'),
            ('file.tmp', self.name, b'IN;PU0,0;LBlabel\x03'),
        ):
            with self.subTest(transport=transport, source=source[:6]):
                response = self.post('preview', transport, original, source)
                self.assertEqual(response.status_code, 200, response.json)

    def test_setup_commands_and_late_first_stroke_are_not_extension_errors(self):
        for prefix in (b'BP;', b'FT1;', b'CS0;', b'IM0;', b'\x1b%0B',
                       b'\x1b%0B\r\n', b'\x1b%0B;', b'\x1b%0B ', b'\x1b%0B\t',
                       b'IN;CO"' + b'x' * 65536 + b'";', b'PU0,0;' * 12000):
            with self.subTest(prefix=prefix[:7], length=len(prefix)):
                content = prefix + self.drawing
                response = self.post('preview', 'wx.tmp', self.name, content)
                self.assertEqual(response.status_code, 200, response.json)
                self.assertEqual(response.json['metadata']['path_count'], 1)
                self.assertEqual(response.json['metadata']['min_x'], 10)
                self.assertEqual(response.json['metadata']['min_y'], 20)
                self.assertEqual(response.json['metadata']['max_x'], 100)
                self.assertEqual(response.json['metadata']['max_y'], 80)
        self.auth.assert_not_called()

    def test_invalid_or_disguised_inputs_fail_before_authorization(self):
        for endpoint in ('preview', 'jobs'):
            for transport, original, body in (
                ('bad.p-l-t', None, self.drawing),
                ('wrong.pdf', self.name, self.drawing),
                ('wrong.exe', self.name, self.drawing),
                ('tmp.bin', self.name, b'IN;' + bytes([0]) + b'PU0,0;PD10,10;'),
                ('tmp', None, self.drawing),
                ('tmp.bin', 'bad.p-l-t', self.drawing),
                ('tmp.tmp', 'bad.plt.pdf', self.drawing),
                ('tmp.tmp', self.name, b'%PDF-1.7\n;IN;PU0,0;PD10,10;'),
                ('tmp.bin', self.name, b'PK\x03\x04;IN;PU0,0;PD10,10;'),
                ('tmp.bin', self.name, b'this is a text file'),
                ('tmp.bin', self.name, b'IN;DF;SP1;'),
                ('tmp.tmp', self.name, b''),
            ):
                with self.subTest(endpoint=endpoint, transport=transport, original=original):
                    response = self.post(endpoint, transport, original, body)
                    self.assertEqual(response.status_code, 415, response.json)
        self.auth.assert_not_called()
        self.reserve.assert_not_called()

    def test_size_guard_precedes_content_probe(self):
        self.client.application.config['PLT_MAX_UPLOAD_BYTES'] = len(self.drawing) - 1
        for endpoint in ('preview', 'jobs'):
            self.assertEqual(self.post(endpoint, 'wx.temp', self.name).status_code, 413)
        self.auth.assert_not_called()
        self.client.application.config['PLT_MAX_UPLOAD_BYTES'] = len(self.drawing)
        self.assertEqual(self.post('preview', 'wx.temp', self.name).status_code, 200)

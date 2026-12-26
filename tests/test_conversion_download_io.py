import errno
import hashlib
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import fakeredis

from app import create_app, job_queue
from test_job_queue import MemoryLock, valid_upload_pdf


DOWNLOADS = (
    ('plt_to_pdf', '/api/v1/plt/files/test.pdf'),
    ('pdf_to_plt', '/api/v1/pdf/files/test.plt'),
    ('pdf_to_pdf', '/api/v1/pdf/repage/files/test.pdf'),
)
OUTPUT = b'conversion result bytes'
HEADERS = {'Authorization': 'Bearer local-test'}


class ConversionDownloadIOTest(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {'PLT_TEMP_FOLDER': folder}))
        app = create_app()
        self.client = app.test_client()
        self.output = Path(folder) / 'output'
        self.output.write_bytes(OUTPUT)
        self.record = {
            'status': 'done',
            'user_key': 'user:1',
            'result_path': str(self.output),
            'result_size_bytes': len(OUTPUT),
            'result': {
                'result_sha1': hashlib.sha1(OUTPUT, usedforsecurity=False).hexdigest(),
            },
        }
        self.enterContext(patch('app.routes.load_job', return_value=self.record))
        self.identify = self.enterContext(patch('app.routes.identify_user', return_value='user:1'))

    def test_temporary_stat_open_digest_and_send_errors_allow_same_job_download(self):
        for kind, path in DOWNLOADS:
            self.record['job_type'] = kind
            for stage in ('pathlib.Path.stat', 'pathlib.Path.open',
                          'app.job_queue.hashlib.file_digest', 'app.routes.send_file'):
                with self.subTest(kind=kind, stage=stage):
                    with patch(stage, side_effect=OSError(errno.EIO, 'injected read error')):
                        with self.client.get(path, headers=HEADERS) as response:
                            self.assertEqual(response.status_code, 503)
                            self.assertEqual(response.get_json()['status'], 'unavailable')
                    with self.client.get(path, headers=HEADERS) as response:
                        self.assertEqual(response.status_code, 200)
                        self.assertEqual(response.data, OUTPUT)

    def test_missing_or_damaged_file_stays_unavailable(self):
        for kind, path in DOWNLOADS:
            self.record['job_type'] = kind
            with self.subTest(kind=kind):
                for stage in ('pathlib.Path.open', 'app.routes.send_file'):
                    with patch(stage, side_effect=FileNotFoundError(errno.ENOENT, 'expired')):
                        with self.client.get(path, headers=HEADERS) as response:
                            self.assertEqual(response.status_code, 404)
                for result_path in (self.output.with_name('missing'), self.output.parent):
                    self.record['result_path'] = str(result_path)
                    with self.client.get(path, headers=HEADERS) as response:
                        self.assertEqual(response.status_code, 404)
                self.record['result_path'] = str(self.output)
                self.output.write_bytes(b'x' * len(OUTPUT))
                with self.client.get(path, headers=HEADERS) as response:
                    self.assertEqual(response.status_code, 404)
                self.output.write_bytes(OUTPUT)

    def test_legacy_files_keep_range_download_and_owner_check(self):
        self.record.pop('result_size_bytes')
        self.record.pop('result')
        for kind, path in DOWNLOADS:
            self.record['job_type'] = kind
            with self.subTest(kind=kind):
                self.identify.return_value = 'user:2'
                with patch('pathlib.Path.stat') as stat_file:
                    with self.client.get(path, headers=HEADERS) as response:
                        self.assertEqual(response.status_code, 404)
                    stat_file.assert_not_called()
                self.identify.return_value = 'user:1'
                with self.client.get(path, headers={**HEADERS, 'Range': 'bytes=0-3'}) as response:
                    self.assertEqual(response.status_code, 206)
                    self.assertEqual(response.data, OUTPUT[:4])
                    self.assertEqual(response.headers['Content-Range'], f'bytes 0-3/{len(OUTPUT)}')


class ConversionReplayIOTest(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {
            'PLT_TEMP_FOLDER': folder,
            'PLT_UPLOAD_RATE_LIMIT_PER_MINUTE': '100',
            'PLT_UPLOAD_IP_RATE_LIMIT_PER_MINUTE': '100',
        }))
        self.redis = fakeredis.FakeRedis()
        self.redis.lock = lambda *args, **kwargs: MemoryLock()
        for module in ('routes', 'job_queue'):
            self.enterContext(patch(f'app.{module}.redis_connection', return_value=self.redis))
        self.client = create_app().test_client()

    def test_billed_post_replay_retries_original_job_on_temporary_result_errors(self):
        plt = b'IN;PU0,0;PD1016,1016;'
        pdf = valid_upload_pdf()
        rq = job_queue.conversion_queue(self.redis)
        for kind, url, name, source, content, old_version in (
            ('plt_to_pdf', '/api/v1/plt/jobs', 'sample.plt', plt, pdf, '11-plt-roll-dash'),
            ('pdf_to_plt', '/api/v1/pdf/jobs', 'sample.pdf', pdf, plt, '7-end-to-end'),
            ('pdf_to_pdf', '/api/v1/pdf/repage/jobs', 'sample.pdf', pdf, pdf, '8-shared-pagination'),
        ):
            with self.subTest(kind=kind):
                billing = {'request_id': kind, 'status': 'reserved', 'user_id': 1,
                           'access_method': 'free'}

                def submit():
                    return self.client.post(
                        url, data={'file': (io.BytesIO(source), name), 'paper_size': 'A4'},
                        headers={'X-Conversion-Request-ID': kind},
                    )

                with (patch('app.routes.authorize_job', side_effect=lambda _: dict(billing)),
                      patch('app.routes.commit_conversion', return_value={}) as commit,
                      patch('app.routes.release_conversion') as release,
                      patch('app.routes.cancel_job') as cancel):
                    with patch.dict(job_queue.JOB_OUTPUT_VERSIONS, {kind: old_version}):
                        first = submit()
                    self.assertEqual(first.status_code, 200, first.get_json())
                    job_id = first.get_json()['job_id']
                    billing.update(status='active', job_id=job_id, idempotent=True)
                    record = job_queue.load_job(job_id, self.redis)
                    output = Path(record['input_path']).with_name('result')
                    output.write_bytes(content)
                    rq.remove(record['rq_job_id'])
                    digest = hashlib.sha1(content, usedforsecurity=False).hexdigest()
                    saved = job_queue.update_job(
                        job_id, self.redis, status='done', result_path=str(output),
                        result_size_bytes=len(content), result={'result_sha1': digest},
                    )
                    self.redis.delete(f'plt-converter:billing-request:user:1:{kind}')
                    commit.reset_mock()

                    def failed_stat(path, *args, **kwargs):
                        if path == output:
                            raise OSError(errno.EIO, 'injected result stat error')
                        return real_stat(path, *args, **kwargs)

                    real_stat = Path.stat
                    with patch.object(Path, 'stat', failed_stat):
                        response = submit()
                    self.assertEqual(response.status_code, 503, response.get_json())
                    self.assertEqual(response.get_json()['status'], 'unavailable')

                    for stage in ('pathlib.Path.open', 'app.job_queue.hashlib.file_digest'):
                        with self.subTest(stage=stage):
                            with patch(stage, side_effect=OSError(errno.EIO, 'injected read error')):
                                response = submit()
                            self.assertEqual(response.status_code, 503, response.get_json())

                    for unavailable in (output.with_name('missing'), output):
                        output.write_bytes(b'x' * len(content))
                        unavailable_record = job_queue.update_job(job_id, self.redis, result_path=str(unavailable))
                        response = submit()
                        self.assertEqual(response.status_code, 409, response.get_json())
                        self.assertEqual(response.get_json()['code'], 'conversion_result_unavailable')
                        self.assertEqual(job_queue.load_job(job_id, self.redis), unavailable_record)
                    commit.assert_not_called()
                    release.assert_not_called()
                    cancel.assert_not_called()
                    self.assertEqual(rq.count, 0)
                    unchanged = job_queue.load_job(job_id, self.redis)
                    self.assertEqual(unchanged['status'], saved['status'])
                    self.assertEqual(unchanged['result'], saved['result'])
                    self.assertFalse(self.redis.exists(f'plt-converter:billing-request:user:1:{kind}'))

                    output.write_bytes(content)
                    retry = submit()
                    self.assertEqual(retry.status_code, 200, retry.get_json())
                    self.assertEqual(retry.get_json()['job_id'], job_id)
                    self.assertTrue(retry.get_json()['deduplicated'])
                    self.assertEqual(job_queue.load_job(job_id, self.redis)['output_version'], old_version)
                    self.assertEqual(rq.count, 0)
                    if kind == 'pdf_to_pdf':
                        commit.assert_not_called()
                    else:
                        commit.assert_called_once_with(1, kind, job_id)
                    release.assert_not_called()
                    cancel.assert_not_called()

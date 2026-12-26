import io
import signal
import os
import tempfile
import time
import unittest
from types import SimpleNamespace
from pathlib import Path
from unittest.mock import patch

import fakeredis
from redis.exceptions import RedisError

from app import create_app
from app.billing import BillingRejected
from app.routes import parse_pdf_render_options, parse_render_options, parse_units_per_inch, safe_uploaded_filename
from app.job_queue import (
    JOB_OUTPUT_VERSIONS,
    QueueRejected,
    SubmissionConflict,
    cleanup_expired_job_files,
    confirm_job_billing,
    enforce_rate_limit,
    load_job,
    queue_position,
    submit_job,
)
from app.tasks import (
    _execute,
    execute_job,
    execute_pdf_layout_suggestion,
    mark_job_failed,
    mark_job_stopped,
)


def valid_upload_pdf():
    import pymupdf
    with pymupdf.open() as doc:
        doc.new_page().draw_line((1, 1), (15, 12))
        return doc.tobytes()


class MemoryLock:
    def acquire(self, blocking=True):
        return True

    def release(self):
        return None


class JobQueueTest(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.redis = fakeredis.FakeRedis()
        self.redis.lock = lambda *args, **kwargs: MemoryLock()
        self.environment = patch.dict(os.environ, {
            'PLT_TEMP_FOLDER': self.temp_dir.name,
            'PLT_JOB_RETENTION_SECONDS': '300',
            'PLT_RATE_LIMIT_PER_MINUTE': '10',
            'PLT_USER_MAX_ACTIVE_JOBS': '2',
            'PLT_QUEUE_MAX_PENDING': '5',
        })
        self.environment.start()
        self.redis_patch = patch('app.job_queue.redis_connection', return_value=self.redis)
        self.redis_patch.start()

    def tearDown(self):
        self.redis_patch.stop()
        self.environment.stop()
        self.temp_dir.cleanup()

    def submit(self, user='user-a', source=b'IN;PU0,0;PD1016,1016;'):
        return submit_job('plt_to_pdf', source, 'sample.plt', {
            'units_per_inch': 1016,
            'paper_size': 'A4',
            'orientation': 'portrait',
            'margin_mm': 10,
            'line_width_mm': 0.265,
            'single_page_output': False,
            'show_page_number': True,
            'enabled_pages': [0],
        }, user, connection=self.redis)

    def test_submit_and_deduplicate(self):
        first = self.submit()
        second = self.submit()

        self.assertEqual(first['job_id'], second['job_id'])
        self.assertTrue(second['deduplicated'])
        rate_keys = self.redis.keys('plt-converter:rate:jobs:user-a:*')
        self.assertEqual(len(rate_keys), 1)
        self.assertEqual(int(self.redis.get(rate_keys[0])), 1)
        self.assertEqual(self.redis.llen('rq:queue:conversions'), 1)
        self.assertEqual(queue_position(first['job_id'], self.redis), 1)

    def test_filename_affects_deduplication(self):
        first = self.submit()
        renamed = submit_job(
            'plt_to_pdf',
            b'IN;PU0,0;PD1016,1016;',
            '纸样.plt',
            first['options'],
            'user-a',
            connection=self.redis,
        )

        self.assertNotEqual(first['job_id'], renamed['job_id'])
        self.assertEqual(renamed['filename'], '纸样.plt')

    def test_billed_job_waits_for_confirmation_and_confirmation_is_idempotent(self):
        record = submit_job(
            'plt_to_pdf',
            b'IN;PU0,0;PD1016,1016;',
            'sample.plt',
            {'units_per_inch': 1016},
            'user:42',
            connection=self.redis,
            billing_request_id='billing-request-1',
        )

        self.assertEqual(record['status'], 'billing_pending')
        confirmed = confirm_job_billing(record['job_id'], 'user:42', self.redis)
        from app.job_queue import update_job
        update_job(record['job_id'], self.redis, status='done')
        repeated = confirm_job_billing(record['job_id'], 'user:42', self.redis)

        self.assertEqual(confirmed['status'], 'queued')
        self.assertTrue(confirmed['billing_confirmed'])
        self.assertEqual(repeated['status'], 'done')

    def test_new_conversion_versions_invalidate_previous_results(self):
        from app.job_queue import conversion_queue, update_job
        rq_queue = conversion_queue(self.redis)
        pdf = valid_upload_pdf()
        plt = b'IN;PU0,0;PD1016,1016;'
        for job_type, source, filename, result, old_version, new_version in (
            ('plt_to_pdf', plt, 'sample.plt', pdf, '13-plt-encoded-wedges', '14-plt-polygon-closures'),
            ('pdf_to_pdf', pdf, 'sample.pdf', pdf, '14-native-layer-print', '15-pagewise-print-guides'),
            ('pdf_to_plt', pdf, 'sample.pdf', plt, '13-physical-pen-replay', '14-raster-layer-evidence'),
        ):
            with self.subTest(job_type=job_type):
                args = (job_type, source, filename, {'paper_size': 'A4'}, f'user-{job_type}', self.redis)
                with patch.dict(JOB_OUTPUT_VERSIONS, {job_type: old_version}):
                    first = submit_job(*args)
                    extension = 'plt' if job_type == 'pdf_to_plt' else 'pdf'
                    result_path = Path(first['input_path']).with_name(f'result.{extension}')
                    result_path.write_bytes(result)
                    rq_queue.remove(first['rq_job_id'])
                    update_job(first['job_id'], self.redis, status='done', result_path=str(result_path))
                    self.assertEqual(submit_job(*args)['job_id'], first['job_id'])

                replacement = submit_job(*args)

                self.assertNotEqual(replacement['job_id'], first['job_id'])
                self.assertEqual(replacement['output_version'], new_version)
                self.assertFalse(replacement['deduplicated'])
                self.assertEqual(submit_job(*args)['job_id'], replacement['job_id'])

    def test_transparent_pdf_preview_does_not_reuse_opaque_completed_job(self):
        from app.job_queue import update_job
        with patch.dict(JOB_OUTPUT_VERSIONS, {'pdf_preview': '3-metadata-choice'}):
            first = submit_job('pdf_preview', b'%PDF-source', 'sample.pdf', {},
                               'user-a', connection=self.redis)
            preview_root = Path(first['input_path']).parent / 'previews'
            preview_root.mkdir()
            (preview_root / f"{first['job_id']}-0.png").write_bytes(b'opaque PNG')
            update_job(first['job_id'], self.redis, status='done', result={'pages': [{'index': 0}]})
            same = submit_job('pdf_preview', b'%PDF-source', 'sample.pdf', {},
                              'user-a', connection=self.redis)
            self.assertEqual(same['job_id'], first['job_id'])
        replacement = submit_job('pdf_preview', b'%PDF-source', 'sample.pdf', {},
                                 'user-a', connection=self.redis)
        self.assertNotEqual(replacement['job_id'], first['job_id'])
        self.assertFalse(replacement['deduplicated'])
        self.assertEqual(replacement['output_version'], '12-instruction-review')

    def test_pdf_to_plt_metric_pen_width_version_invalidates_old_completed_result(self):
        options = {'units_per_inch': 1016, 'line_width_mm': 1.0}
        with patch.dict(JOB_OUTPUT_VERSIONS, {'pdf_to_plt': '3-page-cropped'}):
            first = submit_job(
                'pdf_to_plt',
                b'%PDF-old-width',
                'sample.pdf',
                options,
                'user-a',
                connection=self.redis,
            )
        from app.job_queue import update_job
        result_path = Path(first['input_path']).parent / 'sample.plt'
        result_path.write_bytes(b'IN;SP1;PW40;')
        update_job(first['job_id'], self.redis, status='done', result_path=str(result_path))

        replacement = submit_job(
            'pdf_to_plt',
            b'%PDF-old-width',
            'sample.pdf',
            options,
            'user-a',
            connection=self.redis,
        )

        self.assertEqual(JOB_OUTPUT_VERSIONS['pdf_to_plt'], '14-raster-layer-evidence')
        self.assertNotEqual(replacement['job_id'], first['job_id'])
        self.assertEqual(replacement['output_version'], '14-raster-layer-evidence')

    @unittest.skipUnless(hasattr(signal, 'SIGALRM'), 'RQ 的 Unix 超时信号')
    def test_pdf_native_callback_cannot_hide_real_worker_alarm(self):
        import pymupdf
        from rq.timeouts import JobTimeoutException, UnixSignalDeathPenalty

        mupdf = pymupdf.mupdf

        class InterruptingDevice(mupdf.FzDevice2):
            def __init__(self):
                super().__init__()
                self.use_virtual_fill_path()

            def fill_path(self, *args):
                signal.raise_signal(signal.SIGALRM)

        def draw(*args):
            with pymupdf.open() as source:
                page = source.new_page()
                page.draw_rect((1, 1, 10, 10), fill=(1, 0, 0))
                device = InterruptingDevice()
                try:
                    mupdf.fz_run_page(mupdf.FzPage(page.this), device, mupdf.FzMatrix(), mupdf.FzCookie())
                finally:
                    mupdf.fz_close_device(device)

        with patch('app.tasks.redis_connection', return_value=self.redis):
            task = submit_job('pdf_to_plt', valid_upload_pdf(), 'sample.pdf', {}, 'native-alarm', self.redis)
            with patch('app.tasks._execute', side_effect=draw):
                for attempt in range(2):
                    with UnixSignalDeathPenalty(90, JobTimeoutException):
                        handler = signal.getsignal(signal.SIGALRM)
                        if attempt == 0:
                            execute_job(task['job_id'])
                            self.assertEqual(load_job(task['job_id'], self.redis)['status'], 'queued')
                        else:
                            with self.assertRaises(JobTimeoutException):
                                execute_job(task['job_id'])
                        self.assertIs(signal.getsignal(signal.SIGALRM), handler)
            item = load_job(task['job_id'], self.redis)
            self.assertEqual(item['retry_count'], 1)
            self.assertIn('按裁片分批转换', item['error'])
            self.assertNotIn('Traceback', item['error'])

            # 同样的消息不能替代真实信号。
            other = submit_job('pdf_to_plt', valid_upload_pdf(), 'sample.pdf', {}, 'no-alarm', self.redis)
            with UnixSignalDeathPenalty(90, JobTimeoutException), patch(
                'app.tasks._execute', side_effect=ValueError('Director error: JobTimeoutException')
            ), self.assertRaises(ValueError):
                execute_job(other['job_id'])
            self.assertEqual(load_job(other['job_id'], self.redis)['retry_count'], 0)

    def test_pdf_embedded_svg_cannot_hide_worker_timeout(self):
        import pymupdf
        from rq.timeouts import JobTimeoutException

        def broken_svg(*args):
            try:
                raise JobTimeoutException('90 seconds')
            except JobTimeoutException as timeout:
                raise pymupdf.FileDataError('cannot open broken document') from timeout

        with patch('app.tasks.redis_connection', return_value=self.redis):
            record = submit_job('pdf_to_plt', valid_upload_pdf(), 'sample.pdf', {}, 'slow', self.redis)
            with patch('app.tasks._execute', side_effect=broken_svg):
                execute_job(record['job_id'])
                self.assertEqual(load_job(record['job_id'], self.redis)['status'], 'queued')
                with self.assertRaises(JobTimeoutException):
                    execute_job(record['job_id'])
            failed = load_job(record['job_id'], self.redis)
            self.assertEqual(failed['retry_count'], 1)
            self.assertIn('按裁片分批转换', failed['error'])

            # 相同错误文字、没有超时原因的损坏文件不重试。
            broken = submit_job('pdf_to_plt', valid_upload_pdf(), 'sample.pdf', {}, 'bad', self.redis)
            with patch('app.tasks._execute', side_effect=pymupdf.FileDataError('cannot open broken document')):
                with self.assertRaises(pymupdf.FileDataError):
                    execute_job(broken['job_id'])
            self.assertEqual(load_job(broken['job_id'], self.redis)['retry_count'], 0)

    def test_pdf_timeout_final_message_after_single_retry(self):
        from rq.job import Job
        from rq.timeouts import JobTimeoutException

        with patch.dict(os.environ, {'PLT_JOB_TIMEOUT_SECONDS': '90'}), \
                patch('app.tasks.redis_connection', return_value=self.redis):
            for callback in (False, True):
                source = valid_upload_pdf()
                record = submit_job('pdf_to_plt', source, 'sample.pdf', {}, f'user-{callback}', self.redis)
                for attempt in range(2):
                    current = load_job(record['job_id'], self.redis)
                    self.assertEqual(current['retry_count'], attempt)
                    self.assertEqual(current['status'], 'queued')
                    job = Job.fetch(current['rq_job_id'], self.redis)
                    self.assertEqual(job.timeout, 90)
                    timeout = JobTimeoutException('Task exceeded maximum timeout value (90 seconds)')
                    if callback:
                        mark_job_failed(job, self.redis, type(timeout), timeout, None)
                    else:
                        with patch('app.tasks._execute', side_effect=timeout):
                            if attempt == 0:
                                execute_job(current['job_id'])
                            else:
                                with self.assertRaises(JobTimeoutException):
                                    execute_job(current['job_id'])
                terminal = load_job(record['job_id'], self.redis)
                self.assertEqual(terminal['status'], 'failed')
                self.assertIn('超时', terminal['error'])
                self.assertIn('按裁片分批转换', terminal['error'])
                self.assertEqual(terminal['retry_count'], 1)

    def test_transient_failure_retries_once(self):
        record = self.submit()

        class FailedJob:
            args = (record['job_id'],)
            id = record['rq_job_id']

        mark_job_failed(FailedJob(), self.redis, TimeoutError, TimeoutError('temporary'), None)
        retried = load_job(record['job_id'], self.redis)

        self.assertEqual(retried['status'], 'queued')
        self.assertEqual(retried['retry_count'], 1)
        self.assertEqual(retried['rq_job_id'], f"{record['job_id']}:1")
        self.assertTrue(self.redis.sismember('plt-converter:user-jobs:user-a', record['job_id']))

        retry = SimpleNamespace(id=retried['rq_job_id'], args=(record['job_id'],))
        mark_job_failed(retry, self.redis, TimeoutError, TimeoutError('temporary'), None)
        failed = load_job(record['job_id'], self.redis)
        self.assertEqual(failed['status'], 'failed')
        self.assertFalse(self.redis.sismember('plt-converter:user-jobs:user-a', record['job_id']))

    def test_execute_transient_failure_requeues_without_releasing_slot(self):
        record = self.submit()
        with patch('app.tasks.redis_connection', return_value=self.redis), \
                patch('app.tasks._execute', side_effect=TimeoutError('temporary')):
            result = execute_job(record['job_id'])

        retried = load_job(record['job_id'], self.redis)
        self.assertIsNone(result)
        self.assertEqual(retried['status'], 'queued')
        self.assertEqual(retried['retry_count'], 1)
        self.assertTrue(self.redis.sismember('plt-converter:user-jobs:user-a', record['job_id']))

    def test_execute_retry_enqueue_failure_marks_failed_and_releases_slot(self):
        record = self.submit()
        queue = type('BrokenQueue', (), {
            'enqueue_call': lambda *args, **kwargs: (_ for _ in ()).throw(OSError('redis write failed'))
        })()
        with patch('app.tasks.redis_connection', return_value=self.redis), \
                patch('app.tasks._execute', side_effect=TimeoutError('temporary')), \
                patch('app.tasks.conversion_queue', return_value=queue):
            result = execute_job(record['job_id'])

        failed = load_job(record['job_id'], self.redis)
        self.assertIsNone(result)
        self.assertEqual(failed['status'], 'failed')
        self.assertIn('任务重试入队失败', failed['error'])
        self.assertFalse(self.redis.sismember('plt-converter:user-jobs:user-a', record['job_id']))

    def test_failure_callback_retry_enqueue_failure_marks_failed(self):
        record = self.submit()

        class FailedJob:
            args = (record['job_id'],)
            id = record['rq_job_id']

        queue = type('BrokenQueue', (), {
            'enqueue_call': lambda *args, **kwargs: (_ for _ in ()).throw(OSError('redis write failed'))
        })()
        with patch('app.tasks.conversion_queue', return_value=queue):
            mark_job_failed(FailedJob(), self.redis, TimeoutError, TimeoutError('temporary'), None)

        failed = load_job(record['job_id'], self.redis)
        self.assertEqual(failed['status'], 'failed')
        self.assertFalse(self.redis.sismember('plt-converter:user-jobs:user-a', record['job_id']))

    def test_stopped_callback_finishes_cancellation_and_releases_slot(self):
        record = self.submit()
        from app.job_queue import update_job
        update_job(record['job_id'], self.redis, status='cancelling', cancel_requested=True)

        class StoppedJob:
            args = (record['job_id'],)
            id = record['rq_job_id']

        mark_job_stopped(StoppedJob(), self.redis)

        cancelled = load_job(record['job_id'], self.redis)
        self.assertEqual(cancelled['status'], 'cancelled')
        self.assertFalse(self.redis.sismember('plt-converter:user-jobs:user-a', record['job_id']))

    def test_stopped_callback_does_not_overwrite_terminal_status(self):
        record = self.submit()
        from app.job_queue import update_job
        update_job(record['job_id'], self.redis, status='done', progress=100)

        class StoppedJob:
            args = (record['job_id'],)
            id = record['rq_job_id']

        mark_job_stopped(StoppedJob(), self.redis)

        completed = load_job(record['job_id'], self.redis)
        self.assertEqual(completed['status'], 'done')
        self.assertEqual(completed['progress'], 100)

    def test_transient_failure_during_cancellation_does_not_retry(self):
        record = self.submit()
        from app.job_queue import update_job
        update_job(record['job_id'], self.redis, status='cancelling', cancel_requested=True)

        class FailedJob:
            args = (record['job_id'],)
            id = record['rq_job_id']

        mark_job_failed(FailedJob(), self.redis, TimeoutError, TimeoutError('stopped'), None)

        cancelled = load_job(record['job_id'], self.redis)
        self.assertEqual(cancelled['status'], 'cancelled')
        self.assertEqual(cancelled['retry_count'], 0)
        self.assertFalse(self.redis.sismember('plt-converter:user-jobs:user-a', record['job_id']))

    def test_completed_preview_is_deduplicated_only_while_images_exist(self):
        from app.job_queue import save_job
        source = b'%PDF preview source'
        first = submit_job('pdf_preview', source, 'sample.pdf', {}, 'user-a', connection=self.redis)
        preview = Path(first['input_path']).parent / 'previews' / f"{first['job_id']}-0.png"
        preview.parent.mkdir(exist_ok=True)
        preview.write_bytes(b'png')
        first['status'] = 'done'
        first['result'] = {'pages': [{'index': 0}]}
        save_job(first, self.redis)

        deduplicated = submit_job('pdf_preview', source, 'sample.pdf', {}, 'user-a', connection=self.redis)
        self.assertEqual(deduplicated['job_id'], first['job_id'])
        self.assertTrue(deduplicated['deduplicated'])

        preview.unlink()
        replacement = submit_job('pdf_preview', source, 'sample.pdf', {}, 'user-a', connection=self.redis)
        self.assertNotEqual(replacement['job_id'], first['job_id'])

    def test_user_capacity_rejects_distinct_active_jobs(self):
        self.submit(source=b'IN;PU0,0;PD1016,1016;')
        self.submit(source=b'IN;PU0,0;PD2032,2032;')
        with self.assertRaises(QueueRejected):
            self.submit(source=b'IN;PU0,0;PD3048,3048;')

    def test_queue_capacity_counts_active_work(self):
        with patch.dict(os.environ, {'PLT_QUEUE_MAX_PENDING': '1'}):
            self.submit(source=b'IN;PU0,0;PD1016,1016;')
            with self.assertRaises(QueueRejected):
                self.submit(user='user-b', source=b'IN;PU0,0;PD2032,2032;')

    def test_active_billing_without_job_id_cannot_replay_a_lost_job(self):
        for missing_job_id in (None, ''):
            with self.subTest(missing_job_id=missing_job_id):
                with self.assertRaises(SubmissionConflict):
                    submit_job(
                        'plt_to_pdf',
                        b'IN;PU0,0;PD1016,1016;',
                        'sample.plt',
                        {'units_per_inch': 1016},
                        'user:42',
                        connection=self.redis,
                        billing_request_id=f'lost-active-{missing_job_id}',
                        billing_status='active',
                        billing_job_id=missing_job_id,
                    )
                self.assertEqual(self.redis.llen('rq:queue:conversions'), 0)
                self.assertEqual(self.redis.keys('plt-converter:job:*'), [])

    def test_active_replay_without_job_id_returns_conflict_without_enqueueing(self):
        app = create_app()
        with patch('app.routes.redis_connection', return_value=self.redis), \
                patch('app.job_queue.redis_connection', return_value=self.redis), \
                patch('app.routes.pdf_page_count', return_value=1), \
                patch('app.routes.read_pdf_layout_metadata', return_value=None), \
                patch('app.routes.authorize_job', return_value={
                    'user_id': 7,
                    'request_id': 'lost-active-replay',
                    'status': 'active',
                }):
            response = app.test_client().post(
                '/api/v1/pdf/repage/jobs',
                data={'paper_size': 'A4', 'file': (io.BytesIO(b'%PDF'), 'sample.pdf')},
            )

        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.get_json()['status'], 'conflict')
        self.assertEqual(self.redis.llen('rq:queue:conversions'), 0)
        self.assertEqual(self.redis.keys('plt-converter:job:*'), [])

    def test_rate_limit_rejects_excess_submissions(self):
        with patch.dict(os.environ, {'PLT_RATE_LIMIT_PER_MINUTE': '2'}):
            enforce_rate_limit('rate-user', self.redis)
            enforce_rate_limit('rate-user', self.redis)
            with self.assertRaises(QueueRejected):
                enforce_rate_limit('rate-user', self.redis)

    def test_cleanup_removes_expired_job_folder(self):
        job_folder = Path(self.temp_dir.name) / 'jobs' / 'expired-job'
        job_folder.mkdir(parents=True)
        old_time = time.time() - 400
        os.utime(job_folder, (old_time, old_time))

        cleanup_expired_job_files()

        self.assertFalse(job_folder.exists())

    def test_cleanup_preserves_expired_active_job_folder(self):
        record = self.submit()
        job_folder = Path(record['input_path']).parent
        old_time = time.time() - 400
        os.utime(job_folder, (old_time, old_time))

        cleanup_expired_job_files(self.redis)

        self.assertTrue(job_folder.exists())

    def test_active_job_ttl_covers_queue_wait_and_retry(self):
        with patch.dict(os.environ, {
            'PLT_JOB_RETENTION_SECONDS': '60',
            'PLT_QUEUE_MAX_PENDING': '5',
            'PLT_JOB_TIMEOUT_SECONDS': '10',
        }):
            record = self.submit()
            ttl = self.redis.ttl(f"plt-converter:job:{record['job_id']}")

        self.assertGreaterEqual(ttl, 399)

    def test_layout_analysis_ttl_covers_its_background_queue_wait(self):
        with patch.dict(os.environ, {
            'PLT_JOB_RETENTION_SECONDS': '60',
            'PLT_QUEUE_MAX_PENDING': '1',
            'PLT_JOB_TIMEOUT_SECONDS': '10',
            'PDF_LAYOUT_QUEUE_MAX_PENDING': '7',
            'PDF_LAYOUT_OPTIMIZER_TIMEOUT_SECONDS': '11',
        }):
            record = self.submit()
            record['status'] = 'done'
            record['result'] = {'layout_suggestion_status': 'queued'}
            from app.job_queue import save_job
            save_job(record, self.redis)
            ttl = self.redis.ttl(f"plt-converter:job:{record['job_id']}")

        self.assertGreaterEqual(ttl, 453)

    def test_conversion_and_layout_workers_consume_isolated_queues(self):
        import worker

        with patch.dict(os.environ, {'PLT_WORKER_ROLE': 'conversion'}):
            conversion_queues = worker.worker_queues(self.redis)
        with patch.dict(os.environ, {'PLT_WORKER_ROLE': 'layout'}):
            layout_queues = worker.worker_queues(self.redis)

        self.assertEqual([queue.name for queue in conversion_queues], ['conversions'])
        self.assertEqual(
            [queue.name for queue in layout_queues],
            ['pdf-layout-analysis'],
        )

    def test_worker_health_requires_both_conversion_and_layout_consumers(self):
        from rq import Queue

        conversion_worker = SimpleNamespace(
            queues=[Queue('conversions', connection=self.redis)]
        )
        layout_worker = SimpleNamespace(
            queues=[Queue('pdf-layout-analysis', connection=self.redis)]
        )
        combined_worker = SimpleNamespace(
            queues=[
                Queue('conversions', connection=self.redis),
                Queue('pdf-layout-analysis', connection=self.redis),
            ]
        )
        app = create_app()

        with patch('app.redis_connection', return_value=self.redis), \
                patch('rq.Worker.all', return_value=[conversion_worker]):
            missing_layout = app.test_client().get('/health/worker')
        with patch('app.redis_connection', return_value=self.redis), \
                patch('rq.Worker.all', return_value=[combined_worker]):
            shared_consumer = app.test_client().get('/health/worker')
        with patch.dict(os.environ, {'PDF_LAYOUT_QUEUE_NAME': 'conversions'}), \
                patch('app.redis_connection', return_value=self.redis), \
                patch('rq.Worker.all', return_value=[conversion_worker]):
            overlapping_queue_names = app.test_client().get('/health/worker')
        with patch('app.redis_connection', return_value=self.redis), \
                patch('rq.Worker.all', return_value=[conversion_worker, layout_worker]):
            complete = app.test_client().get('/health/worker')

        self.assertEqual(missing_layout.status_code, 503)
        self.assertEqual(shared_consumer.status_code, 503)
        self.assertEqual(overlapping_queue_names.status_code, 503)
        self.assertEqual(complete.status_code, 200)

    def test_cleanup_preserves_old_preview_folder_while_layout_analysis_is_active(self):
        record = submit_job(
            'pdf_preview',
            b'%PDF preview source',
            'sample.pdf',
            {},
            'user-a',
            connection=self.redis,
        )
        job_folder = Path(record['input_path']).parent
        old_time = time.time() - 400
        os.utime(job_folder, (old_time, old_time))
        from app.job_queue import update_job
        update_job(
            record['job_id'],
            self.redis,
            status='done',
            finished_at=old_time,
            result={'pages': [], 'layout_suggestion_status': 'queued'},
        )

        cleanup_expired_job_files(self.redis)

        self.assertTrue(job_folder.exists())

    def test_active_job_update_refreshes_user_capacity_ttl(self):
        record = self.submit()
        key = 'plt-converter:user-jobs:user-a'
        self.redis.expire(key, 1)
        from app.job_queue import update_job
        update_job(record['job_id'], self.redis, progress=15)

        self.assertGreater(self.redis.ttl(key), 1)

    def test_cleanup_retains_recently_completed_old_folder(self):
        record = self.submit()
        job_folder = Path(record['input_path']).parent
        old_time = time.time() - 400
        os.utime(job_folder, (old_time, old_time))
        from app.job_queue import update_job
        update_job(record['job_id'], self.redis, status='done', finished_at=time.time())

        cleanup_expired_job_files(self.redis)

        self.assertTrue(job_folder.exists())

    def test_worker_completes_and_releases_user_slot(self):
        record = self.submit()
        with patch('app.tasks.redis_connection', return_value=self.redis):
            result = execute_job(record['job_id'])

        completed = load_job(record['job_id'], self.redis)
        self.assertEqual(completed['status'], 'done')
        self.assertTrue(Path(result['result_path']).exists())
        self.assertFalse(self.redis.sismember('plt-converter:user-jobs:user-a', record['job_id']))

    def test_worker_preserves_unicode_output_filename(self):
        record = submit_job(
            'plt_to_pdf',
            b'IN;PU0,0;PD1016,1016;',
            '春季 纸样.v1.plt',
            {'units_per_inch': 1016},
            'user-unicode-name',
            connection=self.redis,
        )
        with patch('app.tasks.redis_connection', return_value=self.redis):
            result = execute_job(record['job_id'])

        self.assertEqual(result['filename'], '春季 纸样.v1.pdf')
        self.assertEqual(Path(result['result_path']).name, '春季 纸样.v1.pdf')

    def test_job_and_preview_routes_are_owner_isolated(self):
        record = self.submit()
        completed = load_job(record['job_id'], self.redis)
        completed['job_type'] = 'pdf_preview'
        completed['status'] = 'done'
        completed['result'] = {'pages': [{'index': 0}]}
        preview = Path(completed['input_path']).parent / 'previews' / f"{record['job_id']}-0.png"
        preview.parent.mkdir(exist_ok=True)
        from app.services.pdf_to_plt import load_fitz
        fitz = load_fitz()
        fitz.Pixmap(fitz.csRGB, 1, 1, bytes((255, 255, 255)), False).save(str(preview))
        from app.job_queue import save_job
        save_job(completed, self.redis)

        app = create_app()
        with patch('app.routes.redis_connection', return_value=self.redis), \
                patch('app.job_queue.redis_connection', return_value=self.redis):
            client = app.test_client()
            denied = client.get(
                f"/api/v1/pdf/previews/{record['job_id']}/0.png",
                headers={'X-Client-Key': 'user-b'},
            )
            allowed = client.get(
                f"/api/v1/pdf/previews/{record['job_id']}/0.png",
                headers={'X-Client-Key': 'user-a'},
            )
            allowed.close()

        self.assertEqual(denied.status_code, 403)
        self.assertEqual(allowed.status_code, 200)

    def test_pdf_preview_job_route_returns_status_for_client_key(self):
        record = submit_job(
            'pdf_preview',
            b'%PDF preview source',
            'sample.pdf',
            {},
            'user-a',
            connection=self.redis,
        )
        completed = load_job(record['job_id'], self.redis)
        completed['status'] = 'done'
        completed['result'] = {
            'pages': [{'index': 0, 'label': '1'}], 'requires_metadata_choice': False,
        }
        from app.job_queue import save_job
        save_job(completed, self.redis)

        app = create_app()
        with patch('app.routes.redis_connection', return_value=self.redis), \
                patch('app.job_queue.redis_connection', return_value=self.redis):
            client = app.test_client()
            allowed = client.get(
                f"/api/v1/pdf/preview/jobs/{record['job_id']}",
                headers={'X-Client-Key': 'user-a'},
            )
            denied = client.get(
                f"/api/v1/pdf/preview/jobs/{record['job_id']}",
                headers={'X-Client-Key': 'user-b'},
            )

        self.assertEqual(allowed.status_code, 200)
        self.assertEqual(allowed.get_json()['status'], 'preview_ready')
        self.assertEqual(denied.status_code, 404)

    def test_pdf_layout_suggestion_reuses_owned_preview_without_billing(self):
        record = submit_job(
            'pdf_preview',
            b'%PDF preview source',
            'sample.pdf',
            {},
            'user-a',
            connection=self.redis,
        )
        completed = load_job(record['job_id'], self.redis)
        completed['status'] = 'done'
        completed['result'] = {'pages': [{'index': index} for index in range(24)]}
        from app.job_queue import save_job
        save_job(completed, self.redis)
        expected = {
            'status': 'suggestion_ready',
            'page_indexes': list(range(24)),
            'suggestion': {
                'rows': 8,
                'columns': 3,
                'order': 'column',
                'page_slots': list(range(24)),
                'crop_margins_mm': {'top': 5, 'right': 5, 'bottom': 5, 'left': 5},
                'output_rotation': 0,
                'confidence': 'high',
            },
        }

        app = create_app()
        with patch('app.routes.redis_connection', return_value=self.redis), \
                patch('app.job_queue.redis_connection', return_value=self.redis), \
                patch('app.tasks.redis_connection', return_value=self.redis), \
                patch(
                    'app.tasks.optimize_pdf_layout',
                    return_value=expected['suggestion'],
                ) as optimize:
            client = app.test_client()
            queued = client.get(
                f"/api/v1/pdf/preview/jobs/{record['job_id']}/layout-suggestion",
                headers={'X-Client-Key': 'user-a'},
            )
            analyzing = client.get(
                f"/api/v1/pdf/preview/jobs/{record['job_id']}/layout-suggestion",
                headers={'X-Client-Key': 'user-a'},
            )
            execute_pdf_layout_suggestion(record['job_id'])
            cached = client.get(
                f"/api/v1/pdf/preview/jobs/{record['job_id']}/layout-suggestion",
                headers={'X-Client-Key': 'user-a'},
            )
            denied = client.get(
                f"/api/v1/pdf/preview/jobs/{record['job_id']}/layout-suggestion",
                headers={'X-Client-Key': 'user-b'},
            )

        self.assertEqual(queued.status_code, 202)
        self.assertEqual(queued.get_json()['status'], 'analyzing')
        self.assertEqual(analyzing.status_code, 202)
        self.assertEqual(self.redis.llen('rq:queue:pdf-layout-analysis'), 1)
        self.assertEqual(cached.get_json(), expected)
        self.assertEqual(denied.status_code, 404)
        optimize.assert_called_once_with(
            b'%PDF preview source', metadata_mode=None, page_indexes=list(range(24)),
        )

    def test_pdf_layout_suggestion_cache_is_isolated_by_metadata_mode(self):
        from app.job_queue import save_job

        record = submit_job(
            'pdf_preview', b'%PDF preview source', 'sample.pdf', {},
            'user-a', connection=self.redis,
        )
        completed = load_job(record['job_id'], self.redis)
        completed['status'] = 'done'
        completed['result'] = {
            'pages': [{'index': 0}], 'requires_metadata_choice': True,
        }
        save_job(completed, self.redis)
        app = create_app()
        route = f"/api/v1/pdf/preview/jobs/{record['job_id']}/layout-suggestion"
        headers = {'X-Client-Key': 'user-a'}
        with patch('app.routes.redis_connection', return_value=self.redis), \
                patch('app.tasks.redis_connection', return_value=self.redis), \
                patch('app.tasks.optimize_pdf_layout', side_effect=lambda _source, metadata_mode, page_indexes: {
                    'confidence': 'high', 'source': metadata_mode,
                }):
            client = app.test_client()
            self.assertEqual(client.get(route, headers=headers).status_code, 422)
            self.assertEqual(client.get(route + '?metadata_mode=original', headers=headers).status_code, 202)
            execute_pdf_layout_suggestion(record['job_id'])
            original = client.get(route + '?metadata_mode=original', headers=headers)
            self.assertEqual(original.get_json()['suggestion']['source'], 'original')
            current_pending = client.get(route + '?metadata_mode=current', headers=headers)
            self.assertEqual(current_pending.status_code, 202)
            execute_pdf_layout_suggestion(record['job_id'])
            current = client.get(route + '?metadata_mode=current', headers=headers)
            self.assertEqual(current.get_json()['suggestion']['source'], 'current')

    def test_pdf_layout_suggestion_subset_invalidates_cached_analysis(self):
        from app.job_queue import save_job

        record = submit_job('pdf_preview', b'%PDF preview', 'subset.pdf', {},
                            'user-a', connection=self.redis)
        record['status'] = 'done'
        record['result'] = {
            'pages': [{'index': i} for i in range(3)],
            'layout_suggestion': {'confidence': 'high', 'page_slots': [0, 1, 2]},
            'layout_suggestion_mode': None,
            'layout_suggestion_page_indexes': [0, 1, 2],
            'layout_suggestion_status': 'done',
            'layout_suggestion_attempt': 1,
        }
        save_job(record, self.redis)
        with patch('app.routes.redis_connection', return_value=self.redis):
            response = create_app().test_client().get(
                f"/api/v1/pdf/preview/jobs/{record['job_id']}/layout-suggestion",
                query_string={'page_indexes': '[2,0]'},
                headers={'X-Client-Key': 'user-a'},
            )
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.get_json()['page_indexes'], [0, 2])
        result = load_job(record['job_id'], self.redis)['result']
        self.assertNotIn('layout_suggestion', result)
        self.assertGreater(result['layout_suggestion_attempt'], 1)
        self.assertEqual(result['layout_suggestion_page_indexes'], [0, 2])

    def _completed_layout_preview(self, page_count=3):
        from app.job_queue import save_job
        record = submit_job('pdf_preview', b'%PDF preview', 'subset.pdf', {},
                            'user-a', connection=self.redis)
        record['status'] = 'done'
        record['result'] = {'pages': [{'index': i} for i in range(page_count)],
                            'page_count': page_count}
        save_job(record, self.redis)
        return record, f"/api/v1/pdf/preview/jobs/{record['job_id']}/layout-suggestion"

    def test_layout_cache_upgrade_invalidates_old_high_and_low_suggestions(self):
        from app.job_queue import save_job
        record, route = self._completed_layout_preview(page_count=29)
        with patch('app.routes.redis_connection', return_value=self.redis), \
                patch.dict(os.environ, {
                    'PDF_LAYOUT_OPTIMIZE_RATE_LIMIT_PER_MINUTE': '20',
                    'PDF_LAYOUT_OPTIMIZER_MAX_BLANK_CELLS': '8',
                }):
            client = create_app().test_client()
            for version in (None, 'old-layout-version', '3-asymmetric-selection-blank8-outer-edges'):
                for confidence in ('high', 'low'):
                    with self.subTest(version=version, confidence=confidence):
                        record['result'].update({
                            'layout_suggestion': {'confidence': confidence, 'rows': 4, 'columns': 8},
                            'layout_suggestion_mode': None,
                            'layout_suggestion_page_indexes': list(range(29)),
                            'layout_suggestion_status': 'done',
                            'layout_suggestion_attempt': 1,
                            'layout_suggestion_max_blank_cells': 8,
                        })
                        if version is None:
                            record['result'].pop('layout_suggestion_algorithm_version', None)
                        else:
                            record['result']['layout_suggestion_algorithm_version'] = version
                        save_job(record, self.redis)
                        response = client.get(route, headers={'X-Client-Key': 'user-a'})
                        self.assertEqual(response.status_code, 202)
                        updated = load_job(record['job_id'], self.redis)['result']
                        self.assertNotIn('layout_suggestion', updated)
                        self.assertGreater(updated['layout_suggestion_attempt'], 1)

    def test_layout_cache_reuses_same_version_and_limit_but_invalidates_limit_changes(self):
        from app.services.pdf_layout_optimizer import PDF_LAYOUT_ALGORITHM_VERSION
        record, route = self._completed_layout_preview(page_count=29)
        with patch('app.routes.redis_connection', return_value=self.redis), \
                patch('app.tasks.redis_connection', return_value=self.redis), \
                patch('app.tasks.optimize_pdf_layout', return_value={'confidence': 'high'}) as optimize:
            client = create_app().test_client()
            last_attempt = 0
            for limit in ('4', '8', '4'):
                with patch.dict(os.environ, {'PDF_LAYOUT_OPTIMIZER_MAX_BLANK_CELLS': limit}):
                    self.assertEqual(client.get(route, headers={'X-Client-Key': 'user-a'}).status_code, 202)
                    result = load_job(record['job_id'], self.redis)['result']
                    self.assertEqual(result['layout_suggestion_algorithm_version'], PDF_LAYOUT_ALGORITHM_VERSION)
                    self.assertEqual(result['layout_suggestion_max_blank_cells'], int(limit))
                    self.assertGreater(result['layout_suggestion_attempt'], last_attempt)
                    last_attempt = result['layout_suggestion_attempt']
                    execute_pdf_layout_suggestion(record['job_id'], last_attempt)
                    cached = client.get(route, headers={'X-Client-Key': 'user-a'})
                    self.assertEqual(cached.status_code, 200)
                    self.assertEqual(cached.get_json()['status'], 'suggestion_ready')
                    self.assertEqual(load_job(record['job_id'], self.redis)['result']['layout_suggestion_attempt'], last_attempt)
            self.assertEqual(optimize.call_count, 3)

    def test_layout_version_switch_during_worker_discards_stale_result_and_callback(self):
        from app.job_queue import enqueue_pdf_layout_suggestion
        from app.services.pdf_layout_optimizer import PDF_LAYOUT_ALGORITHM_VERSION
        from app.tasks import mark_pdf_layout_suggestion_failed
        record, _route = self._completed_layout_preview(page_count=29)
        job_id = record['job_id']
        with patch('app.services.pdf_layout_optimizer.PDF_LAYOUT_ALGORITHM_VERSION', 'old-version'):
            old = enqueue_pdf_layout_suggestion(job_id, 'user-a', self.redis)
        old_attempt = old['result']['layout_suggestion_attempt']
        def upgrade_during_analysis(_source, metadata_mode, page_indexes):
            enqueue_pdf_layout_suggestion(job_id, 'user-a', self.redis)
            return {'confidence': 'high', 'rows': 4, 'columns': 8}
        with patch('app.tasks.redis_connection', return_value=self.redis), \
                patch('app.tasks.optimize_pdf_layout', side_effect=upgrade_during_analysis):
            execute_pdf_layout_suggestion(job_id, old_attempt)
        stale = SimpleNamespace(args=(job_id, old_attempt), id=f'{job_id}:layout-suggestion:{old_attempt}')
        mark_pdf_layout_suggestion_failed(stale, self.redis, RuntimeError, RuntimeError('old'), None)
        result = load_job(job_id, self.redis)['result']
        self.assertEqual(result['layout_suggestion_algorithm_version'], PDF_LAYOUT_ALGORITHM_VERSION)
        self.assertEqual(result['layout_suggestion_status'], 'queued')
        self.assertNotIn('layout_suggestion', result)
        self.assertGreater(result['layout_suggestion_attempt'], old_attempt)

    def test_layout_subset_rejects_invalid_input_without_enqueue(self):
        record, route = self._completed_layout_preview()
        with patch('app.routes.redis_connection', return_value=self.redis):
            client = create_app().test_client()
            for value in ('[]', '[0,0]', '[true]', '[1.0]', '[-1]', '[3]',
                          'null', '{}', '"0"', '[', '[0,"1"]'):
                with self.subTest(value=value):
                    response = client.get(route, query_string={'page_indexes': value},
                                          headers={'X-Client-Key': 'user-a'})
                    self.assertEqual(response.status_code, 422)
        self.assertEqual(self.redis.llen('rq:queue:pdf-layout-analysis'), 0)
        self.assertNotIn('layout_suggestion_attempt', load_job(record['job_id'], self.redis)['result'])

    def test_layout_subset_is_idempotent_and_low_evidence_cache_is_isolated(self):
        record, route = self._completed_layout_preview()
        with patch('app.routes.redis_connection', return_value=self.redis), \
                patch('app.tasks.redis_connection', return_value=self.redis), \
                patch('app.tasks.optimize_pdf_layout', return_value={
                    'confidence': 'low', 'reason': 'no seam',
                }) as optimize:
            client = create_app().test_client()
            def get(pages):
                return client.get(route, query_string={'page_indexes': pages},
                                  headers={'X-Client-Key': 'user-a'})
            self.assertEqual(get('[2,0]').status_code, 202)
            attempt = load_job(record['job_id'], self.redis)['result']['layout_suggestion_attempt']
            self.assertEqual(get('[0,2]').status_code, 202)
            self.assertEqual(load_job(record['job_id'], self.redis)['result']['layout_suggestion_attempt'], attempt)
            self.assertEqual(self.redis.llen('rq:queue:pdf-layout-analysis'), 1)
            execute_pdf_layout_suggestion(record['job_id'], attempt)
            cached = get('[0,2]')
            self.assertEqual(cached.get_json()['status'], 'insufficient_evidence')
            self.assertEqual(cached.get_json()['page_indexes'], [0, 2])
            self.assertEqual(get('[1,2]').status_code, 202)
            self.assertGreater(load_job(record['job_id'], self.redis)['result']['layout_suggestion_attempt'], attempt)
            optimize.assert_called_once_with(b'%PDF preview', metadata_mode=None, page_indexes=[0, 2])

    def test_layout_subset_switch_during_worker_discards_stale_success_and_failure(self):
        from app.job_queue import enqueue_pdf_layout_suggestion
        from app.tasks import mark_pdf_layout_suggestion_failed
        record, _route = self._completed_layout_preview()
        job_id = record['job_id']
        first = enqueue_pdf_layout_suggestion(job_id, 'user-a', self.redis, page_indexes=[0, 2])
        old_attempt = first['result']['layout_suggestion_attempt']
        def finish_old(_source, metadata_mode, page_indexes):
            self.assertEqual(page_indexes, [0, 2])
            enqueue_pdf_layout_suggestion(job_id, 'user-a', self.redis, page_indexes=[1, 2])
            return {'confidence': 'high', 'page_slots': [0, 2]}
        with patch('app.tasks.redis_connection', return_value=self.redis), \
                patch('app.tasks.optimize_pdf_layout', side_effect=finish_old) as optimize:
            execute_pdf_layout_suggestion(job_id, old_attempt)
            self.assertIsNone(execute_pdf_layout_suggestion(job_id, old_attempt))
            self.assertEqual(optimize.call_count, 1)
        stale = SimpleNamespace(args=(job_id, old_attempt), id=f'{job_id}:layout-suggestion:{old_attempt}')
        mark_pdf_layout_suggestion_failed(stale, self.redis, RuntimeError, RuntimeError('old'), None)
        result = load_job(job_id, self.redis)['result']
        self.assertEqual(result['layout_suggestion_page_indexes'], [1, 2])
        self.assertEqual(result['layout_suggestion_status'], 'queued')
        self.assertNotIn('layout_suggestion', result)
        self.assertGreater(result['layout_suggestion_attempt'], old_attempt)

    def test_layout_subset_cannot_analyze_empty_preview(self):
        _record, route = self._completed_layout_preview(page_count=0)
        with patch('app.routes.redis_connection', return_value=self.redis):
            response = create_app().test_client().get(route, headers={'X-Client-Key': 'user-a'})
        self.assertEqual(response.status_code, 422)
        self.assertEqual(self.redis.llen('rq:queue:pdf-layout-analysis'), 0)

    def test_pdf_layout_suggestion_rejects_when_analysis_queue_is_full(self):
        from app.job_queue import enqueue_pdf_layout_suggestion, save_job

        previews = []
        for index, user in enumerate(('user-a', 'user-b')):
            record = submit_job(
                'pdf_preview',
                f'%PDF preview {index}'.encode(),
                f'sample-{index}.pdf',
                {},
                user,
                connection=self.redis,
            )
            completed = load_job(record['job_id'], self.redis)
            completed['status'] = 'done'
            completed['finished_at'] = time.time()
            completed['result'] = {'pages': [{'index': 0}]}
            save_job(completed, self.redis)
            previews.append((completed, user))

        with patch.dict(os.environ, {'PDF_LAYOUT_QUEUE_MAX_PENDING': '1'}):
            enqueue_pdf_layout_suggestion(
                previews[0][0]['job_id'], previews[0][1], self.redis
            )
            with self.assertRaisesRegex(QueueRejected, '智能排版任务已排满'):
                enqueue_pdf_layout_suggestion(
                    previews[1][0]['job_id'], previews[1][1], self.redis
                )

    def test_stale_layout_failure_callback_does_not_overwrite_new_attempt(self):
        from app.job_queue import save_job
        from app.tasks import mark_pdf_layout_suggestion_failed

        record = submit_job(
            'pdf_preview',
            b'%PDF preview source',
            'sample.pdf',
            {},
            'user-a',
            connection=self.redis,
        )
        record['status'] = 'done'
        record['result'] = {
            'pages': [{'index': 0}],
            'layout_suggestion_status': 'queued',
            'layout_suggestion_attempt': 2,
        }
        save_job(record, self.redis)

        stale_job = type('Job', (), {
            'args': (record['job_id'], 1),
            'id': f"{record['job_id']}:layout-suggestion:1",
        })()
        mark_pdf_layout_suggestion_failed(
            stale_job,
            self.redis,
            RuntimeError,
            RuntimeError('old failure'),
            None,
        )

        refreshed = load_job(record['job_id'], self.redis)
        self.assertEqual(refreshed['result']['layout_suggestion_status'], 'queued')
        self.assertEqual(refreshed['result']['layout_suggestion_attempt'], 2)

    def test_pdf_preview_cancel_route_uses_client_owner_and_rejects_formal_jobs(self):
        allowed_preview = submit_job(
            'pdf_preview',
            b'%PDF allowed preview',
            'allowed.pdf',
            {},
            'preview-owner',
            connection=self.redis,
        )
        denied_preview = submit_job(
            'pdf_preview',
            b'%PDF denied preview',
            'denied.pdf',
            {},
            'another-owner',
            connection=self.redis,
        )
        formal_job = submit_job(
            'pdf_to_plt',
            b'%PDF formal job',
            'formal.pdf',
            {'rows': 1, 'columns': 1},
            'preview-owner',
            connection=self.redis,
        )

        app = create_app()
        with patch('app.routes.redis_connection', return_value=self.redis), \
                patch('app.job_queue.redis_connection', return_value=self.redis):
            client = app.test_client()
            allowed = client.delete(
                f"/api/v1/pdf/preview/jobs/{allowed_preview['job_id']}",
                headers={'X-Client-Key': 'preview-owner'},
            )
            denied = client.delete(
                f"/api/v1/pdf/preview/jobs/{denied_preview['job_id']}",
                headers={'X-Client-Key': 'preview-owner'},
            )
            wrong_type = client.delete(
                f"/api/v1/pdf/preview/jobs/{formal_job['job_id']}",
                headers={'X-Client-Key': 'preview-owner'},
            )

        self.assertEqual(allowed.status_code, 200)
        self.assertEqual(allowed.get_json()['status'], 'cancelled')
        self.assertEqual(denied.status_code, 403)
        self.assertEqual(wrong_type.status_code, 404)
        self.assertEqual(load_job(denied_preview['job_id'], self.redis)['status'], 'queued')
        self.assertEqual(load_job(formal_job['job_id'], self.redis)['status'], 'queued')

    def test_pdf_preview_cancel_route_returns_503_when_redis_is_unavailable(self):
        app = create_app()
        with patch('app.routes.load_job', side_effect=RedisError('unavailable')):
            response = app.test_client().delete(
                '/api/v1/pdf/preview/jobs/preview-job',
                headers={'X-Client-Key': 'preview-owner'},
            )

            self.assertEqual(response.status_code, 503)
            self.assertEqual(response.get_json()['status'], 'unavailable')

    def test_pdf_preview_exposes_embedded_roundtrip_layout(self):
        source = Path(self.temp_dir.name) / 'embedded-layout.pdf'
        source.write_bytes(b'%PDF generated')
        embedded_layout = {
            'version': 1,
            'rows': 4,
            'columns': 3,
            'order': 'row',
            'page_slots': list(range(12)),
            'crop_margins_mm': {
                'top': 10.0,
                'right': 10.0,
                'bottom': 10.0,
                'left': 10.0,
            },
            'drawing_width_mm': 663.15,
            'drawing_height_mm': 1508.15,
            'complete_layout': True,
        }
        pages = [{'index': index} for index in range(12)]

        with patch('app.tasks.update_job'), \
                patch('app.tasks.inspect_pdf', return_value=pages), \
                patch('app.tasks.read_pdf_layout_metadata', return_value=embedded_layout):
            result = _execute({
                'job_id': 'preview-layout',
                'job_type': 'pdf_preview',
                'input_path': str(source),
                'options': {},
            }, self.redis)

        self.assertEqual(result['rows'], 4)
        self.assertEqual(result['columns'], 3)
        self.assertEqual(result['embedded_layout'], embedded_layout)
        self.assertTrue(result['requires_metadata_choice'])

    def test_pdf_preview_does_not_expose_incomplete_roundtrip_layout(self):
        source = Path(self.temp_dir.name) / 'incomplete-layout.pdf'
        source.write_bytes(b'%PDF generated')
        embedded_layout = {
            'version': 1,
            'rows': 5,
            'columns': 7,
            'order': 'row',
            'page_slots': [0, 1] + [None] * 33,
            'crop_margins_mm': {
                'top': 10.0,
                'right': 10.0,
                'bottom': 10.0,
                'left': 10.0,
            },
            'drawing_width_mm': 1000.0,
            'drawing_height_mm': 1000.0,
            'complete_layout': False,
        }
        pages = [{'index': 0}, {'index': 1}]

        with patch('app.tasks.update_job'), \
                patch('app.tasks.inspect_pdf', return_value=pages), \
                patch('app.tasks.read_pdf_layout_metadata', return_value=embedded_layout):
            result = _execute({
                'job_id': 'preview-incomplete-layout',
                'job_type': 'pdf_preview',
                'input_path': str(source),
                'options': {},
            }, self.redis)

        self.assertEqual(result['rows'], 1)
        self.assertEqual(result['columns'], 2)
        self.assertNotIn('embedded_layout', result)
        self.assertTrue(result['requires_metadata_choice'])

    def test_large_pdf_preview_default_grid_stays_within_conversion_limits(self):
        source = Path(self.temp_dir.name) / 'large-preview.pdf'
        source.write_bytes(b'%PDF generated')
        pages = [{'index': index} for index in range(200)]

        with patch('app.tasks.update_job'), \
                patch('app.tasks.inspect_pdf', return_value=pages), \
                patch('app.tasks.read_pdf_layout_metadata', return_value=None):
            result = _execute({
                'job_id': 'large-preview-layout',
                'job_type': 'pdf_preview',
                'input_path': str(source),
                'options': {},
            }, self.redis)

        self.assertLessEqual(result['rows'], 24)
        self.assertLessEqual(result['columns'], 24)
        self.assertGreaterEqual(result['rows'] * result['columns'], len(pages))

    def test_pdf_preview_response_exposes_protected_editor_preview(self):
        record = submit_job(
            'pdf_preview',
            b'%PDF preview source',
            'sample.pdf',
            {},
            'user-a',
            connection=self.redis,
        )
        completed = load_job(record['job_id'], self.redis)
        completed['status'] = 'done'
        completed['result'] = {
            'pages': [{
                'index': 0,
                'label': '1',
                'editor_preview_name': f"{record['job_id']}-0-editor.png",
            }],
            'requires_metadata_choice': False,
        }
        preview_root = Path(completed['input_path']).parent / 'previews'
        preview_root.mkdir(exist_ok=True)
        (preview_root / f"{record['job_id']}-0.png").write_bytes(b'png')
        (preview_root / f"{record['job_id']}-0-editor.png").write_bytes(b'editor')
        from app.job_queue import save_job
        save_job(completed, self.redis)

        app = create_app()
        with patch('app.routes.redis_connection', return_value=self.redis), \
                patch('app.job_queue.redis_connection', return_value=self.redis):
            client = app.test_client()
            response = client.get(
                f"/api/v1/pdf/preview/jobs/{record['job_id']}",
                headers={'X-Client-Key': 'user-a'},
            )
            editor_path = response.get_json()['pages'][0]['editor_preview_path']
            allowed = client.get(editor_path, headers={'X-Client-Key': 'user-a'})
            denied = client.get(editor_path, headers={'X-Client-Key': 'user-b'})
            allowed.close()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(allowed.status_code, 200)
        self.assertEqual(denied.status_code, 403)

    def test_routes_accept_chinese_upload_filenames(self):
        app = create_app()
        with patch('app.routes.redis_connection', return_value=self.redis), \
                patch('app.job_queue.redis_connection', return_value=self.redis), \
                patch('app.routes.authorize_job', return_value={
                    'user_id': 1,
                    'request_id': 'chinese-name-request',
                }), \
                patch('app.routes.commit_conversion', return_value={'success': True}):
            client = app.test_client()
            plt_response = client.post(
                '/api/v1/plt/jobs',
                headers={'X-Client-Key': 'chinese-name-plt'},
                data={
                    'original_filename': '春季 纸样.plt',
                    'file': (io.BytesIO(b'IN;PU0,0;PD1016,1016;'), 'tmp.plt'),
                },
            )
            pdf_response = client.post(
                '/api/v1/pdf/preview',
                headers={'X-Client-Key': 'chinese-name-pdf'},
                data={'file': (io.BytesIO(valid_upload_pdf()), '纸样.pdf')},
            )

        self.assertEqual(plt_response.status_code, 200)
        self.assertEqual(pdf_response.status_code, 200)
        record = load_job(plt_response.get_json()['job_id'], self.redis)
        self.assertEqual(record['filename'], '春季 纸样.plt')

    def test_pdf_job_prefers_original_filename_over_temporary_upload_name(self):
        app = create_app()
        with patch('app.routes.redis_connection', return_value=self.redis), \
                patch('app.job_queue.redis_connection', return_value=self.redis), \
                patch('app.routes.authorize_job', return_value={
                    'user_id': 1,
                    'request_id': 'pdf-original-name-request',
                }), \
                patch('app.routes.commit_conversion', return_value={'success': True}):
            response = app.test_client().post(
                '/api/v1/pdf/jobs',
                data={
                    'original_filename': '春季 纸样.v1.pdf',
                    'file': (io.BytesIO(valid_upload_pdf()), 'tmp_upload.pdf'),
                },
            )

        self.assertEqual(response.status_code, 200)
        record = load_job(response.get_json()['job_id'], self.redis)
        self.assertEqual(record['filename'], '春季 纸样.v1.pdf')
        with patch('app.tasks.redis_connection', return_value=self.redis), \
                patch('app.tasks.convert_pdf_to_plt', return_value=(b'IN;SP0;', {})):
            result = execute_job(record['job_id'])
        self.assertEqual(result['filename'], '春季 纸样.v1.plt')
        self.assertEqual(Path(result['result_path']).name, '春季 纸样.v1.plt')

    def test_safe_uploaded_filename_preserves_unicode_and_removes_paths(self):
        self.assertEqual(safe_uploaded_filename('纸样.plt'), '纸样.plt')
        self.assertEqual(safe_uploaded_filename('春季 连衣裙 01.PLT'), '春季 连衣裙 01.plt')
        self.assertEqual(safe_uploaded_filename('../../裙子.v1.plt'), '裙子.v1.plt')
        self.assertEqual(safe_uploaded_filename('..\\..\\裙子.plt'), '裙子.plt')
        self.assertEqual(safe_uploaded_filename('.plt'), 'upload.plt')
        self.assertLessEqual(len(safe_uploaded_filename('🧵' * 100 + '.plt').encode('utf-8')), 255)

    def test_plt_preview_rejects_extension_that_only_sanitizes_to_plt(self):
        app = create_app()
        with patch('app.routes.redis_connection', return_value=self.redis), \
                patch('app.job_queue.redis_connection', return_value=self.redis):
            response = app.test_client().post(
                '/api/v1/plt/preview',
                headers={'X-Client-Key': 'invalid-preview-extension'},
                data={'file': (io.BytesIO(b'IN;PU0,0;PD1016,1016;'), 'sample.p-l-t')},
            )

        self.assertEqual(response.status_code, 415)
        self.assertIn('只支持', response.get_json()['error'])

    def test_routes_reject_non_finite_numeric_options(self):
        app = create_app()
        with patch('app.routes.redis_connection', return_value=self.redis), \
                patch('app.job_queue.redis_connection', return_value=self.redis), \
                patch('app.routes.authorize_job', return_value={
                    'user_id': 1,
                    'request_id': 'invalid-number-request',
                }), \
                patch('app.routes.release_conversion'):
            client = app.test_client()
            response = client.post(
                '/api/v1/plt/jobs',
                headers={'X-Client-Key': 'invalid-number'},
                data={
                    'file': (io.BytesIO(b'IN;PU0,0;PD1016,1016;'), 'sample.plt'),
                    'margin_mm': 'NaN',
                },
            )

        self.assertEqual(response.status_code, 422)
        self.assertIn('margin_mm', response.get_json()['error'])

    def test_render_options_distinguish_empty_disabled_page_list(self):
        options = parse_render_options({
            'enabled_pages': '[0, 1]',
            'disabled_pages': '[]',
        })

        self.assertEqual(options['enabled_pages'], [0, 1])
        self.assertEqual(options['disabled_pages'], [])

    def test_plt_render_options_rejects_infinite_and_fractional_page_indexes(self):
        for key in ('enabled_pages', 'disabled_pages'):
            for raw in ('[1e309]', '[1.9]', '[false]'):
                with self.subTest(key=key, raw=raw):
                    with self.assertRaisesRegex(ValueError, key):
                        parse_render_options({key: raw})

    def test_plt_job_rejects_infinite_page_index_with_422(self):
        app = create_app()
        with patch('app.routes.redis_connection', return_value=self.redis), \
                patch('app.job_queue.redis_connection', return_value=self.redis), \
                patch('app.routes.authorize_job', return_value={
                    'user_id': 1,
                    'request_id': 'invalid-page-request',
                }), \
                patch('app.routes.release_conversion'):
            response = app.test_client().post(
                '/api/v1/plt/jobs',
                headers={'X-Client-Key': 'invalid-page'},
                data={
                    'file': (io.BytesIO(b'IN;PU0,0;PD1016,1016;'), 'sample.plt'),
                    'enabled_pages': '[1e309]',
                },
            )
        self.assertEqual(response.status_code, 422)
        self.assertIn('enabled_pages', response.get_json()['error'])

    def test_pdf_route_strictly_rejects_invalid_crop_options(self):
        app = create_app()
        with patch('app.routes.redis_connection', return_value=self.redis), \
                patch('app.job_queue.redis_connection', return_value=self.redis), \
                patch('app.routes.authorize_job', return_value={
                    'user_id': 1,
                    'request_id': 'invalid-crop-request',
                }), \
                patch('app.routes.release_conversion'):
            client = app.test_client()
            for value in ('abc', '-1', 'NaN'):
                response = client.post(
                    '/api/v1/pdf/jobs',
                    headers={'X-Client-Key': 'invalid-crop'},
                    data={
                        'file': (io.BytesIO(b'%PDF'), 'sample.pdf'),
                        'crop_left_mm': value,
                    },
                )
                self.assertEqual(response.status_code, 422)
                self.assertIn('crop_left_mm', response.get_json()['error'])

    def test_pdf_render_options_only_accept_quarter_turn_rotation(self):
        self.assertEqual(parse_pdf_render_options({'output_rotation': '90'})['output_rotation'], 90)
        self.assertEqual(parse_pdf_render_options({})['output_rotation'], 0)
        for value in ('45', '-90', 'abc'):
            with self.assertRaisesRegex(ValueError, 'output_rotation'):
                parse_pdf_render_options({'output_rotation': value})

    def test_pdf_render_options_rejects_json_strings_as_page_lists(self):
        for key in ('enabled_pages', 'page_slots'):
            with self.subTest(key=key):
                with self.assertRaisesRegex(ValueError, key):
                    parse_pdf_render_options({key: '"12"'})

    def test_pdf_render_options_rejects_infinite_page_indexes(self):
        for key in ('enabled_pages', 'page_slots'):
            with self.subTest(key=key):
                with self.assertRaisesRegex(ValueError, key):
                    parse_pdf_render_options({key: '[1e309]'})

    def test_pdf_render_options_rejects_fractional_and_boolean_page_indexes(self):
        for key in ('enabled_pages', 'page_slots'):
            for raw in ('[1.9]', '[false]'):
                with self.subTest(key=key, raw=raw):
                    with self.assertRaisesRegex(ValueError, key):
                        parse_pdf_render_options({key: raw})

    def test_rejects_unit_scale_too_large_for_float_conversion(self):
        with self.assertRaisesRegex(ValueError, 'units_per_inch'):
            parse_units_per_inch({'units_per_inch': '1' + '0' * 309})

        app = create_app()
        with patch('app.routes.enforce_rate_limit'):
            response = app.test_client().post(
                '/api/v1/plt/preview',
                data={
                    'file': (io.BytesIO(b'IN;PU0,0;PD1016,1016;'), 'sample.plt'),
                    'units_per_inch': '1' + '0' * 309,
                },
                content_type='multipart/form-data',
            )
        self.assertEqual(response.status_code, 422)
        self.assertIn('units_per_inch', response.get_json()['error'])

    def test_pdf_render_options_default_to_one_mm_export_line_width(self):
        self.assertEqual(parse_pdf_render_options({})['line_width_mm'], 1.0)

    def test_route_cancels_job_and_forwards_commit_balance_rejection(self):
        app = create_app()
        with patch('app.routes.redis_connection', return_value=self.redis), \
                patch('app.job_queue.redis_connection', return_value=self.redis), \
                patch('app.routes.authorize_job', return_value={
                    'user_id': 42,
                    'request_id': 'commit-rejected-request',
                }), \
                patch('app.routes.commit_conversion', side_effect=BillingRejected(
                    '布豆余额不足',
                    400,
                    {'required_points': 50, 'current_balance': 20},
                )), \
                patch('app.routes.release_conversion') as release:
            client = app.test_client()
            response = client.post(
                '/api/v1/plt/jobs',
                data={'file': (io.BytesIO(b'IN;PU0,0;PD1016,1016;'), 'sample.plt')},
            )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.get_json()['required_points'], 50)
        self.assertEqual(response.get_json()['current_balance'], 20)
        job_ids = self.redis.keys('plt-converter:job:*')
        self.assertEqual(len(job_ids), 1)
        job_id = job_ids[0].decode().rsplit(':', 1)[-1]
        self.assertEqual(load_job(job_id, self.redis)['status'], 'cancelled')
        release.assert_called_once_with(42, 'commit-rejected-request', job_id)


if __name__ == '__main__':
    unittest.main()

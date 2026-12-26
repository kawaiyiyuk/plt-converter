import errno
import hashlib
import json
import os
import tempfile
import time
import unittest
from http.client import IncompleteRead
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import fakeredis
from rq import Queue
from rq.job import Job, JobStatus
from rq.timeouts import JobTimeoutException

from app import billing, create_app, job_queue as queue, tasks
from test_job_queue import MemoryLock, valid_upload_pdf
import worker


class MixedConversionQueueTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.redis = fakeredis.FakeRedis()
        self.redis.lock = lambda *args, **kwargs: MemoryLock()
        self.enterContext(patch.dict(os.environ, {
            'PLT_TEMP_FOLDER': folder.name,
            'PLT_JOB_RETENTION_SECONDS': '1800',
            'PLT_QUEUE_MAX_PENDING': '20',
            'PLT_USER_MAX_ACTIVE_JOBS': '2',
            'PLT_JOB_TIMEOUT_SECONDS': '90',
            'PDF_TO_PDF_JOB_TIMEOUT_SECONDS': '210',
        }))
        self.enterContext(patch.object(tasks, 'redis_connection', return_value=self.redis))
        self.release = self.enterContext(patch.object(tasks, 'release_conversion', return_value=True))
        self.commit = self.enterContext(patch.object(tasks, 'commit_conversion'))
        self.clock = self.enterContext(patch('time.time', return_value=time.time()))

    def submit(self, request_id='last', method='free', owner='user:1', status=None):
        return queue.submit_job(
            'plt_to_pdf', b'IN;PU0,0;PD1016,1016;', 'sample.plt',
            {'units_per_inch': 1016, 'paper_size': 'A4', 'orientation': 'portrait',
             'margin_mm': 10, 'line_width_mm': 0.265, 'single_page_output': False,
             'show_page_number': True, 'enabled_pages': [0]},
            owner, connection=self.redis,
            billing_request_id=request_id, billing_access_method=method, billing_status=status,
        )

    def confirm(self, record):
        return queue.confirm_job_billing(record['job_id'], record['user_key'], self.redis)

    def test_confirmation_at_wait_deadline_runs_once_and_publishes_file_size(self):
        record = self.submit()
        rq_queue = queue.conversion_queue(self.redis)
        job = Job.fetch(record['rq_job_id'], self.redis)
        rq_queue.remove(job.id)
        clock = SimpleNamespace(time=time.time, monotonic=iter([0, 60]).__next__)

        def confirm_before_first_lock(job_id, connection):
            self.confirm(record)
            return queue.acquire_job_lock(job_id, connection)

        with patch.object(tasks, 'time', clock), \
                patch.object(tasks, 'acquire_job_lock', side_effect=confirm_before_first_lock), \
                patch.object(tasks, '_execute', wraps=tasks._execute) as run:
            self.assertTrue(worker.worker_for_role(self.redis, 'conversion').perform_job(job, rq_queue))
        run.assert_called_once()
        completed = queue.load_job(record['job_id'], self.redis)
        self.assertEqual(completed['status'], 'done')
        self.commit.assert_called_once_with(1, 'last', record['job_id'], completed=True)
        self.release.assert_not_called()

        with patch('app.routes.owned_job', return_value=completed):
            client = create_app().test_client()
            response = client.get(f"/api/v1/plt/jobs/{record['job_id']}")
            self.assertEqual(response.status_code, 200)
            pay = response.get_json()
            with client.get(pay['pdf_path']) as output:
                self.assertEqual(output.status_code, 200)
                self.assertEqual(pay['result_size_bytes'], len(output.data))
            self.assertEqual(pay['result_size_bytes'], completed['result_size_bytes'])

    def test_work_horse_exit_frees_the_active_slot_and_releases_billing_once(self):
        record = self.confirm(self.submit())
        rq_queue = queue.conversion_queue(self.redis)
        job = Job.fetch(record['rq_job_id'], self.redis)
        rq_queue.remove(job.id)
        current_worker = worker.worker_for_role(self.redis, 'conversion')
        current_worker.prepare_job_execution(job, True)
        with patch.object(tasks, '_execute', side_effect=SystemExit(9)):
            with self.assertRaises(SystemExit):
                tasks.execute_job(record['job_id'])
        with patch.object(current_worker, 'wait_for_horse', return_value=(9999, 9, None)):
            current_worker.monitor_work_horse(job, rq_queue)

        failed = queue.load_job(record['job_id'], self.redis)
        self.assertEqual(job.get_status(), JobStatus.FAILED)
        self.assertEqual(failed['status'], 'failed')
        self.assertTrue(failed['billing_released'])
        self.assertFalse(self.redis.sismember('plt-converter:user-jobs:user:1', record['job_id']))
        tasks.reconcile_finalizing_jobs(self.redis)
        self.release.assert_called_once_with(1, 'last', record['job_id'])
        self.commit.assert_not_called()

    def test_work_horse_exit_keeps_a_saved_output_for_normal_billing_finalization(self):
        record = self.confirm(self.submit())
        rq_queue = queue.conversion_queue(self.redis)
        job = Job.fetch(record['rq_job_id'], self.redis)
        rq_queue.remove(job.id)
        current_worker = worker.worker_for_role(self.redis, 'conversion')
        current_worker.prepare_job_execution(job, True)
        with patch.object(tasks, 'finalize_ready_conversion_job', side_effect=SystemExit(9)):
            with self.assertRaises(SystemExit):
                tasks.execute_job(record['job_id'])
        with patch.object(current_worker, 'wait_for_horse', return_value=(9999, 9, None)):
            current_worker.monitor_work_horse(job, rq_queue)

        saved = queue.load_job(record['job_id'], self.redis)
        self.assertEqual(saved['status'], 'finalizing')
        self.assertEqual(saved['result_size_bytes'], Path(saved['result_path']).stat().st_size)
        self.assertEqual(tasks.reconcile_finalizing_jobs(self.redis), 1)
        self.assertEqual(queue.load_job(record['job_id'], self.redis)['status'], 'done')
        self.commit.assert_called_once_with(1, 'last', record['job_id'], completed=True)
        self.release.assert_not_called()

    def test_sweep_recovers_rq_terminal_state_left_by_missing_exit_handler(self):
        record = self.confirm(self.submit())
        rq_queue = queue.conversion_queue(self.redis)
        job = Job.fetch(record['rq_job_id'], self.redis)
        rq_queue.remove(job.id)
        job.set_status(JobStatus.FAILED)
        queue.update_job(record['job_id'], self.redis, status='processing')

        tasks.reconcile_finalizing_jobs(self.redis)
        failed = queue.load_job(record['job_id'], self.redis)
        self.assertEqual(failed['status'], 'failed')
        self.assertTrue(failed['billing_released'])
        self.assertFalse(self.redis.sismember('plt-converter:user-jobs:user:1', record['job_id']))
        self.release.assert_called_once_with(1, 'last', record['job_id'])
        self.commit.assert_not_called()

    def test_queued_cancel_expires_rq_job_and_removes_registry_member(self):
        record = self.confirm(self.submit())
        job_id, rq_job_id = record['job_id'], record['rq_job_id']
        cancelled = queue.cancel_job(job_id, record['user_key'], connection=self.redis)
        rq_queue = queue.conversion_queue(self.redis)
        self.assertEqual(cancelled['status'], 'cancelled')
        self.assertEqual(Job.fetch(rq_job_id, self.redis).get_status(), JobStatus.CANCELED)
        self.assertNotIn(rq_job_id, rq_queue.job_ids)
        self.assertNotIn(rq_job_id, rq_queue.canceled_job_registry.get_job_ids())
        self.assertGreater(self.redis.ttl(Job.key_for(rq_job_id)), 0)
        self.assertLessEqual(self.redis.ttl(Job.key_for(rq_job_id)), 1800)

    def test_unconfirmed_billing_reply_keeps_output_for_a_same_job_retry(self):
        def http_reply(body):
            response = MagicMock()
            response.__enter__.return_value.status = 200
            read = response.__enter__.return_value.read
            if isinstance(body, Exception):
                read.side_effect = body
            else:
                read.return_value = body
            return response

        for index, body in enumerate((
            b'{"data":', b'', b'{"data":{"success":false}}',
            b'{"code":409,"data":{"success":true}}', IncompleteRead(b'{"data":', 10),
        ), 1):
            with self.subTest(body=body):
                record = self.confirm(self.submit(request_id=f'body-{index}', owner=f'user:{index}'))
                rq_queue = queue.conversion_queue(self.redis)
                job = Job.fetch(record['rq_job_id'], self.redis)
                rq_queue.remove(job.id)
                confirmed = b'{"code":200,"data":{"success":true,"idempotent":true,"expires_at":null}}'
                with patch.dict(os.environ, {'WX_BACKEND_URL': 'http://offline.invalid',
                                             'CONVERSION_SERVICE_TOKEN': 'offline'}), \
                        patch.object(tasks, 'commit_conversion', billing.commit_conversion), \
                        patch.object(billing, 'urlopen', side_effect=[http_reply(body), http_reply(confirmed)]) as send:
                    worker.worker_for_role(self.redis, 'conversion').perform_job(job, rq_queue)
                    saved = queue.load_job(record['job_id'], self.redis)
                    self.assertEqual(saved['status'], 'finalizing')
                    self.assertEqual(saved['result_size_bytes'], Path(saved['result_path']).stat().st_size)
                    self.assertEqual(tasks.reconcile_finalizing_jobs(self.redis), 1)
                    payloads = [json.loads(call.args[0].data) for call in send.call_args_list]
                    self.assertEqual(len(payloads), 2)
                    self.assertEqual(payloads[0], payloads[1])
                    self.assertTrue(payloads[0]['completed'])
                    self.assertEqual(payloads[0]['job_id'], record['job_id'])
                self.assertEqual(queue.load_job(record['job_id'], self.redis)['status'], 'done')
        self.release.assert_not_called()

    def test_finalization_rejects_same_size_damage_and_recovers_a_lost_completion_reply(self):
        for previous_commit in (False, True):
            with self.subTest(previous_commit=previous_commit):
                record = self.confirm(self.submit(request_id=f'damaged:{previous_commit}'))
                job_id = record['job_id']
                previous = self.commit.call_count
                if previous_commit:
                    with patch.object(tasks, 'commit_conversion',
                                      side_effect=billing.BillingRejected('lost reply', 503)) as lost:
                        tasks.execute_job(job_id)
                    lost.assert_called_once_with(1, record['billing_request_id'], job_id, completed=True)
                else:
                    with patch.object(tasks, 'finalize_ready_conversion_job', return_value=None):
                        tasks.execute_job(job_id)
                saved = queue.load_job(job_id, self.redis)
                self.assertEqual(saved['status'], 'finalizing')
                output = Path(saved['result_path'])
                data = output.read_bytes()
                output.write_bytes(bytes([data[0] ^ 1]) + data[1:])
                self.assertEqual(output.stat().st_size, saved['result_size_bytes'])

                self.assertEqual(tasks.reconcile_finalizing_jobs(self.redis), 0)
                final = queue.load_job(job_id, self.redis)
                self.assertEqual(final['status'], 'failed')
                self.assertIn('不完整', final['error'])
                self.assertTrue(final['billing_released'])
                self.assertEqual(self.commit.call_count, previous)
                self.release.assert_called_with(1, record['billing_request_id'], job_id,
                                                rollback_completed=True)
        self.assertEqual(self.release.call_count, 2)

    def test_transient_result_read_error_keeps_saved_job_and_original_reservation(self):
        for stage in ('stat', 'open', 'digest'):
            with self.subTest(stage=stage):
                record = self.confirm(self.submit(request_id=f'temporary:{stage}'))
                job_id = record['job_id']
                output = Path(record['input_path']).with_name('sample.pdf')
                real_stat, real_open, real_digest = Path.stat, Path.open, hashlib.file_digest

                def fail_verification(path_or_file, *args, **kwargs):
                    path = Path(path_or_file.name) if stage == 'digest' else path_or_file
                    mode = args[0] if args else kwargs.get('mode', 'r')
                    if path == output and not (stage == 'open' and mode == 'wb'):
                        raise OSError(errno.EIO, 'temporary result read failure')
                    original = {'stat': real_stat, 'open': real_open, 'digest': real_digest}[stage]
                    return original(path_or_file, *args, **kwargs)

                subject, attr = (hashlib, 'file_digest') if stage == 'digest' else (Path, stage)
                with patch.object(tasks, '_execute', wraps=tasks._execute) as render:
                    with patch.object(subject, attr, autospec=True, side_effect=fail_verification):
                        tasks.execute_job(job_id)
                        saved = queue.load_job(job_id, self.redis)
                        self.assertEqual(saved['status'], 'finalizing')
                        self.assertGreater(saved['result_size_bytes'], 0)
                        self.assertEqual(saved['retry_count'], 0)
                        self.assertEqual(saved['rq_job_id'], record['rq_job_id'])
                        self.assertTrue(self.redis.sismember('plt-converter:user-jobs:user:1', job_id))
                        with patch('app.routes.owned_job', return_value=saved), create_app().test_client() as client:
                            reply = client.get(f'/api/v1/plt/jobs/{job_id}')
                            self.assertEqual(reply.status_code, 503)
                        self.commit.assert_not_called()
                        self.release.assert_not_called()
                    self.assertEqual(tasks.reconcile_finalizing_jobs(self.redis), 1)
                    render.assert_called_once()
                self.commit.assert_called_once_with(1, record['billing_request_id'], job_id, completed=True)
                self.commit.reset_mock()
                self.release.assert_not_called()
                final = queue.load_job(job_id, self.redis)
                self.assertEqual(final['status'], 'done')
                self.assertEqual(final['result_size_bytes'], output.stat().st_size)

    def test_legacy_finalizing_result_without_digest_or_size_can_be_recovered(self):
        record = self.confirm(self.submit(request_id='old-output'))
        job_id = record['job_id']
        output = Path(record['input_path']).with_name('old.pdf')
        output.write_bytes(b'%PDF-1.4\n%%EOF')
        queue.update_job(job_id, self.redis, status='finalizing', result_path=str(output), result_size_bytes=0)
        with patch.object(Path, 'open', side_effect=OSError(errno.EIO, 'temporary open failure')):
            with self.assertRaises(billing.BillingRejected) as raised:
                tasks.finalize_ready_conversion_job(job_id, self.redis)
        self.assertEqual(raised.exception.status_code, 503)
        self.assertEqual(queue.load_job(job_id, self.redis)['status'], 'finalizing')
        self.commit.assert_not_called()
        self.release.assert_not_called()

        final = tasks.finalize_ready_conversion_job(job_id, self.redis)
        self.assertEqual(final['status'], 'done')
        self.assertEqual(final['result_size_bytes'], output.stat().st_size)
        self.commit.assert_called_once_with(1, 'old-output', job_id, completed=True)

    def test_missing_or_damaged_output_during_completion_ack_is_rolled_back(self):
        for damage in ('missing', 'same-length'):
            with self.subTest(damage=damage):
                record = self.confirm(self.submit(request_id=damage))
                job_id = record['job_id']
                output = Path(record['input_path']).with_name('sample.pdf')

                def commit_and_damage(*args, **kwargs):
                    data = output.read_bytes()
                    if damage == 'missing':
                        output.unlink()
                    else:
                        output.write_bytes(bytes([data[0] ^ 1]) + data[1:])
                    return True

                self.commit.side_effect = commit_and_damage
                self.assertIsNone(tasks.execute_job(job_id))
                self.commit.assert_called_once_with(1, damage, job_id, completed=True)
                self.release.assert_called_once_with(1, damage, job_id, rollback_completed=True)
                failed = queue.load_job(job_id, self.redis)
                self.assertEqual(failed['status'], 'failed')
                self.assertTrue(failed['billing_released'])
                self.assertEqual(tasks.reconcile_finalizing_jobs(self.redis), 0)
                self.commit.reset_mock()
                self.release.reset_mock()

    def test_transient_output_error_during_completion_ack_keeps_one_billable_job(self):
        record = self.confirm(self.submit(request_id='ack-read-error'))
        job_id = record['job_id']
        output = Path(record['input_path']).with_name('sample.pdf')
        verified_completions = set()
        counted_completions = []

        def complete_once(user_id, request_id, completed_job_id, *, completed):
            self.assertTrue(completed)
            identity = (user_id, request_id, completed_job_id)
            if identity not in verified_completions:
                verified_completions.add(identity)
                counted_completions.append(identity)
            return {'success': True}

        stat = Path.stat

        def fail_read_after_ack(path, *args, **kwargs):
            if path == output and counted_completions:
                raise OSError(errno.EIO, 'temporary post-ack read failure')
            return stat(path, *args, **kwargs)

        self.commit.side_effect = complete_once
        with patch.object(tasks, '_execute', wraps=tasks._execute) as render:
            with patch.object(Path, 'stat', fail_read_after_ack):
                tasks.execute_job(job_id)
                saved = queue.load_job(job_id, self.redis)
                self.assertEqual(saved['status'], 'finalizing')
                self.assertEqual(saved['retry_count'], 0)
                self.release.assert_not_called()
                self.commit.assert_called_once_with(1, 'ack-read-error', job_id, completed=True)
            self.assertEqual(tasks.reconcile_finalizing_jobs(self.redis), 1)
            render.assert_called_once()
        self.assertEqual(queue.load_job(job_id, self.redis)['status'], 'done')
        self.assertEqual(counted_completions, [(1, 'ack-read-error', job_id)])
        self.assertEqual(self.commit.call_count, 2)
        self.release.assert_not_called()

    def test_work_horse_exit_during_retry_does_not_publish_half_written_attempt(self):
        record = self.confirm(self.submit())
        rq_queue = queue.conversion_queue(self.redis)
        job = Job.fetch(record['rq_job_id'], self.redis)
        rq_queue.remove(job.id)
        current_worker = worker.worker_for_role(self.redis, 'conversion')
        current_worker.prepare_job_execution(job, True)
        enqueue_call = Queue.enqueue_call

        def interrupt_before_exec(queue_instance, *args, **kwargs):
            enqueue_call(queue_instance, *args, **kwargs)
            raise SystemExit(9)

        with patch.object(tasks, '_execute', side_effect=TimeoutError('soft timeout')), \
                patch.object(Queue, 'enqueue_call', autospec=True, side_effect=interrupt_before_exec):
            with self.assertRaises(SystemExit):
                tasks.execute_job(record['job_id'])
        pending = queue.load_job(record['job_id'], self.redis)
        self.assertEqual(pending['rq_job_id'], job.id)
        self.assertFalse(self.redis.exists(Job.key_for(f"{record['job_id']}:1")))
        with patch.object(current_worker, 'wait_for_horse', return_value=(9999, 9, None)):
            current_worker.monitor_work_horse(job, rq_queue)
        self.assertEqual(queue.load_job(record['job_id'], self.redis)['status'], 'failed')
        self.assertFalse(self.redis.sismember('plt-converter:user-jobs:user:1', record['job_id']))
        self.release.assert_called_once_with(1, 'last', record['job_id'])
        self.commit.assert_not_called()

    def test_sweep_rechecks_missing_retry_under_lock_before_failing_it(self):
        for index, arrived in enumerate((True, False), 1):
            with self.subTest(arrived=arrived):
                record = self.confirm(self.submit(request_id=f'retry-{index}', owner=f'user:{index}'))
                job_id = record['job_id']
                retry_id = f'{job_id}:1'
                queue.update_job(job_id, self.redis, retry_count=1, rq_job_id=retry_id)

                def acquire_after_retry_arrives(task_id, connection):
                    if task_id == job_id and arrived:
                        queue.conversion_queue(connection).enqueue_call(
                            'app.tasks.execute_job', args=(job_id,), job_id=retry_id,
                        )
                    return queue.acquire_job_lock(task_id, connection)

                with patch.object(tasks, 'acquire_job_lock', side_effect=acquire_after_retry_arrives):
                    tasks.reconcile_finalizing_jobs(self.redis)
                self.assertEqual(queue.load_job(job_id, self.redis)['status'], 'queued' if arrived else 'failed')
                self.assertEqual(self.redis.sismember(f'plt-converter:user-jobs:user:{index}', job_id), arrived)
        self.release.assert_called_once_with(2, 'retry-2', job_id)
        self.commit.assert_not_called()

    def test_downloads_reject_truncated_outputs_and_allow_retry_after_restoring_bytes(self):
        client = create_app().test_client()
        for kind, path, content in (
            ('plt_to_pdf', '/api/v1/plt/files/test.pdf', b'%PDF-1.7\n%%EOF'),
            ('pdf_to_pdf', '/api/v1/pdf/repage/files/test.pdf', b'%PDF-1.7\n%%EOF'),
            ('pdf_to_plt', '/api/v1/pdf/files/test.plt', b'IN;PU0,0;PD30,30;'),
        ):
            with self.subTest(kind=kind):
                output = Path(os.environ['PLT_TEMP_FOLDER']) / Path(path).name
                output.write_bytes(content[:-3])
                record = {
                    'job_type': kind, 'status': 'done', 'result_path': str(output),
                    'result_size_bytes': len(content),
                }
                with patch('app.routes.owned_job', return_value=record), \
                        patch('app.routes.attachment_user_key', return_value='user:1'):
                    with client.get(path) as response:
                        self.assertEqual(response.status_code, 404)
                        self.assertIn('不完整', response.get_json()['error'])
                    output.write_bytes(content)
                    with client.get(path) as response:
                        self.assertEqual(response.status_code, 200)
                        self.assertEqual(response.data, content)
                    record.pop('result_size_bytes')
                    with client.get(path) as response:
                        self.assertEqual(response.status_code, 200)
                        self.assertEqual(response.data, content)

    def test_all_conversion_statuses_publish_digest_of_the_generated_bytes(self):
        client = create_app().test_client()
        pdf = valid_upload_pdf()
        for kind, prefix, source, name, path_key in (
            ('plt_to_pdf', '/api/v1/plt/jobs/', b'IN;PU0,0;PD1016,1016;', 'sample.plt', 'pdf_path'),
            ('pdf_to_plt', '/api/v1/pdf/jobs/', pdf, 'sample.pdf', 'plt_path'),
            ('pdf_to_pdf', '/api/v1/pdf/repage/jobs/', pdf, 'sample.pdf', 'pdf_path'),
        ):
            with self.subTest(kind=kind):
                record = self.confirm(queue.submit_job(
                    kind, source, name, {'paper_size': 'A4'}, 'user:1', connection=self.redis,
                    billing_request_id=kind, billing_access_method='free',
                ))
                job_id = record['job_id']
                rq_queue = queue.conversion_queue(self.redis)
                job = Job.fetch(record['rq_job_id'], self.redis)
                rq_queue.remove(job.id)
                self.assertTrue(worker.worker_for_role(self.redis, 'conversion').perform_job(job, rq_queue))
                completed = queue.load_job(job_id, self.redis)
                self.assertEqual(completed['status'], 'done')
                with patch('app.routes.owned_job', return_value=completed):
                    with patch('app.job_queue.hashlib.file_digest') as hash_file:
                        with client.get(prefix + job_id) as response:
                            self.assertEqual(response.status_code, 200)
                            status = response.get_json()
                        hash_file.assert_not_called()
                    with client.get(status[path_key]) as downloaded:
                        self.assertEqual(downloaded.status_code, 200)
                        content = downloaded.data
                self.assertEqual(status['result_size_bytes'], len(content))
                self.assertEqual(status['result_sha1'], hashlib.sha1(content, usedforsecurity=False).hexdigest())
                self.assertEqual(status['result_sha1'], completed['result']['result_sha1'])
                middle = len(content) // 2
                altered = content[:middle] + bytes([content[middle] ^ 0xff]) + content[middle + 1:]
                self.assertEqual(len(content), len(altered))
                self.assertNotEqual(status['result_sha1'], hashlib.sha1(altered, usedforsecurity=False).hexdigest())
                output = Path(completed['result_path'])
                output.write_bytes(altered)
                with patch('app.routes.owned_job', return_value=completed):
                    with client.get(status[path_key]) as corrupted:
                        self.assertEqual(corrupted.status_code, 404)
                    output.write_bytes(content)
                    with client.get(status[path_key]) as restored:
                        self.assertEqual(restored.status_code, 200)
                        self.assertEqual(restored.data, content)

    def assert_indexes(self, record):
        owner, job_id = record['user_key'], record['job_id']
        for key in (
            f"plt-converter:fingerprint:{owner}:{record['fingerprint']}",
            f"plt-converter:billing-request:{owner}:{record['billing_request_id']}",
        ):
            self.assertEqual(self.redis.get(key), job_id.encode())
        self.assertTrue(self.redis.sismember(f'plt-converter:user-jobs:{owner}', job_id))

    def test_last_short_job_survives_19_long_jobs_cleanup_and_retry(self):
        pdf = valid_upload_pdf()
        for i in range(19):
            self.confirm(queue.submit_job(
                'pdf_to_pdf', pdf, 'long.pdf', {'paper_size': 'A4'},
                f'user:{i + 2}', connection=self.redis,
                billing_request_id=f'long-{i}', billing_access_method='free',
            ))
        record = self.confirm(self.submit())
        job_id = record['job_id']
        self.assertEqual(queue.queue_position(job_id, self.redis), 20)
        rq_queue = queue.conversion_queue(self.redis)
        self.assertEqual([Job.fetch(k, self.redis).timeout for k in rq_queue.job_ids], [210] * 19 + [90])

        self.clock.return_value += 19 * 206
        queue.cleanup_expired_job_files(self.redis)
        self.assertTrue(Path(record['input_path']).is_file())
        self.assert_indexes(record)
        self.assertEqual(self.submit()['job_id'], job_id)
        self.assertEqual(rq_queue.count, 20)
        with patch.object(tasks, '_execute', side_effect=JobTimeoutException('first timeout')):
            tasks.execute_job(job_id)
        self.assertEqual(Job.fetch(f'{job_id}:1', self.redis).timeout, 90)
        self.clock.return_value += 19 * 210
        queue.cleanup_expired_job_files(self.redis)
        self.assert_indexes(record)
        self.assertEqual(queue.load_job(job_id, self.redis)['retry_count'], 1)
        tasks.execute_job(job_id)
        completed = queue.load_job(job_id, self.redis)
        self.assertEqual(completed['status'], 'done')
        self.assertTrue(Path(completed['result_path']).is_file())
        self.assertFalse(self.redis.sismember('plt-converter:user-jobs:user:1', job_id))
        self.commit.assert_called_once_with(1, 'last', job_id, completed=True)
        self.release.assert_not_called()
        self.clock.return_value += 1801
        queue.cleanup_expired_job_files(self.redis)
        self.assertFalse(Path(record['input_path']).parent.exists())

    def test_shared_maximum_in_either_direction_is_not_execution_timeout(self):
        for normal, composite in ((90, 210), (250, 120)):
            with self.subTest(normal=normal), patch.dict(os.environ, {
                'PLT_JOB_TIMEOUT_SECONDS': str(normal),
                'PDF_TO_PDF_JOB_TIMEOUT_SECONDS': str(composite),
            }):
                for kind in ('plt_to_pdf', 'pdf_to_pdf', 'pdf_preview', 'pdf_to_plt', 'pattern_pdf_to_plt'):
                    self.assertEqual(queue.job_record_ttl({'job_type': kind, 'status': 'queued'}),
                                     20 * max(normal, composite) * 2 + 300)
                record = queue.submit_job('pdf_to_pdf', b'%PDF-test', 'test.pdf', {},
                                          f'user:{normal}', connection=self.redis)
                tasks.mark_job_failed(Job.fetch(record['rq_job_id'], self.redis), self.redis,
                                      TimeoutError, TimeoutError(), None)
                self.assertEqual(Job.fetch(f"{record['job_id']}:1", self.redis).timeout, composite)

    def test_delayed_retry_retains_dedup_and_prevents_second_charge(self):
        record = self.confirm(self.submit())
        job_id = record['job_id']
        self.clock.return_value += 8695
        with patch.object(tasks, '_execute', side_effect=TimeoutError()):
            tasks.execute_job(job_id)
        self.clock.return_value += 200
        queue.cleanup_expired_job_files(self.redis)
        self.assert_indexes(record)
        self.assertEqual(self.submit()['job_id'], job_id)
        tasks.execute_job(job_id)
        self.commit.assert_called_once_with(1, 'last', job_id, completed=True)
        self.clock.return_value += 1200
        self.assertEqual(self.submit()['job_id'], job_id)

    def test_oversized_queue_cannot_extend_reservation_by_replay_or_retry(self):
        with patch.dict(os.environ, {'PLT_QUEUE_MAX_PENDING': '30'}):
            for method in ('free', 'ad'):
                with self.subTest(method=method):
                    record = self.confirm(self.submit(method, method))
                    job_id = record['job_id']
                    self.clock.return_value += 8900
                    self.confirm(self.submit(method, method))
                    with patch.object(tasks, '_execute', side_effect=TimeoutError()) as run:
                        tasks.execute_job(job_id)
                        run.assert_called_once()
                    self.assertEqual(queue.load_job(job_id, self.redis)['status'], 'queued')
                    self.clock.return_value += 101
                    with patch.object(tasks, '_execute') as run:
                        tasks.execute_job(job_id)
                        run.assert_not_called()
                    self.assertEqual(queue.load_job(job_id, self.redis)['status'], 'failed')
                    self.assertFalse(self.redis.sismember('plt-converter:user-jobs:user:1', job_id))
                    self.release.assert_not_called()
                    self.release.reset_mock()
                    self.commit.assert_not_called()

    def test_expired_attempt_never_requeues_or_releases_a_new_reservation(self):
        with patch.dict(os.environ, {'PLT_QUEUE_MAX_PENDING': '30'}):
            record = self.confirm(self.submit())
            self.clock.return_value += 9001
            self.release.return_value = False
            tasks.mark_job_failed(Job.fetch(record['rq_job_id'], self.redis), self.redis,
                                  TimeoutError, TimeoutError(), None)
            failed = queue.load_job(record['job_id'], self.redis)
            self.assertEqual(failed['status'], 'failed')
            self.assertTrue(failed['billing_expired'])
            self.assertEqual(failed['retry_count'], 0)
            self.release.assert_not_called()
            self.commit.assert_not_called()

    def test_shorter_job_does_not_shorten_shared_user_slot_or_steal_newer_fingerprint(self):
        record = self.confirm(self.submit())
        queue.update_job(record['job_id'], self.redis, status='finalizing')
        second = self.confirm(self.submit('second'))
        queue.update_job(record['job_id'], self.redis, progress=98)
        self.assert_indexes(second)
        self.assertGreaterEqual(self.redis.ttl('plt-converter:user-jobs:user:1'),
                                self.redis.ttl(queue.job_key(second['job_id'])))

    def test_only_changed_renderers_invalidate_cache(self):
        self.assertEqual(queue.JOB_OUTPUT_VERSIONS, {
            'plt_to_pdf': '14-plt-polygon-closures',
            'pdf_to_pdf': '15-pagewise-print-guides',
            'pdf_to_plt': '14-raster-layer-evidence',
            'pattern_pdf_to_plt': '2-whole-sheet',
            'pdf_preview': '12-instruction-review',
        })

    def test_new_conversion_versions_replay_already_billed_results(self):
        rq_queue = queue.conversion_queue(self.redis)
        pdf = valid_upload_pdf()
        plt = b'IN;PU0,0;PD1016,1016;'
        for job_type, source, filename, result, extension, old_version in (
            ('plt_to_pdf', plt, 'sample.plt', pdf, 'pdf', '13-plt-encoded-wedges'),
            ('pdf_to_pdf', pdf, 'sample.pdf', pdf, 'pdf', '14-native-layer-print'),
            ('pdf_to_plt', pdf, 'sample.pdf', plt, 'plt', '13-physical-pen-replay'),
        ):
            with self.subTest(job_type=job_type):
                owner = 'user:1'
                request_id = f'request-{job_type}'
                args = (job_type, source, filename, {'paper_size': 'A4'}, owner, self.redis)
                with patch.dict(queue.JOB_OUTPUT_VERSIONS, {job_type: old_version}):
                    first = self.confirm(queue.submit_job(
                        *args, billing_request_id=request_id, billing_access_method='free',
                    ))
                result_path = Path(first['input_path']).with_name(f'result.{extension}')
                result_path.write_bytes(result)
                rq_queue.remove(first['rq_job_id'])
                queue.update_job(first['job_id'], self.redis, status='done', result_path=str(result_path))
                self.redis.delete(f'plt-converter:billing-request:{owner}:{request_id}')

                replay = queue.submit_job(
                    *args, billing_request_id=request_id, billing_access_method='free',
                    billing_status='active', billing_job_id=first['job_id'],
                )

                self.assertTrue(replay['deduplicated'])
                self.assertEqual(replay['job_id'], first['job_id'])
                self.assertEqual(replay['output_version'], old_version)
                self.assertEqual(replay['status'], 'done')
                self.assertEqual(replay['result_path'], str(result_path))
                self.assertEqual(rq_queue.count, 0)
        self.commit.assert_not_called()
        self.release.assert_not_called()

    def test_background_expiry_cleans_rq_without_releasing_new_reservation(self):
        record = self.confirm(self.submit())
        self.clock.return_value += 9001
        queue.cleanup_expired_job_files(self.redis)
        tasks.reconcile_finalizing_jobs(self.redis)
        self.assertEqual(queue.conversion_queue(self.redis).count, 0)
        self.assertGreater(self.redis.ttl(Job.key_for(record['rq_job_id'])), 0)
        self.assertTrue(queue.load_job(record['job_id'], self.redis)['billing_expired'])
        self.assertFalse(self.redis.sismember('plt-converter:user-jobs:user:1', record['job_id']))
        self.release.assert_not_called()
        self.commit.assert_not_called()

    def test_unrelated_and_legacy_jobs_still_use_original_billing_path(self):
        with patch.dict(os.environ, {'PLT_QUEUE_MAX_PENDING': '30'}):
            record = self.confirm(self.submit(method=None))
            self.clock.return_value += 9001
            tasks.execute_job(record['job_id'])
            self.assertEqual(queue.load_job(record['job_id'], self.redis)['status'], 'done')
            legacy = self.confirm(self.submit('legacy'))
            legacy.pop('billing_confirmed_at', None)
            queue.save_job(legacy, self.redis)
            self.clock.return_value += 9001
            tasks.execute_job(legacy['job_id'])
            self.commit.assert_called_once_with(1, 'legacy', legacy['job_id'], completed=True)
            self.release.assert_not_called()

    def test_free_repage_uses_earlier_backend_deadline_in_beijing_time(self):
        from datetime import datetime, timedelta, timezone
        deadline = datetime.fromtimestamp(self.clock.return_value + 8900, timezone(timedelta(hours=8)))
        record = self.confirm(queue.submit_job(
            'pdf_to_pdf', valid_upload_pdf(), 'paper.pdf', {'paper_size': 'A4'},
            'user:1', connection=self.redis, billing_request_id='paper', billing_access_method='free',
            billing_expires_at=deadline.replace(tzinfo=None).isoformat(),
        ))
        self.clock.return_value += 8899
        self.assertFalse(tasks._reservation_expired(record))
        self.clock.return_value += 2
        with patch.object(tasks, '_execute') as run:
            tasks.execute_job(record['job_id'])
            run.assert_not_called()
        self.assertTrue(queue.load_job(record['job_id'], self.redis)['billing_expired'])
        self.release.assert_not_called()
        self.commit.assert_not_called()

    def test_late_finalization_only_verifies_original_job(self):
        from app.billing import BillingRejected
        for expected in ('done', 'failed'):
            with self.subTest(expected=expected):
                record = self.confirm(self.submit(expected))
                job_id = record['job_id']
                self.clock.return_value += 600
                output = Path(record['input_path']).with_name('ready.pdf')
                output.write_bytes(b'%PDF')
                queue.update_job(job_id, self.redis, status='finalizing', result_path=str(output))
                self.clock.return_value += 8401
                with patch('app.billing.verify_completed_conversion') as verify:
                    verify.side_effect = BillingRejected('try later', 503)
                    with self.assertRaises(BillingRejected):
                        tasks.finalize_ready_conversion_job(job_id, self.redis)
                    self.assertEqual(queue.load_job(job_id, self.redis)['status'], 'finalizing')
                    verify.side_effect = BillingRejected('mismatch', 409) if expected == 'failed' else None
                    verify.return_value = True
                    final = tasks.finalize_ready_conversion_job(job_id, self.redis)
                    self.assertEqual(final['status'], expected)
                    verify.assert_called_with(1, expected, job_id)
                    self.assertFalse(self.redis.sismember('plt-converter:user-jobs:user:1', job_id))
                self.commit.assert_not_called()
                self.release.assert_not_called()

    def test_expired_request_reauthorized_to_new_job_releases_old_local_slot_only(self):
        with patch.dict(os.environ, {'PLT_USER_MAX_ACTIVE_JOBS': '1'}):
            old = self.confirm(self.submit())
            self.clock.return_value += 9001
            fresh = self.confirm(self.submit(status='reserved'))
            self.assertNotEqual(old['job_id'], fresh['job_id'])
            self.assertTrue(queue.load_job(old['job_id'], self.redis)['billing_expired'])
            self.assertEqual(queue.conversion_queue(self.redis).job_ids, [fresh['rq_job_id']])
            self.assert_indexes(fresh)
            tasks.execute_job(old['job_id'])
            self.assert_indexes(fresh)
            self.release.assert_not_called()
            self.commit.assert_not_called()

    def test_expired_finalization_does_not_capture_reissued_request_or_change_new_indexes(self):
        from app.billing import BillingRejected
        old = self.confirm(self.submit())
        self.clock.return_value += 600
        output = Path(old['input_path']).with_name('old.pdf')
        output.write_bytes(b'%PDF')
        queue.update_job(old['job_id'], self.redis, status='finalizing', result_path=str(output))
        self.clock.return_value += 8401
        fresh = self.confirm(self.submit(status='reserved'))
        self.assertNotEqual(old['job_id'], fresh['job_id'])
        with patch('app.billing.verify_completed_conversion', side_effect=BillingRejected('expired', 409)):
            tasks.finalize_ready_conversion_job(old['job_id'], self.redis)
        self.assert_indexes(fresh)
        self.assertTrue(queue.load_job(old['job_id'], self.redis)['billing_expired'])
        self.release.assert_not_called()
        self.commit.assert_not_called()

    def test_late_callbacks_from_previous_rq_attempt_leave_retry_untouched(self):
        record = self.confirm(self.submit())
        old = Job.fetch(record['rq_job_id'], self.redis)
        tasks.mark_job_failed(old, self.redis, TimeoutError, TimeoutError(), None)
        tasks.mark_job_failed(old, self.redis, TimeoutError, TimeoutError(), None)
        tasks.mark_job_stopped(old, self.redis)
        with patch('rq.job.get_current_job', return_value=old), patch.object(tasks, '_execute') as run:
            tasks.execute_job(record['job_id'])
            run.assert_not_called()
        waiting = queue.load_job(record['job_id'], self.redis)
        self.assertEqual(waiting['status'], 'queued')
        self.assertEqual(waiting['retry_count'], 1)
        self.assert_indexes(record)
        self.release.assert_not_called()
        self.commit.assert_not_called()

    def test_missing_expired_output_only_rolls_back_verified_completion(self):
        from app.billing import BillingRejected
        for matched in (True, False):
            with self.subTest(matched=matched):
                request_id = str(matched)
                old = self.confirm(self.submit(request_id))
                self.clock.return_value += 600
                queue.update_job(old['job_id'], self.redis, status='finalizing', result_path=None)
                self.clock.return_value += 8401
                with patch('app.billing.verify_completed_conversion') as verify:
                    verify.side_effect = None if matched else BillingRejected('expired', 409)
                    verify.return_value = matched
                    tasks.finalize_ready_conversion_job(old['job_id'], self.redis)
                    verify.assert_called_once_with(1, request_id, old['job_id'])
                if matched:
                    self.release.assert_called_once_with(1, request_id, old['job_id'], rollback_completed=True)
                else:
                    self.release.assert_not_called()
                self.release.reset_mock()

    def test_authoritative_first_admission_deadline_wins_and_replay_cannot_extend_it(self):
        from datetime import datetime, timezone
        for method in ('free', 'ad'):
            with self.subTest(method=method):
                record = self.submit(request_id=method, method=method)
                now = self.clock.return_value
                first = datetime.fromtimestamp(now + 8997, timezone.utc).isoformat()
                later = datetime.fromtimestamp(now + 9008, timezone.utc).isoformat()
                job_id = record['job_id']
                queue.confirm_job_billing(job_id, 'user:1', self.redis, billing_expires_at=first)
                self.clock.return_value += 10
                replay = queue.confirm_job_billing(job_id, 'user:1', self.redis, billing_expires_at=later)
                self.assertAlmostEqual(replay['billing_expires_at'], now + 8997, places=5)
                self.clock.return_value = now + 8996
                self.assertFalse(queue._reservation_expired(replay))
                self.clock.return_value = now + 8998
                self.assertTrue(queue._reservation_expired(replay))
                tasks.execute_job(job_id)
                self.assertTrue(queue.load_job(job_id, self.redis)['billing_expired'])
                self.release.assert_not_called()
                self.commit.assert_not_called()

    def test_legacy_or_invalid_admission_deadline_keeps_confirmation_fallback(self):
        for i, deadline in enumerate((None, 'invalid date')):
            record = self.submit(request_id=f'compat-{i}')
            accepted = queue.confirm_job_billing(
                record['job_id'], 'user:1', self.redis, billing_expires_at=deadline,
            )
            self.assertIsNone(accepted['billing_expires_at'])
            self.clock.return_value += 8999
            self.assertFalse(queue._reservation_expired(accepted))
            self.clock.return_value += 2
            self.assertTrue(queue._reservation_expired(accepted))
            tasks.execute_job(record['job_id'])

    def test_late_rollback_only_cancels_an_unconfirmed_submission(self):
        pending = self.submit('pending')
        cancelled = queue.cancel_job(pending['job_id'], 'user:1', self.redis, only_unconfirmed=True)
        self.assertEqual(cancelled['status'], 'cancelled')
        self.assertFalse(self.redis.sismember('plt-converter:user-jobs:user:1', pending['job_id']))
        record = self.submit('accepted')
        self.confirm(record)
        job_id = record['job_id']
        # The first request still has its original stale billing_pending record.
        self.assertEqual(record['status'], 'billing_pending')
        with patch.object(queue, 'send_stop_job_command') as stop:
            for status in ('queued', 'processing', 'cancelling', 'finalizing', 'done'):
                with self.subTest(status=status):
                    queue.update_job(job_id, self.redis, status=status)
                    after = queue.cancel_job(job_id, 'user:1', self.redis, only_unconfirmed=True)
                    self.assertEqual(after['status'], status)
                    self.assertEqual(queue.load_job(job_id, self.redis)['status'], status)
                    self.assertIn(record['rq_job_id'], queue.conversion_queue(self.redis).job_ids)
                    self.assertTrue(after['billing_confirmed'])
            stop.assert_not_called()
        with self.assertRaises(PermissionError):
            queue.cancel_job(job_id, 'user:2', self.redis, only_unconfirmed=True)

    def test_original_reservation_identity_is_immutable_on_commit_and_release(self):
        raw = '2026-12-23T08:01:02.123456'
        record = queue.submit_job(
            'plt_to_pdf', b'IN;PU0,0;PD1,2;', 'test.plt', {}, 'user:1', self.redis,
            billing_request_id='reservation', billing_access_method='free',
            reservation_expires_at=raw,
        )
        job_id = record['job_id']
        record = queue.confirm_job_billing(
            job_id, 'user:1', self.redis, billing_expires_at='2099-01-01T10:00:00+08:00',
        )
        self.assertEqual(record['reservation_expires_at'], raw)
        tasks.commit_successful_conversion_billing(record)
        self.commit.assert_called_once_with(1, 'reservation', job_id, completed=True, reservation_expires_at=raw)
        tasks.release_failed_conversion_billing(record)
        self.release.assert_called_once_with(1, 'reservation', job_id, reservation_expires_at=raw)
        self.release.reset_mock()
        record.update(status='failed', billing_release_completed=True)
        tasks.settle_release_with_conflict_guard(record, self.redis, self.release)
        self.release.assert_called_once_with(1, 'reservation', job_id,
                                             rollback_completed=True, reservation_expires_at=raw)

    def test_only_unavailable_result_conflict_has_a_recovery_code(self):
        with self.assertRaises(queue.SubmissionConflict) as missing:
            self.submit(status='active')
        self.assertEqual(missing.exception.code, 'conversion_result_unavailable')
        stored = self.submit()
        with self.assertRaises(queue.SubmissionConflict) as mismatch:
            queue.submit_job(
                'plt_to_pdf', b'IN;PU0,0;PD1,2;', 'different.plt', {}, 'user:1', self.redis,
                billing_request_id='last', billing_access_method='free', billing_status='active',
                billing_job_id=stored['job_id'],
            )
        self.assertIsNone(getattr(mismatch.exception, 'code', None))

    def reserved(self, reservation_id, status='reserved', bound=None, user='user:1', request='same'):
        return queue.submit_job(
            'plt_to_pdf', b'IN;PU0,0;PD1,2;', 'same.plt', {}, user, self.redis,
            billing_request_id=request, billing_access_method='free', billing_status=status,
            billing_job_id=bound, reservation_id=reservation_id, reservation_expires_at='2099-12-20T10:00:01',
        )

    def test_same_second_reservations_do_not_share_either_index(self):
        for i, status in enumerate(('reserved', 'held')):
            owner = f'user:{i+1}'
            old = self.reserved('old', status, user=owner)
            if status == 'held':
                self.redis.delete(f'plt-converter:billing-request:{owner}:same')
            fresh = self.reserved('new', status, user=owner)
            self.assertNotEqual(old['job_id'], fresh['job_id'])
            self.assertEqual(fresh['reservation_id'], 'new')
            self.assertEqual(self.reserved('old', status, user=owner)['job_id'], old['job_id'])
            self.assertEqual(self.reserved('new', status, user=owner)['job_id'], fresh['job_id'])
            self.assert_indexes(fresh)
            self.assertEqual(self.redis.scard(f'plt-converter:user-jobs:{owner}'), 2)

    def test_active_uses_bound_job_and_never_replaces_newer_indexes(self):
        old = self.reserved('old')
        fresh = self.reserved('new')
        replay = self.reserved('old', 'active', old['job_id'])
        self.assertEqual(replay['job_id'], old['job_id'])
        self.assert_indexes(fresh)
        other = self.reserved('other', user='user:2')
        for bound in (other['job_id'], 'lost', None):
            with self.assertRaises(queue.SubmissionConflict) as missing:
                self.reserved('old', 'active', bound)
            self.assertEqual(missing.exception.code, 'conversion_result_unavailable')
            self.assert_indexes(fresh)
        with self.assertRaises(queue.SubmissionConflict):
            self.reserved('old', 'active', old['job_id'], request='unrelated')
        self.assertEqual(queue.conversion_queue(self.redis).count, 3)

    def test_reservation_identity_survives_retry_commit_and_conflicting_release(self):
        from app.billing import BillingRejected
        old = self.confirm(self.reserved('original'))
        tasks.mark_job_failed(Job.fetch(old['rq_job_id'], self.redis), self.redis,
                              TimeoutError, TimeoutError(), None)
        retried = queue.load_job(old['job_id'], self.redis)
        tasks.commit_successful_conversion_billing(retried)
        identity = {'reservation_id': 'original', 'reservation_expires_at': '2099-12-20T10:00:01'}
        self.commit.assert_called_once_with(1, 'same', old['job_id'], completed=True, **identity)
        fresh = self.reserved('replacement')
        self.release.side_effect = BillingRejected('stale', 409)
        failed = queue.update_job(old['job_id'], self.redis, status='failed')
        settled = tasks.persist_terminal_conversion_billing_release(failed, self.redis)
        self.assertTrue(settled['billing_release_conflict'])
        tasks.persist_terminal_conversion_billing_release(settled, self.redis)
        self.release.assert_called_once_with(1, 'same', old['job_id'], **identity)
        self.assert_indexes(fresh)

    def test_old_record_without_identity_cannot_capture_new_reservation(self):
        legacy = self.reserved(None)
        self.assertEqual(self.reserved(None)['job_id'], legacy['job_id'])
        fresh = self.reserved('first-token')
        self.assertNotEqual(legacy['job_id'], fresh['job_id'])
        self.assertEqual(self.reserved(None, 'active', legacy['job_id'])['job_id'], legacy['job_id'])
        self.assert_indexes(fresh)

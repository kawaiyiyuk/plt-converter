import io
import os
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier, Lock
from unittest.mock import patch

import fakeredis
from redis import Redis
from redis.client import Pipeline
from redis.exceptions import ConnectionError, LockNotOwnedError, ResponseError, WatchError
from redis.lock import Lock as RedisLock
from rq import Queue, Worker
from rq.job import Job, JobStatus

from app import create_app, job_queue as queue, tasks
from app.routes import parse_render_options


SUBMIT_LOCK = 'plt-converter:submit-lock'


class ConversionQueueConcurrencyTest(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.redis = fakeredis.FakeRedis()
        self.redis.info = lambda _section: {'redis_version': '7.0.15'}
        locks = {}
        lock_for_key = Lock()

        def fake_lock(name, **_options):
            # fakeredis 无 Lua。按 Redis 的锁名提供真实线程互斥。
            with lock_for_key:
                return locks.setdefault(name, Lock())

        self.redis.lock = fake_lock
        self.folder = Path(folder)
        self.enterContext(patch.dict(os.environ, {
            'PLT_TEMP_FOLDER': folder,
            'PLT_JOB_TIMEOUT_SECONDS': '90',
            'PLT_QUEUE_MAX_PENDING': '20',
            'PLT_RATE_LIMIT_PER_MINUTE': '3',
            'PLT_USER_MAX_ACTIVE_JOBS': '2',
            'PDF_LAYOUT_QUEUE_MAX_PENDING': '2',
            'PDF_LAYOUT_OPTIMIZER_TIMEOUT_SECONDS': '90',
            'PDF_LAYOUT_OPTIMIZE_RATE_LIMIT_PER_MINUTE': '8',
        }))

    def submit(self, options=None, *, reservation_id='same-reservation'):
        return queue.submit_job(
            'plt_to_pdf', b'IN;PU0,0;PD1016,1016;', 'sample.plt', options or {}, 'user:1',
            self.redis, billing_request_id='same-request', billing_access_method='free',
            billing_status='reserved', reservation_id=reservation_id,
        )

    def preview(self, job_id, user_key):
        input_path = self.folder / f'{job_id}.pdf'
        input_path.write_bytes(b'%PDF preview test')
        queue.save_job({
            'job_id': job_id, 'job_type': 'pdf_preview', 'user_key': user_key,
            'input_path': str(input_path), 'status': 'done', 'finished_at': time.time(),
            'result': {'page_count': 3, 'requires_metadata_choice': False},
        }, self.redis)

    def suggest(self, job_id='preview-a', owner='user:a', *, pages=None):
        return queue.enqueue_pdf_layout_suggestion(
            job_id, owner, self.redis, page_indexes=pages,
        )

    def pipeline_connection_lost(self, command, key, *, after_exec=True):
        execute = Pipeline.execute
        lost = False

        def execute_with_fault(pipeline, *args, **kwargs):
            nonlocal lost
            inject_fault = not lost and any(
                fields[:2] == (command, key) for fields, _options in pipeline.command_stack
            )
            if inject_fault:
                lost = True
                if after_exec:
                    execute(pipeline, *args, **kwargs)
                raise ConnectionError('模拟事务连接中断')
            return execute(pipeline, *args, **kwargs)

        return patch.object(Pipeline, 'execute', execute_with_fault)

    def use_redis_lease(self, *, lose_release_reply=False):
        self.redis.lock = Redis.lock.__get__(self.redis)

        def do_release(lock, token):
            # fakeredis 无 Lua。用 WATCH 事务模拟 Redis 锁的按令牌解锁。
            try:
                with self.redis.pipeline() as pipe:
                    pipe.watch(lock.name)
                    if pipe.get(lock.name) != token:
                        raise LockNotOwnedError('锁已被其他请求接管')
                    pipe.multi()
                    pipe.delete(lock.name)
                    pipe.execute()
            except WatchError as error:
                raise LockNotOwnedError('锁已被其他请求接管') from error
            if lose_release_reply and lock.name == SUBMIT_LOCK:
                raise ConnectionError('模拟解锁后回复丢失')

        self.enterContext(patch.object(RedisLock, 'do_release', do_release))

    def expire_submit_lock_before_exec(self, expire):
        execute = Pipeline.execute
        rq_queue = queue.conversion_queue(self.redis)

        def execute_with_fault(pipeline, *args, **kwargs):
            if any(fields[:2] == ('RPUSH', rq_queue.key) for fields, _options in pipeline.command_stack):
                expire()
            return execute(pipeline, *args, **kwargs)

        return patch.object(Pipeline, 'execute', execute_with_fault)

    def submit_route(self):
        self.enterContext(patch.object(queue, 'redis_connection', return_value=self.redis))
        self.enterContext(patch('app.routes.redis_connection', return_value=self.redis))
        self.enterContext(patch('app.routes.authorize_job', return_value={
            'user_id': 1, 'request_id': 'same-request', 'access_method': 'free',
            'reservation_id': 'same-reservation', 'status': 'reserved',
        }))
        commit = self.enterContext(patch('app.routes.commit_conversion', return_value={}))
        release = self.enterContext(patch('app.routes.release_conversion', return_value=True))
        app = create_app()

        def post():
            return app.test_client().post('/api/v1/plt/jobs', data={
                'file': (io.BytesIO(b'IN;PU0,0;PD1016,1016;'), 'sample.plt'), 'paper_size': 'A4',
            })

        return post, commit, release

    def test_an_expired_submitter_returns_the_successors_task(self):
        self.use_redis_lease()
        rq_queue = queue.conversion_queue(self.redis)
        replaced = False
        successor = None

        def replace_lease():
            nonlocal replaced, successor
            if not replaced:
                replaced = True
                self.redis.delete(SUBMIT_LOCK)
                successor = self.submit()

        with self.expire_submit_lock_before_exec(replace_lease):
            recovered = self.submit()
        self.assertTrue(recovered['deduplicated'])
        self.assertEqual(recovered['job_id'], successor['job_id'])
        self.assertEqual(rq_queue.job_ids, [successor['rq_job_id']])
        self.assertEqual(self.redis.scard('plt-converter:user-jobs:user:1'), 1)

    def test_watched_submit_recovers_commit_reported_as_watch_error(self):
        self.use_redis_lease()
        rq_queue = queue.conversion_queue(self.redis)
        execute = Pipeline.execute
        lost = False

        def execute_with_fault(pipeline, *args, **kwargs):
            nonlocal lost
            lose_reply = not lost and any(
                fields[:2] == ('RPUSH', rq_queue.key) for fields, _options in pipeline.command_stack
            )
            watching = pipeline.watching
            result = execute(pipeline, *args, **kwargs)
            if lose_reply:
                self.assertTrue(watching)
                lost = True
                raise WatchError('模拟 WATCH 生效时 EXEC 回复丢失')
            return result

        with patch.object(Pipeline, 'execute', execute_with_fault):
            recovered = self.submit()
        self.assertTrue(lost)
        self.assertFalse(recovered['deduplicated'])
        self.assertEqual(rq_queue.job_ids, [recovered['rq_job_id']])
        self.assertEqual(self.redis.scard('plt-converter:user-jobs:user:1'), 1)

    def test_unlock_reply_loss_does_not_roll_back_successful_route_submission(self):
        self.use_redis_lease(lose_release_reply=True)
        post, commit, release = self.submit_route()
        response = post()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()['status'], 'queued')
        self.assertEqual(len(queue.conversion_queue(self.redis).job_ids), 1)
        commit.assert_called_once()
        release.assert_not_called()

    def test_uncertain_lease_preserves_same_reservation_for_route_retry(self):
        self.use_redis_lease()
        post, commit, release = self.submit_route()
        with self.expire_submit_lock_before_exec(lambda: self.redis.delete(SUBMIT_LOCK)):
            response = post()
        self.assertEqual(response.status_code, 503)
        self.assertEqual(queue.conversion_queue(self.redis).job_ids, [])
        commit.assert_not_called()
        release.assert_not_called()

        self.assertEqual(post().status_code, 200)
        commit.assert_called_once()
        release.assert_not_called()

    def test_first_submit_lock_failure_preserves_the_inflight_reservation(self):
        self.use_redis_lease()
        post, commit, release = self.submit_route()
        pending = self.submit(parse_render_options({'paper_size': 'A4'}))

        with patch.object(RedisLock, 'acquire', return_value=False):
            self.assertEqual(post().status_code, 429)
        with patch.object(RedisLock, 'acquire', side_effect=ConnectionError('模拟抢锁前断线')):
            self.assertEqual(post().status_code, 503)
        commit.assert_not_called()
        release.assert_not_called()

        replay = post()
        self.assertEqual(replay.status_code, 200)
        self.assertEqual(replay.get_json()['job_id'], pending['job_id'])
        self.assertEqual(queue.conversion_queue(self.redis).job_ids, [pending['rq_job_id']])
        commit.assert_called_once()
        release.assert_not_called()

    def test_disconnected_billing_index_read_preserves_the_inflight_reservation(self):
        self.use_redis_lease()
        post, commit, release = self.submit_route()
        pending = self.submit(parse_render_options({'paper_size': 'A4'}))
        get = self.redis.get

        def read(key, *args, **kwargs):
            if key == 'plt-converter:billing-request:user:1:same-request':
                raise ConnectionError('模拟读取计费索引时断线')
            return get(key, *args, **kwargs)

        with patch.object(self.redis, 'get', side_effect=read):
            self.assertEqual(post().status_code, 503)
        commit.assert_not_called()
        release.assert_not_called()

        self.assertEqual(post().get_json()['job_id'], pending['job_id'])
        commit.assert_called_once()
        release.assert_not_called()

    def test_redis_index_command_error_preserves_the_inflight_reservation(self):
        self.use_redis_lease()
        post, commit, release = self.submit_route()
        pending = self.submit(parse_render_options({'paper_size': 'A4'}))
        get = self.redis.get

        def read(key, *args, **kwargs):
            if key == 'plt-converter:billing-request:user:1:same-request':
                raise ResponseError('模拟读取计费索引命令失败')
            return get(key, *args, **kwargs)

        with patch.object(self.redis, 'get', side_effect=read):
            self.assertEqual(post().status_code, 503)
        self.assertEqual(queue.conversion_queue(self.redis).job_ids, [pending['rq_job_id']])
        commit.assert_not_called()
        release.assert_not_called()

    def test_broken_statistics_do_not_fail_a_successful_queue_submission(self):
        self.use_redis_lease()
        post, commit, release = self.submit_route()
        self.redis.hset(queue.metric_key(), 'submitted', 'bad-counter-value')

        response = post()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()['status'], 'queued')
        self.assertEqual(len(queue.conversion_queue(self.redis).job_ids), 1)
        commit.assert_called_once()
        release.assert_not_called()

    def test_queue_full_rollback_does_not_release_the_reservation_of_a_late_submission(self):
        self.use_redis_lease()
        post, commit, release = self.submit_route()
        other = queue.submit_job('plt_to_pdf', b'IN;PU0,0;PD2032,2032;', 'large.plt', {}, 'user:2', self.redis)
        unlock = queue._release_submission_lock
        successor = None
        interrupted = False

        def unlock_then_submit(lock):
            nonlocal successor, interrupted
            unlock(lock)
            if not interrupted:
                interrupted = True
                queue.cancel_job(other['job_id'], 'user:2', self.redis)
                successor = self.submit(parse_render_options({'paper_size': 'A4'}))

        with patch.dict(os.environ, {'PLT_QUEUE_MAX_PENDING': '1'}), \
                patch.object(queue, '_release_submission_lock', side_effect=unlock_then_submit):
            self.assertEqual(post().status_code, 429)
        self.assertEqual(queue.conversion_queue(self.redis).job_ids, [successor['rq_job_id']])
        commit.assert_not_called()
        release.assert_not_called()

    def test_reservation_claim_blocks_an_enqueue_already_watching_that_reservation(self):
        self.use_redis_lease()
        rq_queue = queue.conversion_queue(self.redis)
        execute = Pipeline.execute
        claimed = False

        def execute_after_claim(pipeline, *args, **kwargs):
            nonlocal claimed
            if not claimed and any(fields[:2] == ('RPUSH', rq_queue.key) for fields, _ in pipeline.command_stack):
                claimed = True
                self.assertTrue(queue.claim_unsubmitted_reservation(
                    'user:1', 'same-request', 'same-reservation', self.redis,
                ))
            return execute(pipeline, *args, **kwargs)

        with patch.object(Pipeline, 'execute', execute_after_claim):
            with self.assertRaises(queue.SubmissionReservationRejected):
                self.submit()
        self.assertTrue(claimed)
        self.assertEqual(rq_queue.job_ids, [])
        new = self.submit(reservation_id='new-reservation')
        self.assertEqual(rq_queue.job_ids, [new['rq_job_id']])

    def test_same_rejected_reservation_retries_release_without_blocking_a_new_reservation(self):
        self.use_redis_lease()
        post, commit, release = self.submit_route()
        other = queue.submit_job('plt_to_pdf', b'IN;PU0,0;PD2032,2032;', 'large.plt', {}, 'user:2', self.redis)
        release.side_effect = (False, True)
        with patch.dict(os.environ, {'PLT_QUEUE_MAX_PENDING': '1'}):
            self.assertEqual(post().status_code, 429)
        queue.cancel_job(other['job_id'], 'user:2', self.redis)

        billing = {'user_id': 1, 'request_id': 'same-request', 'access_method': 'free',
                   'reservation_id': 'same-reservation', 'status': 'reserved', 'idempotent': True}
        with patch('app.routes.authorize_job', return_value=billing):
            self.assertEqual(post().status_code, 429)
        self.assertEqual(queue.conversion_queue(self.redis).job_ids, [])
        self.assertEqual(release.call_count, 2)
        commit.assert_not_called()

        with patch('app.routes.authorize_job', return_value={**billing, 'reservation_id': 'new-reservation'}):
            response = post()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(queue.load_job(response.get_json()['job_id'], self.redis)['reservation_id'], 'new-reservation')
        self.assertEqual(release.call_count, 2)
        commit.assert_called_once()

    def test_verified_unsent_job_releases_its_reservation(self):
        self.use_redis_lease()
        post, commit, release = self.submit_route()
        rq_queue = queue.conversion_queue(self.redis)
        with self.pipeline_connection_lost('RPUSH', rq_queue.key, after_exec=False):
            self.assertEqual(post().status_code, 503)
        self.assertEqual(rq_queue.job_ids, [])
        commit.assert_not_called()
        release.assert_called_once_with(1, 'same-request', None, reservation_id='same-reservation')

    def test_confirmed_full_queue_releases_the_unsubmitted_reservation(self):
        self.use_redis_lease()
        post, commit, release = self.submit_route()
        with patch.dict(os.environ, {'PLT_QUEUE_MAX_PENDING': '1'}):
            queue.submit_job('plt_to_pdf', b'IN;PU0,0;PD2032,2032;', 'large.plt', {}, 'user:2', self.redis)
            self.assertEqual(post().status_code, 429)
        commit.assert_not_called()
        release.assert_called_once_with(1, 'same-request', None, reservation_id='same-reservation')

    def test_same_submission_recovers_from_lost_enqueue_reply(self):
        rq_queue = queue.conversion_queue(self.redis)
        with self.pipeline_connection_lost('RPUSH', rq_queue.key):
            first = self.submit()
        second = self.submit()

        self.assertEqual(first['status'], 'billing_pending')
        self.assertTrue(second['deduplicated'])
        self.assertEqual(first['job_id'], second['job_id'])
        self.assertEqual(rq_queue.job_ids, [first['rq_job_id']])
        self.assertEqual(Job.fetch(first['rq_job_id'], connection=self.redis).timeout, 90)

    def test_disconnect_before_enqueue_leaves_no_task_or_active_slot(self):
        rq_queue = queue.conversion_queue(self.redis)
        with self.pipeline_connection_lost('RPUSH', rq_queue.key, after_exec=False):
            with self.assertRaises(ConnectionError):
                self.submit()
        self.assertEqual(rq_queue.job_ids, [])
        self.assertEqual(self.redis.keys('plt-converter:job:*'), [])
        self.assertEqual(self.redis.keys('plt-converter:billing-request:*'), [])
        self.assertEqual(self.redis.smembers('plt-converter:user-jobs:user:1'), set())
        retry = self.submit()
        self.assertEqual(rq_queue.job_ids, [retry['rq_job_id']])

    def test_concurrent_duplicate_submissions_share_one_queue_item(self):
        count = 8
        ready = Barrier(count)

        def send():
            ready.wait(timeout=5)
            return self.submit()

        with ThreadPoolExecutor(max_workers=count) as threads:
            futures = [threads.submit(send) for _ in range(count)]
            records = [future.result(timeout=5) for future in futures]

        self.assertEqual(len({record['job_id'] for record in records}), 1)
        self.assertEqual(sum(not record['deduplicated'] for record in records), 1)
        self.assertEqual(queue.conversion_queue(self.redis).job_ids, [records[0]['rq_job_id']])

    def test_changed_pages_replace_obsolete_queued_analysis_at_capacity(self):
        self.preview('preview-a', 'user:a')
        self.preview('preview-b', 'user:b')
        self.preview('preview-c', 'user:c')
        rq_queue = queue.pdf_layout_queue(self.redis)
        self.suggest(pages=[0, 1])
        self.suggest('preview-b', 'user:b', pages=[0, 1])
        obsolete, unrelated = rq_queue.job_ids
        with self.assertRaisesRegex(queue.QueueRejected, '智能排版任务已排满'):
            self.suggest('preview-c', 'user:c', pages=[0, 1])

        current = self.suggest(pages=[1, 2])['result']
        expected = f"preview-a:layout-suggestion:{current['layout_suggestion_attempt']}"
        self.assertEqual(rq_queue.job_ids, [unrelated, expected])
        self.assertEqual(current['layout_suggestion_page_indexes'], [1, 2])
        self.assertGreater(self.redis.ttl(Job.key_for(obsolete)), 0)

    def test_dequeued_jobs_fill_capacity_before_rq_marks_them_started(self):
        self.preview('preview-a', 'user:a')
        self.preview('preview-b', 'user:b')
        with patch.dict(os.environ, {'PLT_QUEUE_MAX_PENDING': '1', 'PDF_LAYOUT_QUEUE_MAX_PENDING': '1'}):
            for rq_queue, load, first, second in (
                (queue.conversion_queue, queue.queue_load, self.submit, lambda: queue.submit_job(
                    'plt_to_pdf', b'IN;PU0,0;PD2032,2032;', 'large.plt', {}, 'user:2', self.redis,
                )),
                (queue.pdf_layout_queue, queue.pdf_layout_queue_load, self.suggest,
                 lambda: self.suggest('preview-b', 'user:b')),
            ):
                selected_queue = rq_queue(self.redis)
                with self.subTest(queue=selected_queue.name):
                    first()
                    job, _ = Queue.dequeue_any([selected_queue], None, connection=self.redis)
                    self.assertEqual(self.redis.lrange(selected_queue.intermediate_queue_key, 0, -1),
                                     [job.id.encode()])
                    expected = {'queued': 0, 'processing': 1, 'capacity': 1}
                    self.assertEqual(load(self.redis), expected)
                    with self.assertRaisesRegex(queue.QueueRejected, '任务已排满'):
                        second()

                    Worker([selected_queue], connection=self.redis).prepare_job_execution(job, True)
                    self.assertEqual(load(self.redis), expected)
                    self.redis.rpush(selected_queue.intermediate_queue_key, job.id)
                    self.assertEqual(load(self.redis), expected)

    def test_stale_intermediate_jobs_do_not_keep_capacity_slots(self):
        rq_queue = queue.conversion_queue(self.redis)
        record = self.submit()
        removed, _ = Queue.dequeue_any([rq_queue], None, connection=self.redis)
        self.assertEqual(removed.id, record['rq_job_id'])
        queue.cancel_job(record['job_id'], 'user:1', self.redis)
        self.redis.rpush(rq_queue.intermediate_queue_key, 'missing-job')
        self.assertEqual(queue.queue_load(self.redis)['processing'], 0)

        queued = self.submit()
        abandoned, _ = Queue.dequeue_any([rq_queue], None, connection=self.redis)
        self.assertEqual(abandoned.id, queued['rq_job_id'])
        abandoned_id = rq_queue.intermediate_queue.get_first_seen_key(abandoned.id)
        self.redis.set(abandoned_id, time.time() - 120)
        self.assertEqual(queue.queue_load(self.redis)['processing'], 1)
        rq_queue.intermediate_queue.cleanup(Worker([rq_queue], connection=self.redis), rq_queue)
        self.assertEqual(queue.queue_load(self.redis)['processing'], 0)

    def test_duplicate_layout_poll_recovers_from_lost_enqueue_reply(self):
        self.preview('preview-a', 'user:a')
        rq_queue = queue.pdf_layout_queue(self.redis)
        with self.pipeline_connection_lost('RPUSH', rq_queue.key):
            first = self.suggest(pages=[0, 1])['result']
        second = self.suggest(pages=[1, 0])['result']

        self.assertEqual(first['layout_suggestion_status'], 'queued')
        self.assertEqual(first['layout_suggestion_attempt'], second['layout_suggestion_attempt'])
        self.assertEqual(len(rq_queue.job_ids), 1)
        self.assertEqual(Job.fetch(rq_queue.job_ids[0], connection=self.redis).timeout, 90)

    def test_cancel_of_dequeued_retry_keeps_cancellation_when_reply_is_lost(self):
        first = self.submit()
        queue.confirm_job_billing(first['job_id'], 'user:1', self.redis)
        rq_queue = queue.conversion_queue(self.redis)
        original_attempt = rq_queue.dequeue_any([rq_queue], None, connection=self.redis)[0]
        tasks.mark_job_failed(original_attempt, self.redis, TimeoutError, TimeoutError('timeout'), None)
        retry = rq_queue.dequeue_any([rq_queue], None, connection=self.redis)[0]
        self.assertEqual(retry.timeout, 90)
        self.assertEqual(retry.id, f"{first['job_id']}:1")

        with self.pipeline_connection_lost('HSET', retry.key):
            cancelled = queue.cancel_job(first['job_id'], 'user:1', self.redis)
        self.assertEqual(cancelled['status'], 'cancelled')
        self.assertEqual(retry.get_status(), JobStatus.CANCELED)
        self.assertFalse(self.redis.sismember('plt-converter:user-jobs:user:1', first['job_id']))
        with patch.object(tasks, 'redis_connection', return_value=self.redis), \
                patch.object(tasks, '_execute') as execute:
            self.assertIsNone(tasks.execute_job(first['job_id']))
        execute.assert_not_called()
        self.assertEqual(queue.load_job(first['job_id'], self.redis)['retry_count'], 1)

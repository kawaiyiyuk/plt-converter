import hashlib
import json
import os
import shutil
import time
from pathlib import Path
from uuid import uuid4

from redis import Redis
from rq import Queue
from rq.command import send_stop_job_command
from rq.exceptions import InvalidJobOperation, NoSuchJobError
from rq.job import Callback, Job
from rq.registry import StartedJobRegistry


TERMINAL_STATUSES = {'done', 'failed', 'cancelled', 'expired'}
ACTIVE_STATUSES = {'billing_pending', 'queued', 'processing', 'finalizing', 'cancelling'}
JOB_OUTPUT_VERSIONS = {
    'plt_to_pdf': '4-single-page-selection',
    'pdf_to_plt': '4-metric-pen-width',
    'pdf_to_pdf': '2-skip-leading-cover',
    'pattern_pdf_to_plt': '2-whole-sheet',
    'pdf_preview': '6-workbench-preflight',
}
LONG_CONVERSION_JOB_TYPES = {'pdf_to_pdf', 'pattern_pdf_to_plt'}


def redis_connection(blocking=False):
    return Redis.from_url(
        os.getenv('REDIS_URL', 'redis://redis:6379/0'),
        decode_responses=False,
        socket_connect_timeout=2,
        socket_timeout=None if blocking else 3,
        health_check_interval=30,
    )


def conversion_queue(connection=None):
    connection = connection or redis_connection()
    return Queue(
        os.getenv('PLT_QUEUE_NAME', 'conversions'),
        connection=connection,
        default_timeout=max(10, int(os.getenv('PLT_JOB_TIMEOUT_SECONDS', '90'))),
    )


def pdf_layout_queue(connection=None):
    connection = connection or redis_connection()
    return Queue(
        os.getenv('PDF_LAYOUT_QUEUE_NAME', 'pdf-layout-analysis'),
        connection=connection,
        default_timeout=max(10, int(os.getenv(
            'PDF_LAYOUT_OPTIMIZER_TIMEOUT_SECONDS',
            os.getenv('PLT_JOB_TIMEOUT_SECONDS', '90'),
        ))),
    )


def job_key(job_id):
    return f'plt-converter:job:{job_id}'


def metric_key():
    return 'plt-converter:metrics'


def acquire_job_lock(job_id, connection):
    lock = connection.lock(
        f'plt-converter:job-lock:{job_id}',
        timeout=30,
        blocking_timeout=5,
    )
    if not lock.acquire(blocking=True):
        raise QueueRejected('任务状态正在更新，请稍后重试', retry_after=2)
    return lock


def load_job(job_id, connection=None):
    connection = connection or redis_connection()
    raw = connection.get(job_key(job_id))
    return json.loads(raw.decode('utf-8') if isinstance(raw, bytes) else raw) if raw else None


def save_job(record, connection=None):
    connection = connection or redis_connection()
    ttl = job_record_ttl(record)
    connection.setex(job_key(record['job_id']), ttl, json.dumps(record, ensure_ascii=False))
    if record.get('status') in ACTIVE_STATUSES and record.get('user_key'):
        connection.expire(f"plt-converter:user-jobs:{record['user_key']}", ttl)
    return record


def job_record_ttl(record=None):
    retention = max(60, int(os.getenv('PLT_JOB_RETENTION_SECONDS', '1800')))
    if record and record.get('status') == 'finalizing':
        return max(retention, 150 * 60)
    if (record and record.get('status') in {'failed', 'cancelled'}
            and record.get('billing_request_id')
            and record.get('billing_released') is False
            and not record.get('billing_release_conflict')):
        return max(retention, 150 * 60)
    layout_status = ((record or {}).get('result') or {}).get('layout_suggestion_status')
    layout_active = layout_status in {'queued', 'processing'}
    conversion_active = bool(record and record.get('status') in ACTIVE_STATUSES)
    if not conversion_active and not layout_active:
        return retention
    if layout_active:
        queue_capacity = max(1, int(os.getenv('PDF_LAYOUT_QUEUE_MAX_PENDING', '20')))
        timeout = max(10, int(os.getenv(
            'PDF_LAYOUT_OPTIMIZER_TIMEOUT_SECONDS',
            os.getenv('PLT_JOB_TIMEOUT_SECONDS', '90'),
        )))
    else:
        queue_capacity = max(1, int(os.getenv('PLT_QUEUE_MAX_PENDING', '20')))
        timeout_environment = (
            'PDF_TO_PDF_JOB_TIMEOUT_SECONDS'
            if (record or {}).get('job_type') in LONG_CONVERSION_JOB_TYPES
            else 'PLT_JOB_TIMEOUT_SECONDS'
        )
        default_timeout = '210' if timeout_environment == 'PDF_TO_PDF_JOB_TIMEOUT_SECONDS' else '90'
        timeout = max(10, int(os.getenv(timeout_environment, default_timeout)))
    maximum_attempts = 2
    return max(retention, queue_capacity * timeout * maximum_attempts + 300)


def update_job(job_id, connection=None, **changes):
    connection = connection or redis_connection()
    record = load_job(job_id, connection)
    if not record:
        return None
    record.update(changes)
    record['updated_at'] = time.time()
    save_job(record, connection)
    return record


def queue_position(job_id, connection=None):
    connection = connection or redis_connection()
    queue = conversion_queue(connection)
    record = load_job(job_id, connection)
    rq_job_id = (record or {}).get('rq_job_id') or job_id
    try:
        return queue.job_ids.index(rq_job_id) + 1
    except ValueError:
        return 0


def queue_load(connection=None):
    connection = connection or redis_connection()
    queue = conversion_queue(connection)
    started = StartedJobRegistry(queue.name, connection=connection)
    return {
        'queued': queue.count,
        'processing': started.count,
        'capacity': max(1, int(os.getenv('PLT_QUEUE_MAX_PENDING', '20'))),
    }


def pdf_layout_queue_load(connection=None):
    connection = connection or redis_connection()
    queue = pdf_layout_queue(connection)
    started = StartedJobRegistry(queue.name, connection=connection)
    return {
        'queued': queue.count,
        'processing': started.count,
        'capacity': max(1, int(os.getenv('PDF_LAYOUT_QUEUE_MAX_PENDING', '20'))),
    }


def enforce_rate_limit(user_key, connection=None, scope='jobs', limit_env='PLT_RATE_LIMIT_PER_MINUTE'):
    connection = connection or redis_connection()
    limit = max(1, int(os.getenv(limit_env, '3')))
    window = int(time.time() // 60)
    key = f'plt-converter:rate:{scope}:{user_key}:{window}'
    count = connection.incr(key)
    if count == 1:
        connection.expire(key, 70)
    if count > limit:
        raise QueueRejected('提交过于频繁，请稍后再试', retry_after=60)


def enforce_user_capacity(user_key, connection=None):
    connection = connection or redis_connection()
    maximum = max(1, int(os.getenv('PLT_USER_MAX_ACTIVE_JOBS', '2')))
    key = f'plt-converter:user-jobs:{user_key}'
    active = []
    for raw_job_id in connection.smembers(key):
        job_id = raw_job_id.decode('utf-8') if isinstance(raw_job_id, bytes) else raw_job_id
        record = load_job(job_id, connection)
        if record and record.get('status') in ACTIVE_STATUSES:
            active.append(job_id)
        else:
            connection.srem(key, job_id)
    if len(active) >= maximum:
        raise QueueRejected('你已有转换任务正在处理，请等待完成后再试', retry_after=5)


def completed_result_available(record):
    if record.get('status') != 'done':
        return False
    if record.get('job_type') == 'pdf_preview':
        pages = (record.get('result') or {}).get('pages') or []
        preview_root = Path(record.get('input_path', '')).parent / 'previews'
        thumbnails_available = bool(pages) and all(
            (preview_root / f"{record['job_id']}-{page['index']}.png").exists()
            for page in pages
        )
        editor_previews_available = all(
            not page.get('editor_preview_name')
            or (preview_root / page['editor_preview_name']).exists()
            for page in pages
        )
        return thumbnails_available and editor_previews_available
    result_path = record.get('result_path')
    return bool(result_path and Path(result_path).exists())


def source_upload_slot_key(job_type, user_key):
    owner_digest = hashlib.sha256(str(user_key).encode('utf-8')).hexdigest()
    return f'plt-converter:source-upload:{job_type}:{owner_digest}'


def read_source_upload(job_id, expected_type, user_key, connection=None):
    """Read one owned temporary source while replacement cleanup is locked out."""
    connection = connection or redis_connection()
    lock = acquire_job_lock(job_id, connection)
    try:
        record = load_job(job_id, connection)
        if not record or record.get('job_type') != expected_type:
            return None
        if record.get('user_key') != user_key:
            raise PermissionError('无权使用该 PDF')
        input_path = record.get('input_path')
        source_path = Path(input_path) if input_path else None
        if source_path is None or not source_path.is_file():
            return None
        return record, source_path.read_bytes()
    finally:
        lock.release()


def remove_source_upload(job_id, expected_type, user_key, connection=None):
    """Remove a superseded source only when its owner and type still match."""
    connection = connection or redis_connection()
    lock = acquire_job_lock(job_id, connection)
    try:
        record = load_job(job_id, connection)
        if not record:
            return False
        if record.get('job_type') != expected_type or record.get('user_key') != user_key:
            return False
        input_path = record.get('input_path')
        connection.delete(job_key(job_id))
        if input_path:
            shutil.rmtree(Path(input_path).parent, ignore_errors=True)
        return True
    finally:
        lock.release()


def store_source_upload(job_type, source, filename, options, user_key, connection=None):
    """Store one validated source file for a later queued conversion."""
    connection = connection or redis_connection()
    cleanup_expired_job_files(connection)
    slot_key = source_upload_slot_key(job_type, user_key)
    slot_lock = connection.lock(f'{slot_key}:lock', timeout=15, blocking_timeout=5)
    if not slot_lock.acquire(blocking=True):
        raise QueueRejected('PDF 临时文件正在更新，请稍后重试', retry_after=2)
    try:
        previous_job_id = connection.get(slot_key)
        if isinstance(previous_job_id, bytes):
            previous_job_id = previous_job_id.decode('utf-8')

        job_id = uuid4().hex
        root = Path(os.getenv('PLT_TEMP_FOLDER', '/tmp/plt-converter')) / 'jobs' / job_id
        root.mkdir(parents=True, exist_ok=True)
        suffix = Path(filename).suffix.lower() or '.pdf'
        input_path = root / f'input{suffix}'
        input_path.write_bytes(source)
        now = time.time()
        record = {
            'job_id': job_id,
            'job_type': job_type,
            'output_version': JOB_OUTPUT_VERSIONS.get(job_type, '1'),
            'user_key': user_key,
            'status': 'done',
            'progress': 100,
            'filename': filename,
            'options': options,
            'input_path': str(input_path),
            'result_path': None,
            'result': dict(options),
            'error': None,
            'created_at': now,
            'updated_at': now,
            'started_at': now,
            'finished_at': now,
            'deduplicated': False,
            'retry_count': 0,
            'rq_job_id': None,
            'billing_request_id': None,
            'billing_confirmed': False,
        }
        record = save_job(record, connection)
        connection.setex(slot_key, job_record_ttl(record), job_id)
        if previous_job_id and previous_job_id != job_id:
            remove_source_upload(previous_job_id, job_type, user_key, connection)
        return record
    finally:
        slot_lock.release()


def submission_fingerprint(job_type, source, filename, options, output_version):
    return hashlib.sha256(
        job_type.encode('utf-8')
        + b'\0'
        + output_version.encode('utf-8')
        + b'\0'
        + filename.encode('utf-8')
        + b'\0'
        + source
        + b'\0'
        + json.dumps(options, sort_keys=True, ensure_ascii=False).encode('utf-8')
    ).hexdigest()


def matches_billing_submission(record, job_type, source, filename, options, connection):
    # A renderer upgrade must not invalidate replay of an already admitted job.
    output_version = record.get('output_version') or '1'
    candidate_options = options
    saved_options = record.get('options') or {}
    if (job_type in {'pdf_to_plt', 'pdf_to_pdf'}
            and 'metadata_mode' not in saved_options
            and options.get('metadata_mode') in (None, '')):
        # Before metadata selection, ordinary PDFs had no metadata_mode key.
        candidate_options = {key: value for key, value in options.items() if key != 'metadata_mode'}
    if (job_type == 'pdf_to_plt'
            and 'preserve_outer_edges' not in saved_options
            and candidate_options.get('preserve_outer_edges') is False):
        # Omitted by pre-feature clients and explicit False use the same geometry.
        candidate_options = {key: value for key, value in candidate_options.items()
                             if key != 'preserve_outer_edges'}
    candidate = submission_fingerprint(job_type, source, filename, candidate_options, output_version)
    expected = record.get('fingerprint')
    if not expected:
        # Existing jobs may predate the persisted fingerprint. Their Redis index
        # proves a match while it exists; otherwise verify against the saved input.
        legacy_id = connection.get(f"plt-converter:fingerprint:{record['user_key']}:{candidate}")
        if isinstance(legacy_id, bytes):
            legacy_id = legacy_id.decode('utf-8')
        if legacy_id == record['job_id']:
            return True
        try:
            saved_source = Path(record['input_path']).read_bytes()
        except (KeyError, TypeError, OSError) as error:
            raise SubmissionConflict('无法核对原任务，请使用新的转换请求编号') from error
        expected = submission_fingerprint(
            record['job_type'], saved_source, record['filename'], record['options'], output_version,
        )
    return candidate == expected


def submit_job(
    job_type, source, filename, options, user_key, connection=None,
    billing_request_id=None, billing_access_method=None,
    billing_status=None, billing_job_id=None,
):
    connection = connection or redis_connection()
    cleanup_expired_job_files(connection)
    output_version = JOB_OUTPUT_VERSIONS.get(job_type, '1')
    fingerprint = submission_fingerprint(job_type, source, filename, options, output_version)
    fingerprint_key = f'plt-converter:fingerprint:{user_key}:{fingerprint}'
    lock = connection.lock('plt-converter:submit-lock', timeout=15, blocking_timeout=5)
    if not lock.acquire(blocking=True):
        raise QueueRejected('服务器正忙，请稍后重试', retry_after=2)
    try:
        billing_key = None
        if billing_request_id:
            billing_key = f'plt-converter:billing-request:{user_key}:{billing_request_id}'
            cached_job_id = connection.get(billing_key)
            if isinstance(cached_job_id, bytes):
                cached_job_id = cached_job_id.decode('utf-8')
            billing_job = load_job(cached_job_id, connection) if cached_job_id else None
            if not billing_job and billing_job_id and billing_job_id != cached_job_id:
                candidate_job = load_job(billing_job_id, connection)
                if candidate_job and candidate_job.get('user_key') == user_key:
                    billing_job = candidate_job
            if billing_job and (
                billing_job.get('status') in ACTIVE_STATUSES
                or completed_result_available(billing_job)
            ):
                if not matches_billing_submission(billing_job, job_type, source, filename, options, connection):
                    raise SubmissionConflict('转换请求编号已用于不同文件或参数，请重新提交')
                if not cached_job_id or billing_job['job_id'] != cached_job_id:
                    connection.setex(billing_key, job_record_ttl(billing_job), billing_job['job_id'])
                billing_job['deduplicated'] = True
                return billing_job
            if cached_job_id:
                connection.delete(billing_key)
            if billing_status == 'active':
                raise SubmissionConflict('原转换任务已过期或结果不可用，请重新发起转换')

        existing_id = connection.get(fingerprint_key)
        if isinstance(existing_id, bytes):
            existing_id = existing_id.decode('utf-8')
        existing = load_job(existing_id, connection) if existing_id else None
        same_billing_request = (
            not billing_request_id
            or existing and existing.get('billing_request_id') == billing_request_id
        )
        if existing and same_billing_request and existing.get('status') in ACTIVE_STATUSES | {'done'}:
            if existing.get('status') in ACTIVE_STATUSES or completed_result_available(existing):
                existing['deduplicated'] = True
                if billing_key:
                    connection.setex(billing_key, job_record_ttl(existing), existing['job_id'])
                connection.hincrby(metric_key(), 'deduplicated', 1)
                return existing

        enforce_rate_limit(user_key, connection)
        enforce_user_capacity(user_key, connection)
        load = queue_load(connection)
        if load['queued'] + load['processing'] >= load['capacity']:
            connection.hincrby(metric_key(), 'rejected_queue_full', 1)
            raise QueueRejected('服务器任务已排满，请稍后重试', retry_after=10)

        job_id = uuid4().hex
        root = Path(os.getenv('PLT_TEMP_FOLDER', '/tmp/plt-converter')) / 'jobs' / job_id
        root.mkdir(parents=True, exist_ok=True)
        suffix = Path(filename).suffix.lower() or ('.pdf' if job_type.startswith('pdf_') else '.plt')
        input_path = root / f'input{suffix}'
        input_path.write_bytes(source)
        now = time.time()
        record = {
            'job_id': job_id,
            'job_type': job_type,
            'output_version': output_version,
            'fingerprint': fingerprint,
            'user_key': user_key,
            'status': 'billing_pending' if billing_request_id else 'queued',
            'progress': 0,
            'filename': filename,
            'options': options,
            'input_path': str(input_path),
            'result_path': None,
            'result': None,
            'error': None,
            'created_at': now,
            'updated_at': now,
            'started_at': None,
            'finished_at': None,
            'deduplicated': False,
            'retry_count': 0,
            'rq_job_id': f'{job_id}:0',
            'billing_request_id': billing_request_id,
            'billing_access_method': billing_access_method,
            'billing_confirmed': not bool(billing_request_id),
        }
        save_job(record, connection)
        retention = max(60, int(os.getenv('PLT_JOB_RETENTION_SECONDS', '1800')))
        active_ttl = job_record_ttl(record)
        connection.setex(fingerprint_key, active_ttl, job_id)
        user_jobs_key = f'plt-converter:user-jobs:{user_key}'
        connection.sadd(user_jobs_key, job_id)
        connection.expire(user_jobs_key, active_ttl)

        queue = conversion_queue(connection)
        from .tasks import mark_job_failed, mark_job_stopped

        try:
            timeout_environment = (
                'PDF_TO_PDF_JOB_TIMEOUT_SECONDS'
                if job_type in LONG_CONVERSION_JOB_TYPES
                else 'PLT_JOB_TIMEOUT_SECONDS'
            )
            default_timeout = (
                '210' if job_type in LONG_CONVERSION_JOB_TYPES else '90'
            )
            queue.enqueue_call(
                'app.tasks.execute_job',
                args=(job_id,),
                job_id=record['rq_job_id'],
                timeout=max(10, int(os.getenv(timeout_environment, default_timeout))),
                result_ttl=retention,
                failure_ttl=retention,
                on_failure=Callback(mark_job_failed),
                on_stopped=Callback(mark_job_stopped),
            )
            if billing_key:
                connection.setex(billing_key, active_ttl, job_id)
        except Exception:
            update_job(job_id, connection, status='failed', error='任务入队失败', finished_at=time.time())
            connection.srem(user_jobs_key, job_id)
            raise
        connection.hincrby(metric_key(), 'submitted', 1)
        return record
    finally:
        lock.release()


def enqueue_pdf_layout_suggestion(
    job_id, user_key, connection=None, retry_failed=False, metadata_mode=None,
    page_indexes=None,
):
    """Queue one layout analysis for an already completed, owned PDF preview."""
    connection = connection or redis_connection()
    lock = acquire_job_lock(job_id, connection)
    try:
        record = load_job(job_id, connection)
        if not record or record.get('job_type') != 'pdf_preview':
            raise ValueError('PDF 预览不存在或已过期')
        if record.get('user_key') != user_key:
            raise PermissionError('无权分析该 PDF 预览')
        if record.get('status') != 'done':
            raise ValueError('PDF 预览尚未完成，请稍后再试')

        result = dict(record.get('result') or {})
        from .services.pdf_to_plt import validate_metadata_mode
        validate_metadata_mode(metadata_mode, result.get('requires_metadata_choice'))
        from .services.pdf_layout_optimizer import (
            PDF_LAYOUT_ALGORITHM_VERSION,
            effective_pdf_layout_max_blank_cells,
            normalize_pdf_page_indexes,
        )
        pages = result.get('pages')
        page_count = result.get('page_count')
        if type(page_count) is not int or page_count < 1:
            page_count = len(pages) if isinstance(pages, list) else 0
        if page_count < 1:
            raise ValueError('PDF 没有可用页面')
        normalized_pages = normalize_pdf_page_indexes(page_indexes, page_count)
        max_blank_cells = effective_pdf_layout_max_blank_cells()
        if (
            result.get('layout_suggestion_algorithm_version') != PDF_LAYOUT_ALGORITHM_VERSION
            or result.get('layout_suggestion_max_blank_cells') != max_blank_cells
            or result.get('layout_suggestion_mode') != metadata_mode
            or result.get('layout_suggestion_page_indexes') != normalized_pages
        ):
            result.pop('layout_suggestion', None)
            result.pop('layout_suggestion_status', None)
            result.pop('layout_suggestion_error', None)
            result['layout_suggestion_algorithm_version'] = PDF_LAYOUT_ALGORITHM_VERSION
            result['layout_suggestion_max_blank_cells'] = max_blank_cells
            result['layout_suggestion_mode'] = metadata_mode
            result['layout_suggestion_page_indexes'] = normalized_pages
            result['layout_suggestion_attempt'] = int(result.get('layout_suggestion_attempt', 0)) + 1
            record = update_job(job_id, connection, result=result)
        analysis_status = result.get('layout_suggestion_status')
        if result.get('layout_suggestion') or analysis_status in {'queued', 'processing'}:
            return record
        if analysis_status == 'failed' and not retry_failed:
            return record

        enforce_rate_limit(
            user_key,
            connection,
            scope='pdf-layout-optimize',
            limit_env='PDF_LAYOUT_OPTIMIZE_RATE_LIMIT_PER_MINUTE',
        )
        queue_lock = connection.lock(
            'plt-converter:pdf-layout-submit-lock',
            timeout=15,
            blocking_timeout=5,
        )
        if not queue_lock.acquire(blocking=True):
            raise QueueRejected('智能排版队列正在更新，请稍后重试', retry_after=2)
        try:
            load = pdf_layout_queue_load(connection)
            if load['queued'] + load['processing'] >= load['capacity']:
                connection.hincrby(metric_key(), 'rejected_pdf_layout_queue_full', 1)
                raise QueueRejected('智能排版任务已排满，请稍后重试', retry_after=10)
            attempt = int(result.get('layout_suggestion_attempt', 0)) + 1
            result.update({
                'layout_suggestion_status': 'queued',
                'layout_suggestion_error': None,
                'layout_suggestion_attempt': attempt,
            })
            record = update_job(job_id, connection, result=result)

            retention = max(60, int(os.getenv('PLT_JOB_RETENTION_SECONDS', '1800')))
            timeout = max(10, int(os.getenv(
                'PDF_LAYOUT_OPTIMIZER_TIMEOUT_SECONDS',
                os.getenv('PLT_JOB_TIMEOUT_SECONDS', '90'),
            )))
            from .tasks import (
                mark_pdf_layout_suggestion_failed,
                mark_pdf_layout_suggestion_stopped,
            )
            try:
                pdf_layout_queue(connection).enqueue_call(
                    'app.tasks.execute_pdf_layout_suggestion',
                    args=(job_id, attempt),
                    job_id=f'{job_id}:layout-suggestion:{attempt}',
                    timeout=timeout,
                    result_ttl=retention,
                    failure_ttl=retention,
                    on_failure=Callback(mark_pdf_layout_suggestion_failed),
                    on_stopped=Callback(mark_pdf_layout_suggestion_stopped),
                )
            except Exception as error:
                result.update({
                    'layout_suggestion_status': 'failed',
                    'layout_suggestion_error': '智能排版任务入队失败，请稍后重试',
                })
                update_job(job_id, connection, result=result)
                raise QueueRejected(
                    '智能排版任务入队失败，请稍后重试', retry_after=3
                ) from error
            return record
        finally:
            queue_lock.release()
    finally:
        lock.release()


def cancel_job(job_id, user_key=None, connection=None, expected_type=None):
    connection = connection or redis_connection()
    lock = acquire_job_lock(job_id, connection)
    try:
        record = load_job(job_id, connection)
        if not record:
            return None
        if user_key and record.get('user_key') != user_key:
            raise PermissionError('无权取消该任务')
        if expected_type and record.get('job_type') != expected_type:
            return None
        if record.get('status') in TERMINAL_STATUSES:
            return record
        if record.get('status') == 'finalizing':
            return record
        rq_job_id = record.get('rq_job_id') or job_id
        try:
            rq_job = Job.fetch(rq_job_id, connection=connection)
        except NoSuchJobError:
            record = update_job(job_id, connection, status='cancelled', finished_at=time.time(), progress=0)
            release_user_job(record, connection)
            return record
        if record.get('status') in {'billing_pending', 'queued'}:
            rq_job.cancel()
            conversion_queue(connection).remove(rq_job_id)
            record = update_job(job_id, connection, status='cancelled', finished_at=time.time(), progress=0)
            release_user_job(record, connection)
            connection.hincrby(metric_key(), 'cancelled', 1)
            return record
        previous_status = record.get('status')
        previous_progress = record.get('progress', 0)
        record = update_job(
            job_id,
            connection,
            status='cancelling',
            cancel_requested=True,
            progress=0,
        )
        try:
            send_stop_job_command(connection, rq_job_id)
        except InvalidJobOperation:
            return update_job(
                job_id,
                connection,
                status=previous_status,
                cancel_requested=False,
                progress=previous_progress,
            )
        except Exception:
            update_job(
                job_id,
                connection,
                status=previous_status,
                cancel_requested=False,
                progress=previous_progress,
            )
            raise
        return record
    finally:
        lock.release()


def confirm_job_billing(job_id, user_key, connection=None):
    connection = connection or redis_connection()
    lock = acquire_job_lock(job_id, connection)
    try:
        record = load_job(job_id, connection)
        if not record or record.get('user_key') != user_key:
            raise PermissionError('转换任务不存在或归属不匹配')
        if record.get('billing_confirmed'):
            return record
        if record.get('status') in TERMINAL_STATUSES:
            raise QueueRejected('转换任务已结束，无法确认计费', retry_after=2)
        if record.get('status') == 'billing_pending':
            record = update_job(
                job_id,
                connection,
                status='queued',
                billing_confirmed=True,
            )
        return record
    finally:
        lock.release()


def record_metric(name, amount=1, connection=None):
    connection = connection or redis_connection()
    connection.hincrby(metric_key(), name, amount)


def release_user_job(record, connection=None):
    if not record or not record.get('user_key') or not record.get('job_id'):
        return
    connection = connection or redis_connection()
    connection.srem(f"plt-converter:user-jobs:{record['user_key']}", record['job_id'])


def cleanup_expired_job_files(connection=None):
    retention = max(60, int(os.getenv('PLT_JOB_RETENTION_SECONDS', '1800')))
    jobs_root = Path(os.getenv('PLT_TEMP_FOLDER', '/tmp/plt-converter')) / 'jobs'
    if not jobs_root.exists():
        return
    connection = connection or redis_connection()
    cutoff = time.time() - retention
    for job_folder in jobs_root.iterdir():
        try:
            if not job_folder.is_dir() or job_folder.stat().st_mtime >= cutoff:
                continue
            record = load_job(job_folder.name, connection)
            layout_status = ((record or {}).get('result') or {}).get(
                'layout_suggestion_status'
            )
            if record and (
                record.get('status') in ACTIVE_STATUSES
                or layout_status in {'queued', 'processing'}
            ):
                continue
            if record:
                retained_from = max(
                    (
                        value
                        for value in (record.get('finished_at'), record.get('updated_at'))
                        if isinstance(value, (int, float))
                    ),
                    default=None,
                )
                if retained_from and retained_from >= cutoff:
                    continue
            if job_folder.is_dir():
                import shutil
                shutil.rmtree(job_folder, ignore_errors=True)
        except OSError:
            continue


class SubmissionConflict(ValueError):
    """A repeated billing request identifies different input; preserve the old job."""


class QueueRejected(Exception):
    def __init__(self, message, retry_after=10):
        super().__init__(message)
        self.retry_after = retry_after

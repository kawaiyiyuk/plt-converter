import hashlib
import json
import logging
import os
import shutil
import stat
import time
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

from redis import Redis
from redis.exceptions import RedisError, WatchError
from redis.lock import Lock
from rq import Queue
from rq.command import send_stop_job_command
from rq.exceptions import InvalidJobOperation, NoSuchJobError
from rq.job import Callback, Job, JobStatus
from rq.utils import as_text


LOGGER = logging.getLogger(__name__)


TERMINAL_STATUSES = {'done', 'failed', 'cancelled', 'expired'}
ACTIVE_STATUSES = {'billing_pending', 'queued', 'processing', 'finalizing', 'cancelling'}
JOB_OUTPUT_VERSIONS = {
    'plt_to_pdf': '14-plt-polygon-closures',
    'pdf_to_plt': '14-raster-layer-evidence',
    'pdf_to_pdf': '15-pagewise-print-guides',
    'pattern_pdf_to_plt': '2-whole-sheet',
    'pdf_preview': '12-instruction-review',
}
LONG_CONVERSION_JOB_TYPES = {'pdf_to_pdf', 'pattern_pdf_to_plt'}
CONVERSION_RESERVATION_SECONDS = 150 * 60
QUEUE_GRACE_SECONDS = 300
MAX_CONVERSION_ATTEMPTS = 2
REJECTED_RESERVATION = 'submission-rejected'


def conversion_timeout(job_type):
    if job_type in LONG_CONVERSION_JOB_TYPES:
        return max(10, int(os.getenv('PDF_TO_PDF_JOB_TIMEOUT_SECONDS', '210')))
    return max(10, int(os.getenv('PLT_JOB_TIMEOUT_SECONDS', '90')))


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
        default_timeout=conversion_timeout(None),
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


def _reservation_key(user_key, request_id, reservation_id):
    # A request ID can be authorized more than once, even within one second.
    return f'plt-converter:reservation:{user_key}:{request_id}:{reservation_id}'


def claim_unsubmitted_reservation(user_key, request_id, reservation_id, connection=None):
    """认领尚无任务的精确预留，拦住释放过程中迟到的同号请求。"""
    connection = connection or redis_connection()
    key = _reservation_key(user_key, request_id, reservation_id)
    billing_key = f'plt-converter:billing-request:{user_key}:{request_id}'
    with connection.pipeline() as pipe:
        pipe.watch(key, billing_key)
        value = pipe.get(key)
        if value:
            return as_text(value) == REJECTED_RESERVATION
        cached_id = pipe.get(billing_key)
        if cached_id:
            cached = load_job(as_text(cached_id), pipe)
            if cached and cached.get('reservation_id') == reservation_id:
                return False
        pipe.multi()
        pipe.setex(key, CONVERSION_RESERVATION_SECONDS, REJECTED_RESERVATION)
        pipe.execute()
    return True


def save_job(record, connection=None, *, pipeline=None):
    connection = connection or redis_connection()
    ttl = job_record_ttl(record)
    user_key = record.get('user_key')
    with (connection.pipeline() if pipeline is None else nullcontext(pipeline)) as pipe:
        pipe.setex(job_key(record['job_id']), ttl, json.dumps(record, ensure_ascii=False))
        if user_key and record.get('status') in ACTIVE_STATUSES:
            # Redis 7: a shorter job must not cut another job's slot lifetime.
            user_jobs = f"plt-converter:user-jobs:{user_key}"
            pipe.sadd(user_jobs, record['job_id'])
            pipe.expire(user_jobs, ttl, nx=True)
            pipe.expire(user_jobs, ttl, gt=True)
        if user_key and record.get('status') in ACTIVE_STATUSES | {'done'}:
            # Extend existing entries only. Never overwrite a newer submission
            # for the same input when an older worker saves progress or retries.
            if record.get('fingerprint'):
                pipe.expire(f"plt-converter:fingerprint:{user_key}:{record['fingerprint']}", ttl, gt=True)
            if record.get('billing_request_id'):
                pipe.expire(f"plt-converter:billing-request:{user_key}:{record['billing_request_id']}", ttl, gt=True)
                if record.get('reservation_id'):
                    key = _reservation_key(user_key, record['billing_request_id'], record['reservation_id'])
                    pipe.expire(key, ttl, gt=True)
        if pipeline is None:
            pipe.execute()
    return record


def job_record_ttl(record=None):
    retention = max(60, int(os.getenv('PLT_JOB_RETENTION_SECONDS', '1800')))
    if record and record.get('status') == 'finalizing':
        return max(retention, CONVERSION_RESERVATION_SECONDS + QUEUE_GRACE_SECONDS)
    if (record and record.get('status') in {'failed', 'cancelled'}
            and record.get('billing_request_id')
            and record.get('billing_released') is False
            and not record.get('billing_expired')
            and not record.get('billing_release_conflict')):
        return max(retention, CONVERSION_RESERVATION_SECONDS)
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
        return max(retention, queue_capacity * timeout * 2 + QUEUE_GRACE_SECONDS)

    # All conversion types compete for the same FIFO queue. Each attempt can
    # wait behind a full queue of the slower type, including when requeued.
    queue_capacity = max(1, int(os.getenv('PLT_QUEUE_MAX_PENDING', '20')))
    longest = max(conversion_timeout(None), conversion_timeout('pdf_to_pdf'))
    budget = queue_capacity * longest * MAX_CONVERSION_ATTEMPTS
    if record.get('billing_request_id') and record.get('billing_access_method') in {'free', 'ad'}:
        # Keep metadata through a delayed dispatch and the next cleanup pass.
        # Extending Redis retention never renews the backend reservation.
        budget = max(budget, CONVERSION_RESERVATION_SECONDS)
    return max(retention, budget + QUEUE_GRACE_SECONDS)


def update_job(job_id, connection=None, *, pipeline=None, **changes):
    connection = connection or redis_connection()
    record = load_job(job_id, connection)
    if not record:
        return None
    record.update(changes)
    record['updated_at'] = time.time()
    save_job(record, connection, pipeline=pipeline)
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
    return _rq_queue_load(conversion_queue(connection), 'PLT_QUEUE_MAX_PENDING')


def pdf_layout_queue_load(connection=None):
    return _rq_queue_load(pdf_layout_queue(connection), 'PDF_LAYOUT_QUEUE_MAX_PENDING')


def _rq_queue_load(queue, capacity_env):
    started = queue.started_job_registry
    started.cleanup()
    # RQ 单队列 Worker 先 LMOVE 再登记开始。一次读取三处，避免换队时漏算或重复计数。
    with queue.connection.pipeline() as pipe:
        pipe.lrange(queue.key, 0, -1)
        pipe.lrange(queue.intermediate_queue_key, 0, -1)
        pipe.zrange(started.key, 0, -1)
        waiting_ids, intermediate_ids, started_ids = map(set, pipe.execute())
    waiting_ids -= started_ids
    transitioning_ids = intermediate_ids - waiting_ids - started_ids
    processing = len(started_ids)
    if transitioning_ids:
        with queue.connection.pipeline() as pipe:
            for job_id in transitioning_ids:
                pipe.hget(Job.key_for(as_text(job_id)), 'status')
            # RQ 维护负责移除遗留项。已取消、已经结束或缺失的任务不占名额。
            processing += sum(
                as_text(status) in {JobStatus.QUEUED, JobStatus.STARTED}
                for status in pipe.execute() if status
            )
    return {
        'queued': len(waiting_ids),
        'processing': processing,
        'capacity': max(1, int(os.getenv(capacity_env, '20'))),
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


def completed_result_available(record, *, raise_read_error=False):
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
    return bool(_matching_result_size(record, raise_read_error=raise_read_error))


def verified_conversion_result_available(record):
    return bool(record and record.get('status') == 'done' and verified_conversion_result_size(record))


def _matching_result_size(record, *, raise_read_error=False):
    size = result_file_size(record.get('result_path'), raise_read_error=raise_read_error)
    expected_size = record.get('result_size_bytes')
    return size if not expected_size or size == expected_size else 0


def verified_conversion_result_size(record):
    """Return zero for missing or damaged results, and raise for transient I/O."""
    try:
        size = _matching_result_size(record, raise_read_error=True)
        if not size:
            return 0
        expected_digest = (record.get('result') or {}).get('result_sha1')
        with Path(record['result_path']).open('rb') as output:
            opened = os.fstat(output.fileno())
            if not stat.S_ISREG(opened.st_mode) or opened.st_size != size:
                return 0
            if expected_digest is not None:
                actual_digest = hashlib.file_digest(
                    output, lambda: hashlib.sha1(usedforsecurity=False),
                ).hexdigest()
                if actual_digest != expected_digest:
                    return 0
        return size
    except (FileNotFoundError, NotADirectoryError, IsADirectoryError):
        return 0
    except OSError as error:
        raise ConversionResultReadError from error


def result_file_size(result_path, *, raise_read_error=False):
    if not result_path:
        return 0
    try:
        info = Path(result_path).stat()
    except (FileNotFoundError, NotADirectoryError):
        return 0
    except OSError:
        if raise_read_error:
            raise
        return 0
    return info.st_size if stat.S_ISREG(info.st_mode) else 0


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


def _reservation_expired(record):
    # Old jobs without an admission timestamp still rely on the backend.
    # A replay cannot refresh this deadline. Only free/ad reservations are
    # covered here; the separate points/legacy paths keep their own rules.
    confirmed_at = record.get('billing_confirmed_at')
    if not record.get('billing_request_id') or record.get('billing_access_method') not in {'free', 'ad'}:
        return False
    expires_at = record.get('billing_expires_at')
    if isinstance(expires_at, (int, float)):
        return time.time() >= expires_at
    return isinstance(confirmed_at, (int, float)) and time.time() >= confirmed_at + CONVERSION_RESERVATION_SECONDS


def _fail_expired_conversion(record, connection):
    """Under the job lock, retire an elapsed reservation without touching a new one."""
    if not record or not _reservation_expired(record):
        return False
    # Authorization reclaims expired reservations before accepting new work.
    # A remote release here could instead free a newly issued request with
    # the same client ID (a reserved usage has no bound job ID yet).
    failed = update_job(
        record['job_id'], connection, status='failed', progress=0,
        error='转换额度预留已过期，请重新提交', finished_at=time.time(),
        billing_expired=True,
    )
    release_user_job(failed, connection)
    record_metric('failed', connection=connection)
    return True


def expire_queued_conversion(job_id, connection):
    """A worker may have started since we first observed this queue entry."""
    lock = acquire_job_lock(job_id, connection)
    try:
        latest = load_job(job_id, connection)
        if not latest or latest.get('status') not in {'queued', 'billing_pending'}:
            return
        if not _fail_expired_conversion(latest, connection):
            return
        rq_id = latest.get('rq_job_id') or job_id
        # A removed RQ job will not receive a normal result TTL.
        retention = max(60, int(os.getenv('PLT_JOB_RETENTION_SECONDS', '1800')))
        with connection.pipeline() as pipe:
            conversion_queue(connection).remove(rq_id, pipeline=pipe)
            pipe.expire(Job.key_for(rq_id), retention)
            pipe.execute()
    finally:
        lock.release()


def _superseded_reservation(record, billing_status, reservation_id, connection):
    if billing_status not in {'reserved', 'held'}:
        return False
    if not _reservation_expired(record):
        return bool(reservation_id and record.get('reservation_id') != reservation_id)
    # The backend has reissued the request ID. An old finalizer can still
    # verify its original result, but neither index may replay its job here.
    if record.get('status') in {'queued', 'billing_pending'}:
        expire_queued_conversion(record['job_id'], connection)
    return True


def _reservation_timestamp(value):
    """Backend ISO timestamps without an explicit offset use Beijing time."""
    if not isinstance(value, str) or len(value) < 19 or value[10] not in {'T', ' '}:
        return None
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone(timedelta(hours=8)))
        return parsed.timestamp()
    except (ValueError, OverflowError, OSError):
        return None


def _watch_submission_lock(pipe, lock):
    if not isinstance(lock, Lock):
        return
    pipe.watch(lock.name)
    token = pipe.get(lock.name)
    if token is None or pipe.get_encoder().encode(token) != lock.local.token:
        raise WatchError('转换提交锁已失效')


def _release_submission_lock(lock):
    try:
        lock.release()
    except RedisError:
        # 解锁结果不改变已提交任务，旧租约会由 Redis 到期回收。
        LOGGER.warning('转换提交锁已失效或暂时无法确认释放')


def _cache_replayed_submission(key, record, connection, lock, *, count_deduplication=False):
    try:
        if key:
            with connection.pipeline() as pipe:
                _watch_submission_lock(pipe, lock)
                pipe.multi()
                pipe.setex(key, job_record_ttl(record), record['job_id'])
                pipe.execute()
    except WatchError:
        raise
    except RedisError:
        # 已找到的原任务仍能返回，补索引失败不影响这次接单结果。
        LOGGER.warning('暂时无法更新已接单转换的重放索引')
    if count_deduplication:
        _record_queue_metric('deduplicated', connection)


def _check_reservation_submission(value):
    if value and as_text(value) == REJECTED_RESERVATION:
        raise SubmissionReservationRejected('转换提交未完成，请稍后重试', retry_after=2)


def submit_job(
    job_type, source, filename, options, user_key, connection=None,
    billing_request_id=None, billing_access_method=None,
    billing_status=None, billing_job_id=None, billing_expires_at=None,
    reservation_expires_at=None, reservation_id=None,
):
    connection = connection or redis_connection()
    try:
        cleanup_expired_job_files(connection)
    except RedisError as error:
        if billing_request_id:
            raise SubmissionStateUncertain('暂时无法核对转换任务是否接单') from error
        raise
    output_version = JOB_OUTPUT_VERSIONS.get(job_type, '1')
    fingerprint = submission_fingerprint(job_type, source, filename, options, output_version)
    fingerprint_key = f'plt-converter:fingerprint:{user_key}:{fingerprint}'
    rate_checked = False
    no_job_committed = False

    def submit_locked(lock):
        nonlocal rate_checked, no_job_committed
        billing_key = None
        reservation_key = None
        if billing_request_id:
            billing_key = f'plt-converter:billing-request:{user_key}:{billing_request_id}'
            cached_job_id = connection.get(billing_key)
            if isinstance(cached_job_id, bytes):
                cached_job_id = cached_job_id.decode('utf-8')
            selected_id = cached_job_id
            if billing_status == 'active':
                # A bound job is authoritative, even when the caller received
                # its response after a later authorization populated the cache.
                selected_id = billing_job_id
            elif billing_status in {'reserved', 'held'} and reservation_id:
                reservation_key = _reservation_key(user_key, billing_request_id, reservation_id)
                reserved_job_id = connection.get(reservation_key)
                _check_reservation_submission(reserved_job_id)
                selected_id = reserved_job_id or cached_job_id
                if isinstance(selected_id, bytes):
                    selected_id = selected_id.decode('utf-8')
            elif not selected_id and billing_job_id:
                selected_id = billing_job_id
            billing_job = load_job(selected_id, connection) if selected_id else None
            if billing_job and (
                billing_job.get('user_key') != user_key
                or billing_job.get('billing_request_id') != billing_request_id
                or _superseded_reservation(billing_job, billing_status, reservation_id, connection)
            ):
                billing_job = None
            # 已绑定请求必须区分成品失效和暂时读盘失败，后者要继续重试同一编号。
            result_available = (
                verified_conversion_result_available if billing_status == 'active'
                else completed_result_available
            )
            if billing_job and (
                billing_job.get('status') in ACTIVE_STATUSES
                or result_available(billing_job)
            ):
                if not matches_billing_submission(billing_job, job_type, source, filename, options, connection):
                    raise SubmissionConflict('转换请求编号已用于不同文件或参数，请重新提交')
                if not cached_job_id:
                    _cache_replayed_submission(billing_key, billing_job, connection, lock)
                billing_job['deduplicated'] = True
                return billing_job
            if billing_status == 'active':
                raise SubmissionConflict(
                    '原转换任务已过期或结果不可用，请重新发起转换',
                    code='conversion_result_unavailable',
                )

        existing_id = connection.get(fingerprint_key)
        if isinstance(existing_id, bytes):
            existing_id = existing_id.decode('utf-8')
        existing = load_job(existing_id, connection) if existing_id else None
        same_billing_request = (
            not billing_request_id
            or existing and existing.get('billing_request_id') == billing_request_id
        )
        if (existing and same_billing_request
                and existing.get('status') in ACTIVE_STATUSES | {'done'}
                and not _superseded_reservation(existing, billing_status, reservation_id, connection)):
            if existing.get('status') in ACTIVE_STATUSES or completed_result_available(existing):
                existing['deduplicated'] = True
                _cache_replayed_submission(billing_key, existing, connection, lock, count_deduplication=True)
                return existing

        if not rate_checked:
            enforce_rate_limit(user_key, connection)
            rate_checked = True
        enforce_user_capacity(user_key, connection)
        load = queue_load(connection)
        if load['queued'] + load['processing'] >= load['capacity']:
            _record_queue_metric('rejected_queue_full', connection)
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
            # Keep the original authorization identity verbatim, separately
            # from the deadline that the backend may update at admission.
            'reservation_expires_at': reservation_expires_at,
            'reservation_id': reservation_id,
            'billing_expires_at': _reservation_timestamp(billing_expires_at)
            if job_type == 'pdf_to_pdf' and billing_access_method == 'free' else None,
            'billing_confirmed': not bool(billing_request_id),
        }
        retention = max(60, int(os.getenv('PLT_JOB_RETENTION_SECONDS', '1800')))
        active_ttl = job_record_ttl(record)

        queue = conversion_queue(connection)
        from .tasks import mark_job_failed, mark_job_stopped

        try:
            # 让消费者和重放请求同时看到任务记录、索引和队列项。
            with connection.pipeline() as pipe:
                _watch_submission_lock(pipe, lock)
                if reservation_key:
                    # 无任务释放也使用这个键，认领和接单只能有一个先提交。
                    pipe.watch(reservation_key)
                    _check_reservation_submission(pipe.get(reservation_key))
                queue.enqueue_call(
                    'app.tasks.execute_job',
                    args=(job_id,),
                    job_id=record['rq_job_id'],
                    timeout=conversion_timeout(job_type),
                    result_ttl=retention,
                    failure_ttl=retention,
                    on_failure=Callback(mark_job_failed),
                    on_stopped=Callback(mark_job_stopped),
                    pipeline=pipe,
                )
                save_job(record, connection, pipeline=pipe)
                pipe.setex(fingerprint_key, active_ttl, job_id)
                if billing_key:
                    pipe.setex(billing_key, active_ttl, job_id)
                    if reservation_key:
                        pipe.setex(reservation_key, active_ttl, job_id)
                pipe.execute()
        except RedisError as error:
            # WATCH 生效时 redis-py 也会把 EXEC 断连报告为 WatchError。
            try:
                submitted = load_job(job_id, connection)
                rq_job_exists = connection.exists(Job.key_for(record['rq_job_id']))
                if not submitted and not rq_job_exists and not isinstance(error, WatchError):
                    no_job_committed = not isinstance(lock, Lock) or lock.owned()
            except RedisError as verify_error:
                raise SubmissionStateUncertain('暂时无法核对转换任务是否接单') from verify_error
            if submitted and rq_job_exists:
                _record_queue_metric('submitted', connection)
                return submitted
            if submitted or rq_job_exists:
                raise SubmissionStateUncertain('暂时无法核对转换任务是否接单') from error
            if not isinstance(error, WatchError) and not no_job_committed:
                raise WatchError('转换提交锁已失效') from error
            raise
        _record_queue_metric('submitted', connection)
        return record

    # 租约失效后重新检查请求编号与预留标识，再决定是否需要创建任务。
    for attempt in range(2):
        no_job_committed = False
        lock = connection.lock('plt-converter:submit-lock', timeout=15, blocking_timeout=5)
        try:
            if not lock.acquire(blocking=True):
                # 没拿到锁，无法确认同号重放是否正在为这份预留接单。
                error_type = SubmissionLockBusy if billing_request_id else QueueRejected
                raise error_type('服务器正忙，请稍后重试', retry_after=2)
            try:
                return submit_locked(lock)
            except QueueRejected as error:
                try:
                    still_owned = not isinstance(lock, Lock) or lock.owned()
                except RedisError as verify_error:
                    raise SubmissionStateUncertain('暂时无法核对转换任务是否接单') from verify_error
                if not still_owned:
                    raise WatchError('转换提交锁已失效') from error
                raise
            finally:
                _release_submission_lock(lock)
        except WatchError as error:
            if attempt:
                raise SubmissionStateUncertain('暂时无法核对转换任务是否接单') from error
        except (SubmissionStateUncertain, SubmissionReservationRejected):
            raise
        except RedisError as error:
            if billing_request_id and (attempt or not no_job_committed):
                raise SubmissionStateUncertain('暂时无法核对转换任务是否接单') from error
            raise
        except (QueueRejected, OSError) as error:
            if attempt and billing_request_id:
                raise SubmissionStateUncertain('暂时无法核对转换任务是否接单') from error
            raise


def enqueue_pdf_layout_suggestion(
    job_id, user_key, connection=None, retry_failed=False, metadata_mode=None,
    page_indexes=None, *, simple_mode=False, shared_layout=False,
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
            or result.get('layout_suggestion_simple_mode', False) != simple_mode
            or result.get('layout_suggestion_shared_layout', False) != shared_layout
            or result.get('layout_suggestion_mode') != metadata_mode
            or result.get('layout_suggestion_page_indexes') != normalized_pages
        ):
            obsolete_attempt = result.get('layout_suggestion_attempt')
            obsolete_queued = (
                result.get('layout_suggestion_status') == 'queued' and obsolete_attempt is not None
            )
            result.pop('layout_suggestion', None)
            result.pop('layout_suggestion_status', None)
            result.pop('layout_suggestion_error', None)
            result['layout_suggestion_algorithm_version'] = PDF_LAYOUT_ALGORITHM_VERSION
            result['layout_suggestion_max_blank_cells'] = max_blank_cells
            result['layout_suggestion_mode'] = metadata_mode
            result['layout_suggestion_simple_mode'] = simple_mode
            result['layout_suggestion_shared_layout'] = shared_layout
            result['layout_suggestion_page_indexes'] = normalized_pages
            result['layout_suggestion_attempt'] = int(result.get('layout_suggestion_attempt', 0)) + 1
            if obsolete_queued:
                # 同一预览换了分析范围。撤下还在排队的旧项；已经取出的工作进程会核对尝试编号。
                obsolete_id = f'{job_id}:layout-suggestion:{obsolete_attempt}'
                with connection.pipeline() as pipe:
                    record = update_job(job_id, connection, pipeline=pipe, result=result)
                    pdf_layout_queue(connection).remove(obsolete_id, pipeline=pipe)
                    pipe.expire(Job.key_for(obsolete_id), job_record_ttl(), nx=True)
                    pipe.execute()
            else:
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
                _record_queue_metric('rejected_pdf_layout_queue_full', connection)
                raise QueueRejected('智能排版任务已排满，请稍后重试', retry_after=10)
            attempt = int(result.get('layout_suggestion_attempt', 0)) + 1
            result.update({
                'layout_suggestion_status': 'queued',
                'layout_suggestion_error': None,
                'layout_suggestion_attempt': attempt,
            })
            retention = max(60, int(os.getenv('PLT_JOB_RETENTION_SECONDS', '1800')))
            timeout = max(10, int(os.getenv(
                'PDF_LAYOUT_OPTIMIZER_TIMEOUT_SECONDS',
                os.getenv('PLT_JOB_TIMEOUT_SECONDS', '90'),
            )))
            from .tasks import (
                mark_pdf_layout_suggestion_failed,
                mark_pdf_layout_suggestion_stopped,
            )
            rq_job_id = f'{job_id}:layout-suggestion:{attempt}'
            try:
                with connection.pipeline() as pipe:
                    pdf_layout_queue(connection).enqueue_call(
                        'app.tasks.execute_pdf_layout_suggestion',
                        args=(job_id, attempt),
                        job_id=rq_job_id,
                        timeout=timeout,
                        result_ttl=retention,
                        failure_ttl=retention,
                        on_failure=Callback(mark_pdf_layout_suggestion_failed),
                        on_stopped=Callback(mark_pdf_layout_suggestion_stopped),
                        pipeline=pipe,
                    )
                    record = update_job(job_id, connection, pipeline=pipe, result=result)
                    pipe.execute()
            except Exception as error:
                if isinstance(error, RedisError):
                    submitted = load_job(job_id, connection)
                    submitted_result = (submitted or {}).get('result') or {}
                    if (submitted_result.get('layout_suggestion_attempt') == attempt
                            and connection.exists(Job.key_for(rq_job_id))):
                        return submitted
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


def cancel_job(job_id, user_key=None, connection=None, expected_type=None, only_unconfirmed=False):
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
        # A replay can confirm admission while the first HTTP call is still
        # in flight. Rollback must use the current state under this same lock.
        if only_unconfirmed and (
            record.get('status') != 'billing_pending' or record.get('billing_confirmed')
        ):
            return record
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
            # RQ 1.16 keeps queued job hashes and canceled registry members
            # indefinitely. Preserve the hash briefly for workers that
            # already dequeued it, and drop the registry entry immediately.
            retention = job_record_ttl()
            try:
                with connection.pipeline() as pipe:
                    if not rq_job.is_canceled:
                        rq_job.cancel(pipeline=pipe)
                    conversion_queue(connection).canceled_job_registry.remove(rq_job, pipeline=pipe)
                    pipe.expire(rq_job.key, retention)
                    record = update_job(
                        job_id, connection, pipeline=pipe,
                        status='cancelled', finished_at=time.time(), progress=0,
                    )
                    release_user_job(record, connection, pipeline=pipe)
                    pipe.execute()
            except RedisError:
                cancelled = load_job(job_id, connection)
                if not cancelled or cancelled.get('status') != 'cancelled':
                    raise
                record = cancelled
            _record_queue_metric('cancelled', connection)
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


def confirm_job_billing(job_id, user_key, connection=None, billing_expires_at=None):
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
            # A server timestamp includes the time spent waiting for its reply.
            # Legacy replies leave the original free-repage deadline intact.
            expires_at = _reservation_timestamp(billing_expires_at)
            if expires_at is None:
                expires_at = record.get('billing_expires_at')
            record = update_job(
                job_id,
                connection,
                status='queued',
                billing_confirmed=True,
                # This follows admission. Replays and requeues must not reset it.
                billing_confirmed_at=time.time(),
                billing_expires_at=expires_at,
            )
        return record
    finally:
        lock.release()


def record_metric(name, amount=1, connection=None):
    connection = connection or redis_connection()
    connection.hincrby(metric_key(), name, amount)


def _record_queue_metric(name, connection):
    try:
        record_metric(name, connection=connection)
    except RedisError:
        LOGGER.warning('转换队列统计更新失败，指标 %s', name)


def release_user_job(record, connection=None, *, pipeline=None):
    if not record or not record.get('user_key') or not record.get('job_id'):
        return
    target = pipeline if pipeline is not None else connection or redis_connection()
    target.srem(f"plt-converter:user-jobs:{record['user_key']}", record['job_id'])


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


class ConversionResultReadError(Exception):
    """An I/O error prevented verification of a conversion result."""


class SubmissionStateUncertain(RedisError):
    """接单结果未确定，调用者应保留本次计费预留以供同号重试。"""


class SubmissionConflict(ValueError):
    """Preserve an existing job when a repeated request cannot be replayed."""

    def __init__(self, message, *, code=None):
        super().__init__(message)
        self.code = code


class QueueRejected(Exception):
    def __init__(self, message, retry_after=10):
        super().__init__(message)
        self.retry_after = retry_after


class SubmissionLockBusy(QueueRejected):
    """同号可能正在接单，保留计费预留并沿用队列繁忙的响应。"""


class SubmissionReservationRejected(QueueRejected):
    """这份预留已进入未接单释放流程，禁止迟到请求继续使用。"""

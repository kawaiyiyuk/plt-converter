import hashlib
import signal
import threading
from contextlib import contextmanager, nullcontext
import os
import shutil
import time
import math
from pathlib import Path
from rq import job as rq_job
from rq.exceptions import NoSuchJobError
from rq.job import Callback, Job, JobStatus
from rq.timeouts import JobTimeoutException, UnixSignalDeathPenalty

from .job_queue import (
    _fail_expired_conversion,
    _reservation_expired,
    expire_queued_conversion,
    ACTIVE_STATUSES,
    ConversionResultReadError,
    MAX_CONVERSION_ATTEMPTS,
    QueueRejected,
    acquire_job_lock,
    conversion_queue,
    conversion_timeout,
    job_record_ttl,
    load_job,
    metric_key,
    record_metric,
    redis_connection,
    release_user_job,
    TERMINAL_STATUSES,
    update_job,
    verified_conversion_result_size,
)
from .billing import BillingRejected, commit_conversion, release_conversion
from .services.pdf_renderer import render_pdf
from .services.pdf_layout_optimizer import optimize_conversion_layout as optimize_pdf_layout
from .services.pdf_to_plt import (
    convert_pdf_to_plt,
    inspect_pdf,
    read_pdf_layout_metadata,
)
from .services.pdf_to_pdf import convert_pdf_to_pdf
from .services.pattern_pdf_to_plt import convert_pattern_pdf_to_plt
from .services.plt_conversion_parser import parse_conversion_plt


_PLT_DIMENSION_NOISE_MM = 1e-9


def _requires_conversion_billing(record):
    return bool(record and (
        record.get('job_type') in {'pdf_to_pdf', 'pattern_pdf_to_plt'}
        or record.get('billing_access_method') in {'ad', 'free'}
    ))


def _reservation_options(record):
    return {key: record[key] for key in ('reservation_expires_at', 'reservation_id') if record.get(key)}


def release_failed_conversion_billing(record):
    if not _requires_conversion_billing(record) or _reservation_expired(record):
        return False
    user_key = str(record.get('user_key') or '')
    request_id = record.get('billing_request_id')
    job_id = record.get('job_id')
    if not user_key.startswith('user:') or not request_id or not job_id:
        return False
    try:
        options = {'rollback_completed': True} if record.get('billing_release_completed') else {}
        return bool(release_conversion(int(user_key.split(':', 1)[1]), request_id, job_id, **options, **_reservation_options(record)))
    except Exception:
        # Preserve the original conversion failure. A reserved usage that cannot be
        # released immediately still expires in the main backend.
        return False


def settle_release_with_conflict_guard(record, connection, release_fn):
    """Release one terminal job's usage and persist the authoritative result.

    A backend 409 means the job number no longer matches the billing record, so
    the conflict is stored once and never retried as a temporary failure.
    Other failures stay retryable and are re-raised for the caller to decide
    whether to surface them to a client.
    """
    if record.get('billing_released') is True or record.get('billing_release_conflict') is True:
        return record, bool(record.get('billing_released'))
    if record.get('billing_expired'):
        return record, True
    if _reservation_expired(record) and not record.get('billing_release_completed'):
        return update_job(record['job_id'], connection, billing_expired=True), True
    user_key = str(record.get('user_key') or '')
    request_id = record.get('billing_request_id')
    job_id = record.get('job_id')
    if not user_key.startswith('user:') or not request_id or not job_id:
        if job_id:
            return update_job(job_id, connection, billing_released=False), False
        return record, False
    try:
        user_id = int(user_key.split(':', 1)[1])
    except ValueError:
        return update_job(job_id, connection, billing_released=False), False
    release_options = {'rollback_completed': True} if record.get('billing_release_completed') else {}
    try:
        if _reservation_expired(record):
            # A missing output may need compensation for an earlier successful
            # commit. Recheck on every attempt, including after a lost reply.
            from .billing import verify_completed_conversion
            if not verify_completed_conversion(user_id, request_id, job_id):
                raise BillingRejected('转换额度确认暂时不可用，请稍后重试', 503)
        released = bool(release_fn(
            user_id, request_id, job_id, **release_options, **_reservation_options(record),
        ))
    except BillingRejected as error:
        if error.status_code != 409:
            update_job(job_id, connection, billing_released=False)
            raise
        changes = {
            'billing_released': False,
            'billing_release_conflict': True,
            'billing_release_error': str(error),
        }
        if record.get('status') == 'failed' and not record.get('error'):
            changes['error'] = str(error)
        return update_job(job_id, connection, **changes), False
    return update_job(job_id, connection, billing_released=released), released


def persist_terminal_conversion_billing_release(record, connection):
    """Release a failed/cancelled free or ad-backed job and persist the result."""
    if not _requires_conversion_billing(record):
        return record
    try:
        settled, _released = settle_release_with_conflict_guard(
            record, connection, release_conversion,
        )
    except Exception:
        # Preserve the original conversion failure. A reserved usage that cannot
        # be released immediately still expires in the main backend and is
        # retried when the client polls the terminal job.
        if record.get('job_id'):
            return update_job(record['job_id'], connection, billing_released=False)
        return record
    return settled


def commit_successful_conversion_billing(record):
    if not _requires_conversion_billing(record):
        return False
    user_key = str(record.get('user_key') or '')
    request_id = record.get('billing_request_id')
    job_id = record.get('job_id')
    if not user_key.startswith('user:') or not request_id or not job_id:
        raise ValueError('转换任务缺少额度信息')
    user_id = int(user_key.split(':', 1)[1])
    if _reservation_expired(record):
        # A prior commit may have succeeded with its response lost. Check the
        # original job read-only: a new reservation may now share its request ID.
        from .billing import verify_completed_conversion
        if not verify_completed_conversion(user_id, request_id, job_id):
            raise BillingRejected('转换额度确认暂时不可用，请稍后重试', 503)
    else:
        commit_conversion(user_id, request_id, job_id, completed=True, **_reservation_options(record))
    return True


def finalize_ready_conversion_job(job_id, connection=None):
    """Retry billing for a saved output before making the result visible."""
    connection = connection or redis_connection()
    lock = acquire_job_lock(job_id, connection)
    try:
        record = load_job(job_id, connection)
        if not record or record.get('status') != 'finalizing':
            return record
        try:
            size = verified_conversion_result_size(record)
            if size and commit_successful_conversion_billing(record):
                # 计次回执期间成品也可能消失。发布前仍用原任务的规则复核。
                if verified_conversion_result_size(record) != size:
                    size = 0
            if not size:
                raise ValueError('转换结果文件不存在或不完整')
        except ConversionResultReadError as error:
            raise BillingRejected('暂时无法读取成品，请稍后重试', 503) from error
        except BillingRejected as error:
            if error.status_code >= 500:
                raise
            failure = str(error)
        except ValueError as error:
            failure = str(error)
        else:
            done = update_job(
                job_id, connection, status='done', progress=100,
                finished_at=time.time(), result_size_bytes=size,
            )
            release_user_job(done, connection)
            return done

        failed = update_job(
            job_id, connection, status='failed', progress=0,
            error=failure, finished_at=time.time(),
            billing_release_completed=not size,
        )
        persist_terminal_conversion_billing_release(failed, connection)
        release_user_job(load_job(job_id, connection), connection)
        return load_job(job_id, connection)
    finally:
        lock.release()


def reconcile_finalizing_jobs(connection=None):
    """Settle saved outputs, expired reservations and failed worker attempts."""
    connection = connection or redis_connection()
    jobs_root = Path(os.getenv('PLT_TEMP_FOLDER', '/tmp/plt-converter')) / 'jobs'
    if not jobs_root.exists():
        return 0
    completed = 0
    for job_folder in jobs_root.iterdir():
        if not job_folder.is_dir():
            continue
        record = load_job(job_folder.name, connection)
        if not record or record.get('status') not in ACTIVE_STATUSES:
            continue
        try:
            if record['status'] == 'finalizing':
                finalized = finalize_ready_conversion_job(record['job_id'], connection)
                if finalized and finalized.get('status') == 'done':
                    completed += 1
            elif record['status'] == 'queued' and _reservation_expired(record):
                expire_queued_conversion(record['job_id'], connection)
            else:
                try:
                    job = Job.fetch(record.get('rq_job_id') or record['job_id'], connection=connection)
                except NoSuchJobError:
                    if record['status'] == 'queued' and record.get('retry_count', 0) > 0:
                        fail_missing_retry_attempt(record, connection)
                    continue
                rq_status = job.get_status(refresh=False)
                if rq_status in {JobStatus.CANCELED, JobStatus.STOPPED}:
                    mark_job_stopped(job, connection)
                elif rq_status in {JobStatus.FAILED, JobStatus.FINISHED}:
                    mark_work_horse_exit(job)
        except (BillingRejected, QueueRejected):
            continue
    return completed


def _update_job_progress(job_id, connection, progress):
    """Update progress without racing cancellation or a terminal transition."""
    lock = acquire_job_lock(job_id, connection)
    try:
        record = load_job(job_id, connection)
        if not record or record.get('status') in TERMINAL_STATUSES:
            return record
        if record.get('cancel_requested') or record.get('status') == 'cancelling':
            return record
        return update_job(job_id, connection, progress=progress)
    finally:
        lock.release()


@contextmanager
def _preserve_pdf_timeout():
    """MuPDF 原生回调可能吞掉 RQ 超时或丢失异常链。只记录真实的工作进程中断。"""
    if not hasattr(signal, 'SIGALRM') or threading.current_thread() is not threading.main_thread():
        yield
        return
    original = signal.getsignal(signal.SIGALRM)
    if not isinstance(getattr(original, '__self__', None), UnixSignalDeathPenalty):
        yield
        return

    timeout = None

    def remember(signum, frame):
        nonlocal timeout
        try:
            original(signum, frame)
        except JobTimeoutException as error:
            timeout = error
            raise

    # 不设置、取消或延长计时器。执行完当前步骤即交还给 RQ 的原处理器。
    signal.signal(signal.SIGALRM, remember)
    try:
        yield
    finally:
        if signal.getsignal(signal.SIGALRM) is remember:
            signal.signal(signal.SIGALRM, original)
        if timeout is not None:
            raise timeout from None


def execute_job(job_id):
    connection = redis_connection()
    confirmation_deadline = time.monotonic() + max(
        2,
        int(os.getenv('CONVERSION_BILLING_CONFIRM_TIMEOUT_SECONDS', '12')),
    )
    while True:
        pending = load_job(job_id, connection)
        if not pending or pending.get('status') != 'billing_pending':
            break
        if time.monotonic() >= confirmation_deadline:
            lock = acquire_job_lock(job_id, connection)
            try:
                latest = load_job(job_id, connection)
                if latest and latest.get('status') == 'billing_pending':
                    failed = update_job(
                        job_id,
                        connection,
                        status='failed',
                        error='转换计费确认超时',
                        finished_at=time.time(),
                    )
                    release_user_job(failed, connection)
                    persist_terminal_conversion_billing_release(failed, connection)
                    return None
            finally:
                lock.release()
            # Admission may have won the same lock while the worker waited.
            pending = latest
            break
        time.sleep(0.05)

    if pending and pending.get('status') == 'finalizing':
        finalized = finalize_ready_conversion_job(job_id, connection)
        return (finalized or {}).get('result') if finalized and finalized.get('status') == 'done' else None

    lock = acquire_job_lock(job_id, connection)
    try:
        record = load_job(job_id, connection)
        if not record or record.get('status') in TERMINAL_STATUSES:
            release_user_job(record, connection)
            return None
        current = rq_job.get_current_job()
        if current and record.get('rq_job_id') and current.id != record['rq_job_id']:
            return None
        if record.get('status') == 'finalizing':
            return None
        if record.get('cancel_requested'):
            cancelled = update_job(
                job_id,
                connection,
                status='cancelled',
                finished_at=time.time(),
                progress=0,
            )
            persist_terminal_conversion_billing_release(cancelled, connection)
            release_user_job(load_job(job_id, connection), connection)
            return None
        if _fail_expired_conversion(record, connection):
            return None
        started = time.time()
        update_job(job_id, connection, status='processing', progress=5, started_at=started)
    finally:
        lock.release()
    try:
        try:
            handles_pdf = record.get('job_type') in ('pdf_to_plt', 'pdf_preview')
            with _preserve_pdf_timeout() if handles_pdf else nullcontext():
                result = _execute(record, connection)
        except Exception as exc:
            # PyMuPDF 校验内嵌 SVG 时可能把 RQ 中断包装成文件损坏。
            # 只按实际异常链还原超时，不能按错误文案或耗时猜测。
            if record.get('job_type') in ('pdf_to_plt', 'pdf_preview'):
                cause = exc.__cause__
                visited = set()
                while cause is not None and id(cause) not in visited:
                    if isinstance(cause, JobTimeoutException):
                        raise cause from None
                    visited.add(id(cause))
                    cause = cause.__cause__
            raise
        result_path = result.get('result_path')
        # 使用生成时已知的字节数，暂时读不到磁盘也能保存原成品等待核验。
        result_size_bytes = result.pop('result_size_bytes', None)
        lock = acquire_job_lock(job_id, connection)
        try:
            latest = load_job(job_id, connection)
            if latest and latest.get('cancel_requested'):
                cancelled = update_job(
                    job_id,
                    connection,
                    status='cancelled',
                    finished_at=time.time(),
                    progress=0,
                )
                persist_terminal_conversion_billing_release(cancelled, connection)
                release_user_job(load_job(job_id, connection), connection)
                return None
            finished = time.time()
            needs_finalization = bool(result_path) or _requires_conversion_billing(latest or record)
            if needs_finalization:
                update_job(
                    job_id, connection, status='finalizing', progress=95,
                    result=result, result_path=result_path, result_size_bytes=result_size_bytes,
                    duration_ms=round((finished - started) * 1000),
                )
            else:
                update_job(
                    job_id, connection, status='done', progress=100,
                    result=result, result_path=result_path, result_size_bytes=result_size_bytes,
                    finished_at=finished,
                    duration_ms=round((finished - started) * 1000),
                )
        finally:
            lock.release()
        if needs_finalization:
            finalized = finalize_ready_conversion_job(job_id, connection)
            if not finalized or finalized.get('status') != 'done':
                return None
        release_user_job(load_job(job_id, connection), connection)
        record_metric('completed', connection=connection)
        connection.hincrby('plt-converter:metrics', 'duration_ms_total', round((finished - started) * 1000))
        return result
    except (OSError, TimeoutError, JobTimeoutException) as error:
        lock = acquire_job_lock(job_id, connection)
        try:
            latest = load_job(job_id, connection)
            if latest and latest.get('status') in {'finalizing', 'done'}:
                return latest.get('result')
            if latest and (latest.get('cancel_requested') or latest.get('status') == 'cancelling'):
                cancelled = update_job(
                    job_id,
                    connection,
                    status='cancelled',
                    progress=0,
                    finished_at=time.time(),
                )
                persist_terminal_conversion_billing_release(cancelled, connection)
                release_user_job(load_job(job_id, connection), connection)
                record_metric('cancelled', connection=connection)
                return None
            retries = int((latest or {}).get('retry_count', 0))
            if retries + 1 < MAX_CONVERSION_ATTEMPTS:
                enqueue_retry(job_id, connection, retries)
                return None
            finished = time.time()
            update_job(
                job_id,
                connection,
                status='failed',
                progress=0,
                error=_conversion_failure_message(record, error),
                finished_at=finished,
                duration_ms=round((finished - started) * 1000),
            )
            release_user_job(load_job(job_id, connection), connection)
            record_metric('failed', connection=connection)
            persist_terminal_conversion_billing_release(latest or record, connection)
        finally:
            lock.release()
        raise
    except Exception as error:
        lock = acquire_job_lock(job_id, connection)
        try:
            latest = load_job(job_id, connection)
            if latest and latest.get('status') in {'finalizing', 'done'}:
                return latest.get('result')
            cancelled = latest and (
                latest.get('cancel_requested') or latest.get('status') == 'cancelling'
            )
            finished = time.time()
            update_job(
                job_id,
                connection,
                status='cancelled' if cancelled else 'failed',
                progress=0,
                error=None if cancelled else (str(error) or error.__class__.__name__),
                finished_at=finished,
                duration_ms=round((finished - started) * 1000),
            )
            release_user_job(load_job(job_id, connection), connection)
            record_metric('cancelled' if cancelled else 'failed', connection=connection)
            if cancelled:
                persist_terminal_conversion_billing_release(
                    load_job(job_id, connection),
                    connection,
                )
            else:
                persist_terminal_conversion_billing_release(latest or record, connection)
        finally:
            lock.release()
        raise


def _conversion_failure_message(record, error):
    """耗尽既有重试后再给出按裁片分批的提示，保留非超时错误的具体原因。"""
    if isinstance(error, (TimeoutError, JobTimeoutException)):
        if record.get('job_type') == 'pdf_to_plt':
            return 'PDF 转 PLT 超时，请按裁片分批转换。请将同一裁片所在的页面放在同一批。'
        if record.get('job_type') == 'pdf_preview':
            return 'PDF 预览超时，请按裁片分批转换。请将同一裁片的页面放在同一份 PDF 中。'
    return str(error) or error.__class__.__name__


def mark_job_failed(job, connection, type_, value, traceback):
    transient = isinstance(type_, type) and issubclass(type_, (OSError, TimeoutError, JobTimeoutException))
    _settle_failed_attempt(job, connection, f'{type_.__name__}: {value}', transient=transient,
                           timeout_error=value if isinstance(value, (TimeoutError, JobTimeoutException)) else None)


def mark_work_horse_exit(job):
    _settle_failed_attempt(job, job.connection, '转换进程意外结束，请重试')


def fail_missing_retry_attempt(observed, connection):
    task_id = observed['job_id']
    lock = acquire_job_lock(task_id, connection)
    try:
        latest = load_job(task_id, connection)
        if not latest or latest['status'] != 'queued':
            return
        attempt_id = latest.get('rq_job_id')
        if not attempt_id or attempt_id != observed.get('rq_job_id'):
            return
        if not connection.exists(Job.key_for(attempt_id)):
            _fail_conversion_attempt(latest, connection, '转换任务重试未入队，请重试')
    finally:
        lock.release()


def _fail_conversion_attempt(record, connection, message):
    failed = update_job(
        record['job_id'], connection, status='failed', progress=0,
        error=message, finished_at=time.time(),
    )
    release_user_job(failed, connection)
    record_metric('failed', connection=connection)
    persist_terminal_conversion_billing_release(failed, connection)


def _settle_failed_attempt(job, connection, message, transient=False, timeout_error=None):
    task_id = job.args[0] if job.args else job.id.split(':', 1)[0]
    lock = acquire_job_lock(task_id, connection)
    try:
        record = load_job(task_id, connection)
        if not record:
            return
        if record.get('rq_job_id') and record['rq_job_id'] != job.id:
            return  # A late callback belongs to an earlier attempt.
        if record.get('status') in TERMINAL_STATUSES:
            release_user_job(record, connection)
            return
        if record.get('status') == 'finalizing':
            return
        if record.get('cancel_requested') or record.get('status') == 'cancelling':
            cancelled = update_job(
                task_id,
                connection,
                status='cancelled',
                progress=0,
                finished_at=time.time(),
            )
            persist_terminal_conversion_billing_release(cancelled, connection)
            release_user_job(load_job(task_id, connection), connection)
            record_metric('cancelled', connection=connection)
            return
        retries = int(record.get('retry_count', 0))
        if transient and retries + 1 < MAX_CONVERSION_ATTEMPTS:
            enqueue_retry(task_id, connection, retries)
            return
        if timeout_error is not None and record['job_type'] in ('pdf_to_plt', 'pdf_preview'):
            message = _conversion_failure_message(record, timeout_error)
        _fail_conversion_attempt(record, connection, message)
    finally:
        lock.release()


def enqueue_retry(task_id, connection, retries):
    record = load_job(task_id, connection)
    if not record or _fail_expired_conversion(record, connection):
        return False
    rq_job_id = f'{task_id}:{retries + 1}'
    retention = job_record_ttl()
    try:
        # Both readers must see the old attempt or the new attempt. If
        # the child is killed before EXEC, RQ still owns the old attempt.
        with connection.pipeline() as pipe:
            conversion_queue(connection).enqueue_call(
                'app.tasks.execute_job',
                args=(task_id,),
                job_id=rq_job_id,
                timeout=conversion_timeout(record['job_type']),
                result_ttl=retention,
                failure_ttl=retention,
                on_failure=Callback(mark_job_failed),
                on_stopped=Callback(mark_job_stopped),
                pipeline=pipe,
            )
            queued = update_job(
                task_id, connection, pipeline=pipe, status='queued', progress=0,
                retry_count=retries + 1, rq_job_id=rq_job_id, error=None,
            )
            if queued is None:
                return False
            pipe.hincrby(metric_key(), 'retried', 1)
            pipe.execute()
    except Exception as error:
        latest = load_job(task_id, connection)
        if latest and latest.get('rq_job_id') == rq_job_id and connection.exists(Job.key_for(rq_job_id)):
            return True  # Redis may have committed EXEC before the reply was lost.
        _fail_conversion_attempt(record, connection, f'任务重试入队失败: {error}')
        return False
    return True


def mark_job_stopped(job, connection):
    task_id = job.args[0] if job.args else job.id.split(':', 1)[0]
    lock = acquire_job_lock(task_id, connection)
    try:
        record = load_job(task_id, connection)
        if not record:
            return
        if record.get('rq_job_id') and record['rq_job_id'] != job.id:
            return  # A late callback belongs to an earlier attempt.
        if record.get('status') in TERMINAL_STATUSES:
            release_user_job(record, connection)
            return
        if record.get('status') == 'finalizing':
            return
        cancelled = update_job(
            task_id,
            connection,
            status='cancelled',
            progress=0,
            finished_at=time.time(),
        )
        persist_terminal_conversion_billing_release(cancelled, connection)
    finally:
        lock.release()
    release_user_job(load_job(task_id, connection), connection)
    record_metric('cancelled', connection=connection)


def execute_pdf_layout_suggestion(job_id, attempt=None):
    """Analyze PDF seams outside the HTTP worker and cache the suggestion on the preview."""
    connection = redis_connection()
    lock = acquire_job_lock(job_id, connection)
    try:
        record = load_job(job_id, connection)
        if not record or record.get('job_type') != 'pdf_preview':
            return None
        result = dict(record.get('result') or {})
        current_attempt = int(result.get('layout_suggestion_attempt', 0))
        expected_attempt = current_attempt if attempt is None else int(attempt)
        if current_attempt != expected_attempt:
            return None
        if result.get('layout_suggestion'):
            return result['layout_suggestion']
        result.update({
            'layout_suggestion_status': 'processing',
            'layout_suggestion_error': None,
            'layout_suggestion_started_at': time.time(),
        })
        update_job(job_id, connection, result=result)
        input_path = Path(record.get('input_path', ''))
    finally:
        lock.release()

    try:
        if not input_path.exists():
            raise ValueError('PDF 预览已过期，请重新选择文件')
        from .services.pdf_preflight import common_frame_margins
        frame = common_frame_margins(result.get('pages', []), result.get('layout_suggestion_page_indexes'))
        with _preserve_pdf_timeout():
            suggestion = optimize_pdf_layout(
                input_path.read_bytes(), metadata_mode=result.get('layout_suggestion_mode'),
                page_indexes=result.get('layout_suggestion_page_indexes'),
                **({'common_frame': frame} if frame else {}),
                **({'simple_mode': True} if result.get('layout_suggestion_simple_mode') else {}),
                **({'shared_layout': True} if result.get('layout_suggestion_shared_layout') else {}),
            )
    except Exception as error:
        _finish_pdf_layout_suggestion(
            job_id,
            connection,
            expected_attempt=expected_attempt,
            status='failed',
            error=str(error) or error.__class__.__name__,
        )
        raise

    _finish_pdf_layout_suggestion(
        job_id,
        connection,
        expected_attempt=expected_attempt,
        status='done',
        suggestion=suggestion,
    )
    return suggestion


def _finish_pdf_layout_suggestion(
    job_id,
    connection,
    status,
    suggestion=None,
    error=None,
    expected_attempt=None,
):
    lock = acquire_job_lock(job_id, connection)
    try:
        record = load_job(job_id, connection)
        if not record:
            return None
        result = dict(record.get('result') or {})
        if expected_attempt is not None and int(
            result.get('layout_suggestion_attempt', 0)
        ) != int(expected_attempt):
            return record
        if result.get('layout_suggestion_status') == 'done' and status != 'done':
            return record
        result.update({
            'layout_suggestion_status': status,
            'layout_suggestion_error': error,
            'layout_suggestion_finished_at': time.time(),
        })
        if suggestion is not None:
            result['layout_suggestion'] = suggestion
        return update_job(job_id, connection, result=result)
    finally:
        lock.release()


def _pdf_layout_job_identity(job):
    job_id = job.args[0] if job.args else job.id.split(':layout-suggestion:', 1)[0]
    if len(job.args) > 1:
        return job_id, int(job.args[1])
    suffix = job.id.rsplit(':layout-suggestion:', 1)
    return job_id, int(suffix[1]) if len(suffix) == 2 else None


def mark_pdf_layout_suggestion_failed(job, connection, type_, value, traceback):
    job_id, attempt = _pdf_layout_job_identity(job)
    _finish_pdf_layout_suggestion(
        job_id,
        connection,
        expected_attempt=attempt,
        status='failed',
        error=f'{type_.__name__}: {value}',
    )


def mark_pdf_layout_suggestion_stopped(job, connection):
    job_id, attempt = _pdf_layout_job_identity(job)
    _finish_pdf_layout_suggestion(
        job_id,
        connection,
        expected_attempt=attempt,
        status='failed',
        error='智能排版分析已停止，请重试',
    )


def _execute(record, connection):
    job_id = record['job_id']
    job_type = record['job_type']
    source = Path(record['input_path']).read_bytes()
    options = record.get('options') or {}
    job_root = Path(record['input_path']).parent
    _update_job_progress(job_id, connection, progress=15)

    if job_type == 'plt_to_pdf':
        document = parse_conversion_plt(
            source, int(options.get('units_per_inch', 1016)),
            include_dimension_bounds=True,
            **({'allow_dash_estimate': True} if options.get('allow_dash_estimate') is True else {}),
        )
        validate_parsed_plt(document)
        _update_job_progress(job_id, connection, progress=45)
        pdf, layout = render_pdf(document, options)
        if document.get('dash_estimated'):
            layout['dash_estimated'] = True
        output_path = job_root / f"{Path(record['filename']).stem}.pdf"
        result_sha1 = hashlib.sha1(pdf, usedforsecurity=False).hexdigest()
        output_path.write_bytes(pdf)
        return {
            'result_path': str(output_path), 'filename': output_path.name,
            'layout': layout, 'mime_type': 'application/pdf', 'result_sha1': result_sha1,
            'result_size_bytes': len(pdf),
        }

    if job_type == 'pdf_to_plt':
        _update_job_progress(job_id, connection, progress=35)
        plt, layout = convert_pdf_to_plt(source, options, merge_over_limit=True, independent_tool=True)
        output_path = job_root / f"{Path(record['filename']).stem}.plt"
        result_sha1 = hashlib.sha1(plt, usedforsecurity=False).hexdigest()
        output_path.write_bytes(plt)
        return {
            'result_path': str(output_path), 'filename': output_path.name,
            'layout': layout, 'mime_type': 'application/octet-stream', 'result_sha1': result_sha1,
            'result_size_bytes': len(plt),
        }

    if job_type == 'pdf_to_pdf':
        _update_job_progress(job_id, connection, progress=25)
        pdf, conversion = convert_pdf_to_pdf(source, options)
        paper_size = str(options.get('paper_size', 'A4')).upper()
        paper_label = '整张' if paper_size == 'SINGLE' else paper_size
        if conversion.get('layout_fallback') == 'pagewise':
            paper_label = '逐页' if paper_size == 'SINGLE' else f'{paper_size}-逐页'
        output_path = job_root / f"{Path(record['filename']).stem}-{paper_label}.pdf"
        result_sha1 = hashlib.sha1(pdf, usedforsecurity=False).hexdigest()
        output_path.write_bytes(pdf)
        return {
            'result_path': str(output_path),
            'filename': output_path.name,
            **conversion,
            'mime_type': 'application/pdf',
            'result_sha1': result_sha1,
            'result_size_bytes': len(pdf),
        }

    if job_type == 'pattern_pdf_to_plt':
        _update_job_progress(job_id, connection, progress=25)
        plt, result = convert_pattern_pdf_to_plt(source, options)
        output_path = job_root / f"{Path(record['filename']).stem}.plt"
        output_path.write_bytes(plt)
        return {
            'result_path': str(output_path),
            'filename': output_path.name,
            'mime_type': 'application/octet-stream',
            **result,
            'result_size_bytes': len(plt),
        }

    if job_type == 'pdf_preview':
        preview_folder = job_root / 'previews'
        preview_folder.mkdir(parents=True, exist_ok=True)
        pages = inspect_pdf(source, preview_folder, job_id, independent_tool=True,
                            **({'shared_layout': True} if options.get('shared_layout') else {}))
        embedded_layout = read_pdf_layout_metadata(source)
        complete_embedded_layout = (
            embedded_layout
            if embedded_layout and embedded_layout.get('complete_layout')
            else None
        )
        if complete_embedded_layout:
            columns = complete_embedded_layout['columns']
            rows = complete_embedded_layout['rows']
        else:
            columns = min(4, max(1, len(pages)))
            rows = max(1, math.ceil(len(pages) / columns))
            if rows > 24:
                columns = min(24, max(columns, math.ceil(len(pages) / 24)))
                rows = max(1, math.ceil(len(pages) / columns))
        result = {
            'pages': pages,
            'page_count': len(pages),
            'rows': rows,
            'columns': columns,
            'requires_metadata_choice': bool(embedded_layout),
        }
        if complete_embedded_layout:
            result['embedded_layout'] = complete_embedded_layout
        return result

    raise ValueError('不支持的任务类型')


def validate_parsed_plt(document):
    """校验解析后的资源限制和原图尺寸。"""
    metrics = document['metrics']
    maximum_points = max(1000, int(os.getenv('PLT_MAX_POINTS', '500000')))
    maximum_paths = max(100, int(os.getenv('PLT_MAX_PATHS', '100000')))
    if metrics['point_count'] > maximum_points:
        raise ValueError(f'PLT 坐标点过多，最多支持 {maximum_points} 个')
    if metrics['path_count'] > maximum_paths:
        raise ValueError(f'PLT 路径过多，最多支持 {maximum_paths} 条')
    maximum_mm = validate_plt_dimensions(metrics)
    # 只消除恰好触到上限时的浮点噪声，使回转尺寸也能通过严格校验。
    for key in ('width_mm', 'height_mm'):
        if 0 < metrics[key] - maximum_mm <= _PLT_DIMENSION_NOISE_MM:
            metrics[key] = maximum_mm


def validate_plt_dimensions(metrics):
    """预检和 Worker 使用未舍入的原图坐标校验单边尺寸。"""
    maximum_mm = max(100, float(os.getenv('PLT_MAX_DIMENSION_MM', '10000')))
    mm_per_unit = 25.4 / float(metrics['units_per_inch'])
    bounds = metrics.get('_dimension_bounds')
    if bounds is None:
        bounds = (metrics['min_x'], metrics['min_y'], metrics['max_x'], metrics['max_y'])
    min_x, min_y, max_x, max_y = bounds
    longest_mm = max(max_x - min_x, max_y - min_y) * mm_per_unit
    if longest_mm - maximum_mm <= _PLT_DIMENSION_NOISE_MM:
        return maximum_mm

    maximum_m = maximum_mm / 1000
    longest_display = f'{longest_mm / 1000:.3f}'.rstrip('0').rstrip('.')
    if float(longest_display) > maximum_m:
        reason = f'图纸最长边约 {longest_display} 米，超过 {maximum_m:g} 米上限。'
    else:
        reason = f'图纸最长边略超过 {maximum_m:g} 米上限。'
    raise ValueError(reason + '请核对图纸尺寸和导出单位，或拆成较小的图纸后重新导出。')


def cleanup_job_files(record):
    input_path = record.get('input_path') if record else None
    if input_path:
        shutil.rmtree(Path(input_path).parent, ignore_errors=True)

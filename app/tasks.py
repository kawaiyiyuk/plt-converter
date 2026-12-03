import os
import shutil
import time
import math
from pathlib import Path
from rq.job import Callback
from rq.timeouts import JobTimeoutException

from .job_queue import (
    LONG_CONVERSION_JOB_TYPES,
    QueueRejected,
    acquire_job_lock,
    conversion_queue,
    load_job,
    record_metric,
    redis_connection,
    release_user_job,
    TERMINAL_STATUSES,
    update_job,
)
from .billing import BillingRejected, commit_conversion, release_conversion
from .services.pdf_renderer import render_pdf
from .services.pdf_layout_optimizer import optimize_pdf_layout
from .services.pdf_to_plt import (
    convert_pdf_to_plt,
    inspect_pdf,
    read_pdf_layout_metadata,
)
from .services.pdf_to_pdf import convert_pdf_to_pdf
from .services.pattern_pdf_to_plt import convert_pattern_pdf_to_plt
from .services.plt_parser import parse_plt


def _requires_conversion_billing(record):
    return bool(record and (
        record.get('job_type') in {'pdf_to_pdf', 'pattern_pdf_to_plt'}
        or record.get('billing_access_method') in {'ad', 'free'}
    ))


def release_failed_conversion_billing(record):
    if not _requires_conversion_billing(record):
        return False
    user_key = str(record.get('user_key') or '')
    request_id = record.get('billing_request_id')
    job_id = record.get('job_id')
    if not user_key.startswith('user:') or not request_id or not job_id:
        return False
    try:
        options = {'rollback_completed': True} if record.get('billing_release_completed') else {}
        return bool(release_conversion(int(user_key.split(':', 1)[1]), request_id, job_id, **options))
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
        released = bool(release_fn(
            user_id, request_id, job_id, **release_options,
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
    commit_conversion(int(user_key.split(':', 1)[1]), request_id, job_id, completed=True)
    return True


def finalize_ready_conversion_job(job_id, connection=None):
    """Retry billing for a saved output before making the result visible."""
    connection = connection or redis_connection()
    lock = acquire_job_lock(job_id, connection)
    try:
        record = load_job(job_id, connection)
        if not record or record.get('status') != 'finalizing':
            return record
        missing_output = not record.get('result_path') or not Path(record['result_path']).is_file()
        try:
            if missing_output:
                raise ValueError('转换结果文件不存在')
            commit_successful_conversion_billing(record)
        except BillingRejected as error:
            if error.status_code >= 500:
                raise
            failure = str(error)
        except ValueError as error:
            failure = str(error)
        else:
            done = update_job(
                job_id, connection, status='done', progress=100,
                finished_at=time.time(),
            )
            release_user_job(done, connection)
            return done

        failed = update_job(
            job_id, connection, status='failed', progress=0,
            error=failure, finished_at=time.time(),
            billing_release_completed=missing_output,
        )
        persist_terminal_conversion_billing_release(failed, connection)
        release_user_job(load_job(job_id, connection), connection)
        return load_job(job_id, connection)
    finally:
        lock.release()


def reconcile_finalizing_jobs(connection=None):
    """Retry saved outputs even when the user is not polling the job."""
    connection = connection or redis_connection()
    jobs_root = Path(os.getenv('PLT_TEMP_FOLDER', '/tmp/plt-converter')) / 'jobs'
    if not jobs_root.exists():
        return 0
    completed = 0
    for job_folder in jobs_root.iterdir():
        if not job_folder.is_dir():
            continue
        record = load_job(job_folder.name, connection)
        if not record or record.get('status') != 'finalizing':
            continue
        try:
            finalized = finalize_ready_conversion_job(record['job_id'], connection)
        except (BillingRejected, QueueRejected):
            continue
        if finalized and finalized.get('status') == 'done':
            completed += 1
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
                    update_job(
                        job_id,
                        connection,
                        status='failed',
                        error='转换计费确认超时',
                        finished_at=time.time(),
                    )
                    release_user_job(load_job(job_id, connection), connection)
                    persist_terminal_conversion_billing_release(latest, connection)
            finally:
                lock.release()
            return None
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
        started = time.time()
        update_job(job_id, connection, status='processing', progress=5, started_at=started)
    finally:
        lock.release()
    try:
        result = _execute(record, connection)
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
            if _requires_conversion_billing(latest or record):
                update_job(
                    job_id, connection, status='finalizing', progress=95,
                    result=result, result_path=result.get('result_path'),
                    duration_ms=round((finished - started) * 1000),
                )
            else:
                update_job(
                    job_id, connection, status='done', progress=100,
                    result=result, result_path=result.get('result_path'),
                    finished_at=finished,
                    duration_ms=round((finished - started) * 1000),
                )
        finally:
            lock.release()
        if _requires_conversion_billing(latest or record):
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
            if retries < 1:
                enqueue_retry(job_id, connection, retries)
                return None
            finished = time.time()
            update_job(
                job_id,
                connection,
                status='failed',
                progress=0,
                error=str(error) or error.__class__.__name__,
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


def mark_job_failed(job, connection, type_, value, traceback):
    task_id = job.args[0] if job.args else job.id.split(':', 1)[0]
    lock = acquire_job_lock(task_id, connection)
    try:
        record = load_job(task_id, connection)
        if not record:
            return
        if record.get('status') in {'done', 'failed', 'cancelled'}:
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
        transient = isinstance(type_, type) and issubclass(type_, (OSError, TimeoutError, JobTimeoutException))
        retries = int(record.get('retry_count', 0))
        if transient and retries < 1:
            enqueue_retry(task_id, connection, retries)
            return
        update_job(
            task_id,
            connection,
            status='failed',
            progress=0,
            error=f'{type_.__name__}: {value}',
            finished_at=time.time(),
        )
        release_user_job(load_job(task_id, connection), connection)
        record_metric('failed', connection=connection)
        persist_terminal_conversion_billing_release(record, connection)
    finally:
        lock.release()


def enqueue_retry(task_id, connection, retries):
    rq_job_id = f'{task_id}:{retries + 1}'
    update_job(
        task_id,
        connection,
        status='queued',
        progress=0,
        retry_count=retries + 1,
        rq_job_id=rq_job_id,
        error=None,
    )
    record = load_job(task_id, connection)
    timeout_environment = (
        'PDF_TO_PDF_JOB_TIMEOUT_SECONDS'
        if record and record.get('job_type') in LONG_CONVERSION_JOB_TYPES
        else 'PLT_JOB_TIMEOUT_SECONDS'
    )
    default_timeout = '210' if timeout_environment == 'PDF_TO_PDF_JOB_TIMEOUT_SECONDS' else '90'
    try:
        conversion_queue(connection).enqueue_call(
            'app.tasks.execute_job',
            args=(task_id,),
            job_id=rq_job_id,
            timeout=max(10, int(os.getenv(timeout_environment, default_timeout))),
            result_ttl=max(60, int(os.getenv('PLT_JOB_RETENTION_SECONDS', '1800'))),
            failure_ttl=max(60, int(os.getenv('PLT_JOB_RETENTION_SECONDS', '1800'))),
            on_failure=Callback(mark_job_failed),
            on_stopped=Callback(mark_job_stopped),
        )
    except Exception as error:
        update_job(
            task_id,
            connection,
            status='failed',
            progress=0,
            error=f'任务重试入队失败: {error}',
            finished_at=time.time(),
        )
        persist_terminal_conversion_billing_release(record, connection)
        release_user_job(load_job(task_id, connection), connection)
        record_metric('failed', connection=connection)
        return False
    record_metric('retried', connection=connection)
    return True


def mark_job_stopped(job, connection):
    task_id = job.args[0] if job.args else job.id.split(':', 1)[0]
    lock = acquire_job_lock(task_id, connection)
    try:
        record = load_job(task_id, connection)
        if not record:
            return
        if record.get('status') in {'done', 'failed', 'cancelled'}:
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
        suggestion = optimize_pdf_layout(
            input_path.read_bytes(), metadata_mode=result.get('layout_suggestion_mode'),
            page_indexes=result.get('layout_suggestion_page_indexes'),
            **({'common_frame': frame} if frame else {}),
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
        document = parse_plt(source, int(options.get('units_per_inch', 1016)))
        validate_parsed_plt(document)
        _update_job_progress(job_id, connection, progress=45)
        pdf, layout = render_pdf(document, options)
        output_path = job_root / f"{Path(record['filename']).stem}.pdf"
        output_path.write_bytes(pdf)
        return {'result_path': str(output_path), 'filename': output_path.name, 'layout': layout, 'mime_type': 'application/pdf'}

    if job_type == 'pdf_to_plt':
        _update_job_progress(job_id, connection, progress=35)
        plt, layout = convert_pdf_to_plt(source, options, merge_over_limit=True)
        output_path = job_root / f"{Path(record['filename']).stem}.plt"
        output_path.write_bytes(plt)
        return {'result_path': str(output_path), 'filename': output_path.name, 'layout': layout, 'mime_type': 'application/octet-stream'}

    if job_type == 'pdf_to_pdf':
        _update_job_progress(job_id, connection, progress=25)
        pdf, conversion = convert_pdf_to_pdf(source, options)
        paper_size = str(options.get('paper_size', 'A4')).upper()
        paper_label = '整张' if paper_size == 'SINGLE' else paper_size
        output_path = job_root / f"{Path(record['filename']).stem}-{paper_label}.pdf"
        output_path.write_bytes(pdf)
        return {
            'result_path': str(output_path),
            'filename': output_path.name,
            **conversion,
            'mime_type': 'application/pdf',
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
        }

    if job_type == 'pdf_preview':
        preview_folder = job_root / 'previews'
        preview_folder.mkdir(parents=True, exist_ok=True)
        pages = inspect_pdf(source, preview_folder, job_id)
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
    metrics = document['metrics']
    maximum_points = max(1000, int(os.getenv('PLT_MAX_POINTS', '500000')))
    maximum_paths = max(100, int(os.getenv('PLT_MAX_PATHS', '100000')))
    maximum_dimension = max(100, float(os.getenv('PLT_MAX_DIMENSION_MM', '10000')))
    if metrics['point_count'] > maximum_points:
        raise ValueError(f'PLT 坐标点过多，最多支持 {maximum_points} 个')
    if metrics['path_count'] > maximum_paths:
        raise ValueError(f'PLT 路径过多，最多支持 {maximum_paths} 条')
    if metrics['width_mm'] > maximum_dimension or metrics['height_mm'] > maximum_dimension:
        raise ValueError(f'PLT 尺寸过大，单边最多支持 {maximum_dimension:g}mm')


def cleanup_job_files(record):
    input_path = record.get('input_path') if record else None
    if input_path:
        shutil.rmtree(Path(input_path).parent, ignore_errors=True)

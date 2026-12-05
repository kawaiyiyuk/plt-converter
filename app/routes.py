import json
from io import BytesIO
import math
import os
import re
import unicodedata
from pathlib import Path

from flask import Blueprint, current_app, jsonify, request, send_file, url_for

from .billing import (
    BillingRejected,
    authorize_conversion,
    authorize_pattern_pdf,
    commit_conversion,
    identify_layout_user,
    identify_user,
    release_conversion,
)
from .tasks import finalize_ready_conversion_job, settle_release_with_conflict_guard
from .services.plt_metadata import inspect_plt
from .services.plt_parser import parse_plt
from .services.pdf_renderer import measure_display_bounds
from .services.pdf_to_pdf import SINGLE_PAGE_PAPER_SIZE, SUPPORTED_PAPER_SIZES, pdf_page_count
from .services.pdf_to_plt import (
    DEFAULT_PDF_TO_PLT_LINE_WIDTH_MM, parse_pdf_boolean, parse_preserve_outer_edges,
    read_pdf_layout_metadata, validate_metadata_mode, load_fitz, transparent_preview,
)
from .job_queue import (
    JOB_OUTPUT_VERSIONS,
    QueueRejected,
    SubmissionConflict,
    cancel_job,
    confirm_job_billing,
    enforce_rate_limit,
    enqueue_pdf_layout_suggestion,
    load_job,
    queue_position,
    read_source_upload,
    redis_connection,
    store_source_upload,
    submit_job,
    update_job,
)
from redis.exceptions import RedisError


plt_bp = Blueprint('plt', __name__, url_prefix='/api/v1/plt')
pdf_bp = Blueprint('pdf', __name__, url_prefix='/api/v1/pdf')
ALLOWED_EXTENSIONS = {'plt', 'hpgl', 'txt'}
PDF_ALLOWED_EXTENSIONS = {'pdf'}


def conversion_request_id():
    return (request.headers.get('X-Conversion-Request-ID') or '').strip()


def conversion_allow_charge():
    return (request.headers.get('X-Conversion-Allow-Charge') or '').lower() == 'true'


def billing_error(error, extra=None):
    payload = {'error': str(error), 'status': 'billing_rejected'}
    if error.data:
        payload.update(error.data)
    if extra:
        payload.update(extra)
    return jsonify(payload), error.status_code


def authorize_job(conversion_type):
    return authorize_conversion(
        request.headers.get('Authorization'),
        conversion_request_id(),
        conversion_type,
        conversion_allow_charge(),
    )


def rollback_conversion_submission(billing, record, billing_confirmed=False):
    if billing_confirmed or not billing:
        return
    job_id = record.get('job_id') if record else None
    if job_id:
        try:
            cancelled = cancel_job(job_id, f"user:{billing['user_id']}")
            if cancelled and cancelled.get('status') in {'finalizing', 'done'}:
                return
        except (RedisError, QueueRejected, PermissionError):
            pass
    try:
        release_conversion(billing['user_id'], billing['request_id'], job_id)
    except BillingRejected:
        # A release conflict must not mask the original submission failure.
        pass


def confirm_submitted_job(record, user_key):
    """Confirm a submitted job without dropping its replay marker."""
    deduplicated = record.get('deduplicated', False)
    confirmed = confirm_job_billing(record['job_id'], user_key)
    if deduplicated and confirmed:
        # Confirmation reloads the record, so restore response-only replay state.
        confirmed['deduplicated'] = True
    return confirmed


def settle_terminal_conversion_billing(record):
    """Recover ready outputs and keep failed releases retryable."""
    if record and record.get('status') == 'finalizing':
        try:
            record = finalize_ready_conversion_job(record['job_id'])
        except (RedisError, QueueRejected) as error:
            raise BillingRejected('转换结果确认暂时不可用，请稍后重试', 503) from error
    if not record or record.get('status') not in {'failed', 'cancelled'}:
        return record
    if record.get('billing_released') is True or record.get('billing_release_conflict') is True:
        return record
    if not record.get('billing_request_id') or not (
        record.get('job_type') in {'pdf_to_pdf', 'pattern_pdf_to_plt'}
        or record.get('billing_access_method') in {'ad', 'free'}
    ):
        return record
    user_key = str(record.get('user_key') or '')
    if not user_key.startswith('user:'):
        raise BillingRejected('转换任务缺少额度信息', 503)
    status_label = '取消' if record.get('status') == 'cancelled' else '失败'
    try:
        record, released = settle_release_with_conflict_guard(
            record, None, release_conversion,
        )
    except BillingRejected as error:
        raise BillingRejected(
            f'任务已{status_label}，额度释放暂未完成，请稍后重试', 503,
        ) from error
    if record.get('billing_release_conflict'):
        # The conflict is now part of the terminal job; stop polling retries.
        return record
    if not released:
        raise BillingRejected(f'任务已{status_label}，额度释放暂未完成，请稍后重试', 503)
    return record


def authenticated_user_key():
    return identify_user(request.headers.get('Authorization'))


def attachment_user_key():
    authorization = request.headers.get('Authorization')
    if authorization:
        return identify_user(authorization)
    layout_token = request.headers.get('X-Layout-Token')
    if layout_token:
        return identify_layout_user(layout_token)
    raise BillingRejected('请先登录后再使用转换功能', 401)


def owned_job(job_id, expected_type=None, user_key=None):
    user_key = user_key or authenticated_user_key()
    record = load_job(job_id)
    if not record or record.get('user_key') != user_key:
        return None
    if expected_type and record.get('job_type') != expected_type:
        return None
    return record


def request_user_key():
    return (
        request.headers.get('X-Client-Key')
        or request.headers.get('X-WX-OpenID')
        or request.remote_addr
        or 'anonymous'
    )[:160]


def enforce_upload_limits():
    connection = redis_connection()
    enforce_rate_limit(
        request_user_key(),
        connection,
        scope='upload-client',
        limit_env='PLT_UPLOAD_RATE_LIMIT_PER_MINUTE',
    )
    remote_address = (request.remote_addr or 'unknown')[:80]
    enforce_rate_limit(
        f'ip:{remote_address}',
        connection,
        scope='upload-ip',
        limit_env='PLT_UPLOAD_IP_RATE_LIMIT_PER_MINUTE',
    )


def queue_error(error):
    response = jsonify({
        'error': str(error),
        'status': 'rejected',
        'retry_after': error.retry_after,
    })
    response.status_code = 429
    response.headers['Retry-After'] = str(error.retry_after)
    return response


def redis_unavailable(_error):
    return jsonify({'error': '任务服务暂时不可用，请稍后重试', 'status': 'unavailable'}), 503


def enforce_upload_entry_limits():
    if request.method != 'POST':
        return None
    try:
        enforce_upload_limits()
    except RedisError as error:
        return redis_unavailable(error)
    except QueueRejected as error:
        return queue_error(error)
    return None


plt_bp.before_request(enforce_upload_entry_limits)
pdf_bp.before_request(enforce_upload_entry_limits)


def job_response(record):
    response = {
        'job_id': record['job_id'],
        'job_type': record.get('job_type'),
        'status': 'processing' if record.get('status') == 'finalizing' else record.get('status'),
        'progress': record.get('progress', 0),
        'created_at': record.get('created_at'),
        'started_at': record.get('started_at'),
        'finished_at': record.get('finished_at'),
        'error': record.get('error'),
        'deduplicated': record.get('deduplicated', False),
    }
    if record.get('status') == 'queued':
        response['queue_position'] = queue_position(record['job_id'])
    result = record.get('result') or {}
    if record.get('job_type') in {'pdf_to_plt', 'pdf_to_pdf'}:
        response['metadata_mode'] = (record.get('options') or {}).get('metadata_mode')
    if record.get('job_type') == 'pdf_to_pdf':
        source_page_count = (record.get('options') or {}).get('source_page_count')
        if source_page_count:
            response['source_page_count'] = int(source_page_count)
    if record.get('job_type') in {'pdf_to_pdf', 'pattern_pdf_to_plt'}:
        if 'billing_released' in record:
            response['billing_released'] = bool(record.get('billing_released'))
    if record.get('billing_release_conflict'):
        response['billing_release_conflict'] = True
        response['billing_released'] = False
    if record.get('status') == 'done':
        response.update({key: value for key, value in result.items() if key not in {'result_path', 'mime_type'}})
        if record.get('job_type') == 'plt_to_pdf':
            response['pdf_path'] = url_for('plt.download_pdf', job_id=record['job_id'])
        elif record.get('job_type') == 'pdf_to_pdf':
            response['pdf_path'] = url_for('pdf.download_repaged_pdf', job_id=record['job_id'])
        elif record.get('job_type') == 'pdf_to_plt':
            response['plt_path'] = url_for('pdf.download_plt', job_id=record['job_id'])
        elif record.get('job_type') == 'pattern_pdf_to_plt':
            response['plt_path'] = url_for(
                'pdf.download_attachment_plt', job_id=record['job_id']
            )
        elif record.get('job_type') == 'pdf_preview':
            preview_id = record['job_id']
            response['status'] = 'preview_ready'
            response['supports_simple_mode'] = True
            response['preview_id'] = preview_id
            response['pages'] = [
                {
                    **page,
                    'preview_path': url_for(
                        'pdf.preview_image',
                        preview_id=preview_id,
                        page_index=page['index'],
                        v=JOB_OUTPUT_VERSIONS['pdf_preview'],
                    ),
                    **({
                        'editor_preview_path': url_for(
                            'pdf.editor_preview_image',
                            preview_id=preview_id,
                            page_index=page['index'],
                        ),
                    } if page.get('editor_preview_name') else {}),
                }
                for page in result.get('pages', [])
            ]
    return response


@plt_bp.post('/preview')
def preview_plt():
    uploaded = request.files.get('file')
    validation_error = validate_upload(uploaded)
    if validation_error:
        return validation_error
    filename = safe_uploaded_filename(uploaded.filename)

    try:
        enforce_rate_limit(request_user_key(), scope='preview', limit_env='PLT_PREVIEW_RATE_LIMIT_PER_MINUTE')
    except RedisError as error:
        return redis_unavailable(error)
    except QueueRejected as error:
        return queue_error(error)
    source = uploaded.read()
    try:
        metadata = inspect_plt(
            source,
            units_per_inch=int(request.form.get('units_per_inch', 1016)),
        )
        document = parse_plt(source, units_per_inch=metadata['units_per_inch'])
        display_bounds = measure_display_bounds(document)
        labels = [
            {'text': shape['text'], 'point': shape['point'], 'bounds_pt': bounds}
            for shape, bounds in zip(
                (shape for shape in document['shapes'] if shape['type'] == 'text' and shape.get('text')),
                display_bounds['text_bounds_pt'],
            )
        ]
    except ValueError as error:
        return jsonify({'error': str(error)}), 422

    return jsonify({
        'status': 'preview_ready',
        'filename': filename,
        'metadata': metadata,
        'display_bounds_pt': display_bounds,
        'labels': labels,
        'temporary': True,
    })


@plt_bp.post('/jobs')
def create_conversion_job():
    uploaded = request.files.get('file')
    validation_error = validate_upload(uploaded)
    if validation_error:
        return validation_error

    billing = None
    record = None
    billing_confirmed = False
    try:
        billing = authorize_job('plt_to_pdf')
        source = uploaded.read()
        record = submit_job(
            'plt_to_pdf',
            source,
            safe_uploaded_filename(request.form.get('original_filename') or uploaded.filename),
            parse_render_options(request.form) | {
                'units_per_inch': parse_units_per_inch(request.form),
            },
            f"user:{billing['user_id']}",
            billing_request_id=billing['request_id'],
            billing_access_method=billing.get('access_method'),
            billing_status=billing.get('status'),
            billing_job_id=billing.get('job_id'),
        )
        commit_conversion(billing['user_id'], billing['request_id'], record['job_id'])
        billing_confirmed = True
        record = confirm_submitted_job(record, f"user:{billing['user_id']}")
    except SubmissionConflict as error:
        return jsonify({'error': str(error), 'status': 'conflict'}), 409
    except BillingRejected as error:
        rollback_conversion_submission(billing, record, billing_confirmed)
        return billing_error(error)
    except RedisError as error:
        rollback_conversion_submission(billing, record, billing_confirmed)
        return redis_unavailable(error)
    except QueueRejected as error:
        rollback_conversion_submission(billing, record, billing_confirmed)
        return queue_error(error)
    except ValueError as error:
        rollback_conversion_submission(billing, record, billing_confirmed)
        return jsonify({'error': str(error)}), 422
    except Exception:
        rollback_conversion_submission(billing, record, billing_confirmed)
        raise
    return jsonify(job_response(record)), 200


@plt_bp.get('/jobs/<job_id>')
def get_conversion_job(job_id):
    try:
        record = owned_job(job_id, 'plt_to_pdf')
        record = settle_terminal_conversion_billing(record)
    except BillingRejected as error:
        return billing_error(error)
    if record:
        return jsonify(job_response(record))
    return jsonify({'error': '任务不存在或已过期'}), 404


@plt_bp.delete('/jobs/<job_id>')
def cancel_conversion_job(job_id):
    try:
        user_key = authenticated_user_key()
        record = cancel_job(job_id, user_key, expected_type='plt_to_pdf')
        record = settle_terminal_conversion_billing(record)
    except BillingRejected as error:
        return billing_error(error)
    except PermissionError as error:
        return jsonify({'error': str(error)}), 403
    except QueueRejected as error:
        return queue_error(error)
    except RedisError as error:
        return redis_unavailable(error)
    if not record:
        return jsonify({'error': '任务不存在或已过期'}), 404
    return jsonify(job_response(record))


@plt_bp.get('/files/<job_id>.pdf')
def download_pdf(job_id):
    try:
        record = owned_job(job_id, 'plt_to_pdf')
    except BillingRejected as error:
        return billing_error(error)
    if not record or record.get('status') != 'done':
        return jsonify({'error': '文件不存在或已过期'}), 404
    output_path = Path(record.get('result_path')) if record and record.get('result_path') else None
    if output_path is None or not output_path.exists():
        return jsonify({'error': '文件不存在或已过期'}), 404
    filename = (record.get('result') or {}).get('filename', f'{job_id}.pdf') if record else f'{job_id}.pdf'
    return send_file(output_path, mimetype='application/pdf', as_attachment=True, download_name=filename, max_age=0)


@pdf_bp.get('/preview/limits')
def pdf_preview_limits():
    response = jsonify({'max_upload_bytes': int(current_app.config['PLT_MAX_UPLOAD_BYTES'])})
    response.cache_control.no_store = True
    return response


@pdf_bp.post('/preview')
def preview_pdf():
    uploaded = request.files.get('file')
    validation_error = validate_pdf_upload(uploaded)
    if validation_error:
        return validation_error
    try:
        record = submit_job(
            'pdf_preview',
            uploaded.read(),
            safe_uploaded_filename(uploaded.filename),
            {},
            request_user_key(),
        )
    except RedisError as error:
        return redis_unavailable(error)
    except QueueRejected as error:
        return queue_error(error)
    return jsonify(job_response(record)), 200


@pdf_bp.get('/previews/<preview_id>/<int:page_index>.png')
def preview_image(preview_id, page_index):
    record = load_job(preview_id)
    if not record or record.get('job_type') != 'pdf_preview':
        return jsonify({'error': '预览已过期'}), 404
    if record.get('user_key') != request_user_key():
        return jsonify({'error': '无权访问该预览'}), 403
    pages = (record.get('result') or {}).get('pages') or []
    if page_index < 0 or page_index >= len(pages):
        return jsonify({'error': '预览页不存在'}), 404
    image_path = Path(record.get('input_path', '')).parent / 'previews' / f'{preview_id}-{page_index}.png'
    if not image_path.exists():
        return jsonify({'error': '预览图不存在'}), 404
    if record.get('output_version') not in {JOB_OUTPUT_VERSIONS['pdf_preview'], '5-cover-suggestion'}:
        # Open clients can still poll jobs generated before transparent thumbnails.
        # Convert only this cached thumbnail, without rewriting files or rendering
        # the PDF again. The response URL version also bypasses opaque HTTP caches.
        fitz = load_fitz()
        pixmap = fitz.Pixmap(str(image_path))
        if not pixmap.alpha:
            image = transparent_preview(pixmap, fitz).tobytes('png')
            return send_file(BytesIO(image), mimetype='image/png', max_age=300)
    return send_file(image_path, mimetype='image/png', max_age=300)


@pdf_bp.get('/previews/<preview_id>/<int:page_index>-editor.png')
def editor_preview_image(preview_id, page_index):
    record = load_job(preview_id)
    if not record or record.get('job_type') != 'pdf_preview':
        return jsonify({'error': '预览已过期'}), 404
    if record.get('user_key') != request_user_key():
        return jsonify({'error': '无权访问该预览'}), 403
    pages = (record.get('result') or {}).get('pages') or []
    page = next((item for item in pages if item.get('index') == page_index), None)
    if not page or not page.get('editor_preview_name'):
        return jsonify({'error': '高清预览不存在'}), 404
    image_path = Path(record.get('input_path', '')).parent / 'previews' / page['editor_preview_name']
    if not image_path.exists():
        return jsonify({'error': '高清预览不存在'}), 404
    return send_file(image_path, mimetype='image/png', max_age=300)


@pdf_bp.post('/jobs')
def create_pdf_to_plt_job():
    uploaded = request.files.get('file')
    validation_error = validate_pdf_upload(uploaded)
    if validation_error:
        return validation_error
    try:
        source = uploaded.read()
        options = parse_pdf_render_options(request.form)
        options['metadata_mode'] = validate_metadata_mode(
            request.form.get('metadata_mode'), read_pdf_layout_metadata(source)
        )
    except ValueError as error:
        return jsonify({'error': str(error)}), 422
    billing = None
    record = None
    billing_confirmed = False
    try:
        billing = authorize_job('pdf_to_plt')
        record = submit_job(
            'pdf_to_plt',
            source,
            safe_uploaded_filename(request.form.get('original_filename') or uploaded.filename),
            options,
            f"user:{billing['user_id']}",
            billing_request_id=billing['request_id'],
            billing_access_method=billing.get('access_method'),
            billing_status=billing.get('status'),
            billing_job_id=billing.get('job_id'),
        )
        commit_conversion(billing['user_id'], billing['request_id'], record['job_id'])
        billing_confirmed = True
        record = confirm_submitted_job(record, f"user:{billing['user_id']}")
    except SubmissionConflict as error:
        return jsonify({'error': str(error), 'status': 'conflict'}), 409
    except BillingRejected as error:
        rollback_conversion_submission(billing, record, billing_confirmed)
        return billing_error(error)
    except RedisError as error:
        rollback_conversion_submission(billing, record, billing_confirmed)
        return redis_unavailable(error)
    except QueueRejected as error:
        rollback_conversion_submission(billing, record, billing_confirmed)
        return queue_error(error)
    except ValueError as error:
        rollback_conversion_submission(billing, record, billing_confirmed)
        return jsonify({'error': str(error)}), 422
    except Exception:
        rollback_conversion_submission(billing, record, billing_confirmed)
        raise
    return jsonify(job_response(record)), 200


@pdf_bp.get('/jobs/<job_id>')
def get_pdf_to_plt_job(job_id):
    try:
        record = owned_job(job_id, 'pdf_to_plt')
        record = settle_terminal_conversion_billing(record)
    except BillingRejected as error:
        return billing_error(error)
    if record:
        return jsonify(job_response(record))
    return jsonify({'error': '任务不存在或已过期'}), 404


@pdf_bp.post('/repage/jobs')
def create_pdf_to_pdf_job():
    source_id = str(request.form.get('source_id') or '').strip()
    uploaded = request.files.get('file')
    if source_id:
        try:
            stored_source = read_source_upload(
                source_id,
                'pdf_to_pdf_source',
                request_user_key(),
            )
        except RedisError as error:
            return redis_unavailable(error)
        except PermissionError as error:
            return jsonify({'error': str(error)}), 403
        if not stored_source:
            return jsonify({'error': '页数识别结果已过期，请重新选择 PDF'}), 404
        source_record, source = stored_source
    else:
        validation_error = validate_pdf_upload(uploaded)
        if validation_error:
            return validation_error
    billing = None
    record = None
    billing_confirmed = False
    source_page_count = None
    try:
        options = parse_pdf_to_pdf_options(request.form)
        if source_id:
            source_page_count = int(
                (source_record.get('options') or {}).get('source_page_count')
                or pdf_page_count(source)
            )
            source_filename = source_record.get('filename') or 'upload.pdf'
        else:
            source = uploaded.read()
            source_page_count = pdf_page_count(source)
            source_filename = uploaded.filename
        options['source_page_count'] = source_page_count
        options['metadata_mode'] = validate_metadata_mode(
            request.form.get('metadata_mode'), read_pdf_layout_metadata(source)
        )
        billing = authorize_job('pdf_to_pdf')
        record = submit_job(
            'pdf_to_pdf',
            source,
            safe_uploaded_filename(request.form.get('original_filename') or source_filename),
            options,
            f"user:{billing['user_id']}",
            billing_request_id=billing['request_id'],
            billing_access_method=billing.get('access_method'),
            billing_status=billing.get('status'),
            billing_job_id=billing.get('job_id'),
        )
        if billing.get('access_method') == 'ad':
            commit_conversion(billing['user_id'], billing['request_id'], record['job_id'])
        record = confirm_submitted_job(record, f"user:{billing['user_id']}")
        billing_confirmed = True
    except SubmissionConflict as error:
        return jsonify({'error': str(error), 'status': 'conflict'}), 409
    except BillingRejected as error:
        rollback_conversion_submission(billing, record, billing_confirmed)
        return billing_error(error, {'source_page_count': source_page_count})
    except RedisError as error:
        rollback_conversion_submission(billing, record, billing_confirmed)
        return redis_unavailable(error)
    except QueueRejected as error:
        rollback_conversion_submission(billing, record, billing_confirmed)
        return queue_error(error)
    except ValueError as error:
        rollback_conversion_submission(billing, record, billing_confirmed)
        return jsonify({'error': str(error)}), 422
    except Exception:
        rollback_conversion_submission(billing, record, billing_confirmed)
        raise
    return jsonify(job_response(record)), 200


@pdf_bp.post('/repage/inspect')
def inspect_pdf_to_pdf_source():
    uploaded = request.files.get('file')
    validation_error = validate_pdf_upload(uploaded)
    if validation_error:
        return validation_error
    try:
        source = uploaded.read()
        source_page_count = pdf_page_count(source)
        has_embedded_layout = bool(read_pdf_layout_metadata(source))
        record = store_source_upload(
            'pdf_to_pdf_source',
            source,
            safe_uploaded_filename(uploaded.filename),
            {'source_page_count': source_page_count, 'has_embedded_layout': has_embedded_layout},
            request_user_key(),
        )
    except RedisError as error:
        return redis_unavailable(error)
    except QueueRejected as error:
        return queue_error(error)
    except ValueError as error:
        return jsonify({'error': str(error)}), 422
    return jsonify({
        'source_id': record['job_id'],
        'source_page_count': source_page_count,
        'requires_metadata_choice': has_embedded_layout,
    }), 200


@pdf_bp.get('/repage/jobs/<job_id>')
def get_pdf_to_pdf_job(job_id):
    try:
        record = owned_job(job_id, 'pdf_to_pdf')
        record = settle_terminal_conversion_billing(record)
    except BillingRejected as error:
        return billing_error(error)
    if record:
        return jsonify(job_response(record))
    return jsonify({'error': '任务不存在或已过期'}), 404


@pdf_bp.delete('/repage/jobs/<job_id>')
def cancel_pdf_to_pdf_job(job_id):
    try:
        user_key = authenticated_user_key()
        owned = owned_job(job_id, 'pdf_to_pdf')
        if not owned:
            return jsonify({'error': '任务不存在或已过期'}), 404
        record = cancel_job(job_id, user_key, expected_type='pdf_to_pdf')
        record = settle_terminal_conversion_billing(record)
    except BillingRejected as error:
        return billing_error(error)
    except PermissionError as error:
        return jsonify({'error': str(error)}), 403
    except QueueRejected as error:
        return queue_error(error)
    except RedisError as error:
        return redis_unavailable(error)
    if not record:
        return jsonify({'error': '任务不存在或已过期'}), 404
    return jsonify(job_response(record))


@pdf_bp.get('/repage/files/<job_id>.pdf')
def download_repaged_pdf(job_id):
    try:
        record = owned_job(job_id, 'pdf_to_pdf')
    except BillingRejected as error:
        return billing_error(error)
    if not record or record.get('status') != 'done':
        return jsonify({'error': 'PDF 文件不存在或已过期'}), 404
    output_path = Path(record.get('result_path')) if record.get('result_path') else None
    if output_path is None or not output_path.exists():
        return jsonify({'error': 'PDF 文件不存在或已过期'}), 404
    filename = (record.get('result') or {}).get('filename', f'{job_id}.pdf')
    return send_file(
        output_path,
        mimetype='application/pdf',
        as_attachment=True,
        download_name=filename,
        max_age=0,
    )


@pdf_bp.get('/preview/jobs/<job_id>')
def get_pdf_preview_job(job_id):
    """Return the status and preview pages for a PDF preview task."""
    record = load_job(job_id)
    if record and (
        record.get('job_type') != 'pdf_preview'
        or record.get('user_key') != request_user_key()
    ):
        record = None
    if record:
        result = record.get('result') or {}
        if record.get('status') == 'done' and 'requires_metadata_choice' not in result:
            # A preview completed before metadata choice support may still be
            # polled by an open client without another POST.
            try:
                source = Path(record['input_path']).read_bytes()
            except (KeyError, TypeError, OSError):
                return jsonify({'error': '预览源文件已过期，请重新选择 PDF'}), 404
            try:
                embedded_layout = read_pdf_layout_metadata(source)
            except ValueError as error:
                return jsonify({'error': str(error)}), 422
            result = {**result, 'requires_metadata_choice': bool(embedded_layout)}
            if embedded_layout and embedded_layout.get('complete_layout'):
                result['embedded_layout'] = embedded_layout
            record = {**record, 'result': result}
        return jsonify(job_response(record))
    return jsonify({'error': '任务不存在或已过期'}), 404


@pdf_bp.get('/preview/jobs/<job_id>/layout-suggestion')
def get_pdf_layout_suggestion(job_id):
    """Analyze the already uploaded preview PDF without billing or converting it."""
    record = load_job(job_id)
    if not record or (
        record.get('job_type') != 'pdf_preview'
        or record.get('user_key') != request_user_key()
    ):
        return jsonify({'error': '任务不存在或已过期'}), 404
    if record.get('status') != 'done':
        return jsonify({'error': 'PDF 预览尚未完成，请稍后再试'}), 409
    input_path = Path(record.get('input_path', ''))
    if not input_path.exists():
        return jsonify({'error': 'PDF 预览已过期，请重新选择文件'}), 404
    result = dict(record.get('result') or {})
    try:
        metadata_mode = validate_metadata_mode(
            request.args.get('metadata_mode'), result.get('requires_metadata_choice')
        )
    except ValueError as error:
        return jsonify({'error': str(error)}), 422
    try:
        page_indexes = None
        if 'page_indexes' in request.args:
            try:
                page_indexes = json.loads(request.args['page_indexes'])
            except (TypeError, ValueError):
                raise ValueError('page_indexes 必须是非空页码索引数组') from None
            if not isinstance(page_indexes, list):
                raise ValueError('page_indexes 必须是非空页码索引数组')
        record = enqueue_pdf_layout_suggestion(
            job_id,
            request_user_key(),
            retry_failed=request.args.get('retry') == '1',
            metadata_mode=metadata_mode,
            page_indexes=page_indexes,
        )
        result = dict(record.get('result') or {})
        cached_suggestion = result.get('layout_suggestion')
    except RedisError as error:
        return redis_unavailable(error)
    except QueueRejected as error:
        return queue_error(error)
    except PermissionError as error:
        return jsonify({'error': str(error)}), 403
    except ValueError as error:
        return jsonify({'error': str(error)}), 422
    if not cached_suggestion:
        if result.get('layout_suggestion_status') == 'failed':
            return jsonify({
                'status': 'analysis_failed',
                'page_indexes': result.get('layout_suggestion_page_indexes'),
                'error': result.get('layout_suggestion_error') or '智能排版分析失败，请重试',
            }), 422
        return jsonify({
            'status': 'analyzing',
            'page_indexes': result.get('layout_suggestion_page_indexes'),
        }), 202
    suggestion = cached_suggestion
    if suggestion.get('confidence') == 'low':
        return jsonify({
            'status': 'insufficient_evidence',
            'page_indexes': result.get('layout_suggestion_page_indexes'),
            'reason': suggestion.get('reason') or '没有找到足够可靠的跨页接缝',
            'analysis': {
                key: suggestion.get(key)
                for key in (
                    'confidence',
                    'confidence_score',
                    'seam_evidence',
                    'matched_seams',
                    'perfect_seams',
                    'zero_seams',
                    'layout_ambiguous',
                )
            },
        })
    return jsonify({
        'status': 'suggestion_ready', 'suggestion': suggestion,
        'page_indexes': result.get('layout_suggestion_page_indexes'),
    })


@pdf_bp.delete('/preview/jobs/<job_id>')
def cancel_pdf_preview_job(job_id):
    """只允许提交预览的客户端取消对应 PDF 预览任务。"""
    record = load_job(job_id)
    if not record or record.get('job_type') != 'pdf_preview':
        return jsonify({'error': '任务不存在或已过期'}), 404
    user_key = request_user_key()
    if record.get('user_key') != user_key:
        return jsonify({'error': '无权取消该任务'}), 403
    try:
        record = cancel_job(job_id, user_key)
    except PermissionError as error:
        return jsonify({'error': str(error)}), 403
    except QueueRejected as error:
        return queue_error(error)
    except RedisError as error:
        return redis_unavailable(error)
    if not record:
        return jsonify({'error': '任务不存在或已过期'}), 404
    return jsonify(job_response(record))


@pdf_bp.delete('/jobs/<job_id>')
def cancel_pdf_to_plt_job(job_id):
    try:
        user_key = authenticated_user_key()
        record = cancel_job(job_id, user_key, expected_type='pdf_to_plt')
        record = settle_terminal_conversion_billing(record)
    except BillingRejected as error:
        return billing_error(error)
    except PermissionError as error:
        return jsonify({'error': str(error)}), 403
    except QueueRejected as error:
        return queue_error(error)
    except RedisError as error:
        return redis_unavailable(error)
    if not record:
        return jsonify({'error': '任务不存在或已过期'}), 404
    return jsonify(job_response(record))


@pdf_bp.get('/files/<job_id>.plt')
def download_plt(job_id):
    try:
        record = owned_job(job_id, 'pdf_to_plt')
    except BillingRejected as error:
        return billing_error(error)
    if not record or record.get('status') != 'done':
        return jsonify({'error': 'PLT 文件不存在或已过期'}), 404
    output_path = Path(record.get('result_path')) if record and record.get('result_path') else None
    if output_path is None or not output_path.exists():
        return jsonify({'error': 'PLT 文件不存在或已过期'}), 404
    filename = (record.get('result') or {}).get('filename', f'{job_id}.plt') if record else f'{job_id}.plt'
    return send_file(output_path, mimetype='application/octet-stream', as_attachment=True, download_name=filename, max_age=0)


@pdf_bp.post('/attachment/jobs')
def create_pattern_pdf_job():
    # 产品决定暂时关闭纸样附件 PDF 自动转换：在读取文件、计费与入队前直接拒绝，
    # 保护仍会调用旧接口的客户端。独立工具转换接口不受影响。
    # 旧网页在替换确认前会清空“来自 PDF 自动转换，请核对裁片”来源提示，而收到 410
    # 后画布/候选保留，故补一条条件性核对提醒；它不改变支持的格式、额度或 HTTP status。
    return jsonify({
        'error': (
            '纸样附件 PDF 自动转换已暂停，请先将文件转为 PLT 后再上传；'
            '若当前裁片来自 PDF，请重新核对裁片。'
        ),
        'status': 'disabled',
    }), 410
    uploaded = request.files.get('file')
    validation_error = validate_pdf_upload(uploaded)
    if validation_error:
        return validation_error
    billing = None
    record = None
    billing_confirmed = False
    try:
        source = uploaded.read()
        pdf_page_count(source)
        billing = authorize_pattern_pdf(
            request.headers.get('Authorization'),
            request.headers.get('X-Layout-Token'),
            conversion_request_id(),
            conversion_allow_charge(),
        )
        record = submit_job(
            'pattern_pdf_to_plt',
            source,
            safe_uploaded_filename(request.form.get('original_filename') or uploaded.filename),
            {},
            f"user:{billing['user_id']}",
            billing_request_id=billing['request_id'],
            billing_access_method=billing.get('access_method'),
            billing_status=billing.get('status'),
            billing_job_id=billing.get('job_id'),
        )
        record = confirm_submitted_job(record, f"user:{billing['user_id']}")
        billing_confirmed = True
    except SubmissionConflict as error:
        return jsonify({'error': str(error), 'status': 'conflict'}), 409
    except BillingRejected as error:
        rollback_conversion_submission(billing, record, billing_confirmed)
        return billing_error(error)
    except RedisError as error:
        rollback_conversion_submission(billing, record, billing_confirmed)
        return redis_unavailable(error)
    except QueueRejected as error:
        rollback_conversion_submission(billing, record, billing_confirmed)
        return queue_error(error)
    except ValueError as error:
        rollback_conversion_submission(billing, record, billing_confirmed)
        return jsonify({'error': str(error)}), 422
    except Exception:
        rollback_conversion_submission(billing, record, billing_confirmed)
        raise
    return jsonify(job_response(record)), 200


@pdf_bp.get('/attachment/jobs/<job_id>')
def get_pattern_pdf_job(job_id):
    try:
        user_key = attachment_user_key()
        record = owned_job(job_id, 'pattern_pdf_to_plt', user_key)
        record = settle_terminal_conversion_billing(record)
    except BillingRejected as error:
        return billing_error(error)
    if record:
        return jsonify(job_response(record))
    return jsonify({'error': '任务不存在或已过期'}), 404


@pdf_bp.delete('/attachment/jobs/<job_id>')
def cancel_pattern_pdf_job(job_id):
    try:
        user_key = attachment_user_key()
        owned = owned_job(job_id, 'pattern_pdf_to_plt', user_key)
        if not owned:
            return jsonify({'error': '任务不存在或已过期'}), 404
        record = cancel_job(job_id, user_key, expected_type='pattern_pdf_to_plt')
        record = settle_terminal_conversion_billing(record)
    except BillingRejected as error:
        return billing_error(error)
    except PermissionError as error:
        return jsonify({'error': str(error)}), 403
    except QueueRejected as error:
        return queue_error(error)
    except RedisError as error:
        return redis_unavailable(error)
    if not record:
        return jsonify({'error': '任务不存在或已过期'}), 404
    return jsonify(job_response(record))


@pdf_bp.get('/attachment/files/<job_id>.plt')
def download_attachment_plt(job_id):
    try:
        user_key = attachment_user_key()
        record = owned_job(job_id, 'pattern_pdf_to_plt', user_key)
    except BillingRejected as error:
        return billing_error(error)
    if not record or record.get('status') != 'done':
        return jsonify({'error': 'PLT 文件不存在或已过期'}), 404
    output_path = Path(record.get('result_path')) if record else None
    if output_path is None or not output_path.exists():
        return jsonify({'error': 'PLT 文件不存在或已过期'}), 404
    filename = (record.get('result') or {}).get('filename', f'{job_id}.plt')
    return send_file(
        output_path,
        mimetype='application/octet-stream',
        as_attachment=True,
        download_name=filename,
        max_age=0,
    )


@plt_bp.get('/metrics')
@pdf_bp.get('/metrics')
def metrics():
    metrics_token = os.getenv('PLT_METRICS_TOKEN')
    if not metrics_token:
        return jsonify({'error': '指标接口未启用'}), 404
    if request.headers.get('X-Metrics-Token') != metrics_token:
        return jsonify({'error': '需要指标访问令牌'}), 401
    try:
        connection = redis_connection()
        connection.ping()
    except RedisError as error:
        return redis_unavailable(error)
    from .job_queue import queue_load
    return jsonify({
        'queue': queue_load(connection),
        'metrics': {
            (key.decode('utf-8') if isinstance(key, bytes) else key): int(value)
            for key, value in connection.hgetall('plt-converter:metrics').items()
        },
    })


def validate_upload(uploaded):
    if uploaded is None or not uploaded.filename:
        return jsonify({'error': '请选择 PLT 文件'}), 400
    extension = uploaded.filename.rsplit('.', 1)[-1].lower() if '.' in uploaded.filename else ''
    if extension not in ALLOWED_EXTENSIONS:
        return jsonify({'error': '只支持 .plt、.hpgl 或 .txt 文件'}), 415
    size_error = validate_uploaded_file_size(uploaded)
    if size_error:
        return size_error
    return None


def validate_pdf_upload(uploaded):
    if uploaded is None or not uploaded.filename:
        return jsonify({'error': '请选择 PDF 文件'}), 400
    extension = uploaded.filename.rsplit('.', 1)[-1].lower() if '.' in uploaded.filename else ''
    if extension not in PDF_ALLOWED_EXTENSIONS:
        return jsonify({'error': '只支持 .pdf 文件'}), 415
    size_error = validate_uploaded_file_size(uploaded)
    if size_error:
        return size_error
    return None


def validate_uploaded_file_size(uploaded):
    maximum_bytes = int(current_app.config['PLT_MAX_UPLOAD_BYTES'])
    try:
        position = uploaded.stream.tell()
        uploaded.stream.seek(0, os.SEEK_END)
        size = uploaded.stream.tell()
        uploaded.stream.seek(position)
    except (AttributeError, OSError, ValueError):
        return None
    if size > maximum_bytes:
        maximum_mb = int(current_app.config['PLT_MAX_UPLOAD_MB'])
        return jsonify({'error': f'上传文件不能超过 {maximum_mb}MB'}), 413
    return None


def safe_uploaded_filename(filename):
    """保留可读的 Unicode 文件名，同时移除路径和危险字符。"""
    raw = unicodedata.normalize('NFC', str(filename or '')).replace('\\', '/')
    name = raw.rsplit('/', 1)[-1].strip()
    extension = name.rsplit('.', 1)[-1].lower() if '.' in name else ''
    raw_stem = name.rsplit('.', 1)[0] if extension else name
    stem = re.sub(r'[\x00-\x1f\x7f/:*?"<>|\\]', '_', raw_stem)
    stem = re.sub(r'\s+', ' ', stem).strip(' .')[:60].rstrip(' .') or 'upload'
    safe_extension = re.sub(r'[^a-z0-9]', '', extension)[:10]
    return f'{stem}.{safe_extension}' if safe_extension else stem


def parse_units_per_inch(form):
    try:
        value = int(form.get('units_per_inch', 1016))
    except (TypeError, ValueError):
        value = 1016
    if value <= 0:
        raise ValueError('units_per_inch 必须大于 0')
    try:
        finite_value = float(value)
    except OverflowError as error:
        raise ValueError('units_per_inch 参数无效') from error
    if not math.isfinite(finite_value):
        raise ValueError('units_per_inch 参数无效')
    return value


def _parse_page_index(value):
    if isinstance(value, bool):
        raise ValueError('页码必须是整数')
    if isinstance(value, float):
        if not math.isfinite(value) or not value.is_integer():
            raise ValueError('页码必须是整数')
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, str) and re.fullmatch(r'[+-]?\d+', value.strip()):
        return int(value.strip())
    raise ValueError('页码必须是整数')


def parse_render_options(form):
    def number(name, default):
        try:
            value = float(form.get(name, default))
        except (TypeError, ValueError):
            return default
        if not math.isfinite(value):
            raise ValueError(f'{name} 参数无效')
        return value

    def boolean(name, default=False):
        value = str(form.get(name, '')).lower()
        if not value:
            return default
        return value in {'1', 'true', 'yes', 'on'}

    def page_indexes(name):
        raw_value = form.get(name, '')
        if raw_value == '' or raw_value is None:
            return None
        try:
            decoded = json.loads(raw_value)
            if not isinstance(decoded, list):
                raise ValueError
            return [_parse_page_index(value) for value in decoded]
        except (TypeError, ValueError, OverflowError, json.JSONDecodeError):
            raise ValueError(f'{name} 参数无效')

    return {
        'units_per_inch': parse_units_per_inch(form),
        'paper_size': str(form.get('paper_size', 'A4')).upper(),
        'orientation': str(form.get('orientation', 'portrait')).lower(),
        'margin_mm': number('margin_mm', 10),
        'line_width_mm': number('line_width_mm', 0.265),
        'single_page_output': boolean('single_page_output'),
        'show_page_number': boolean('show_page_number', True),
        'enabled_pages': page_indexes('enabled_pages'),
        'disabled_pages': page_indexes('disabled_pages'),
    }


def parse_pdf_render_options(form):
    def number(name, default):
        try:
            value = float(form.get(name, default))
        except (TypeError, ValueError):
            return default
        if not math.isfinite(value):
            raise ValueError(f'{name} 参数无效')
        return value

    def non_negative_number(name, default=0):
        raw_value = form.get(name, default)
        try:
            value = float(raw_value)
        except (TypeError, ValueError) as error:
            raise ValueError(f'{name} 参数无效') from error
        if not math.isfinite(value) or value < 0:
            raise ValueError(f'{name} 必须是大于等于 0 的有限数值')
        return value

    raw_enabled_pages = form.get('enabled_pages', '')
    enabled_pages = None
    if raw_enabled_pages:
        try:
            parsed_pages = json.loads(raw_enabled_pages)
            if not isinstance(parsed_pages, list):
                raise ValueError('enabled_pages 参数无效')
            enabled_pages = [_parse_page_index(value) for value in parsed_pages]
        except (TypeError, ValueError, OverflowError, json.JSONDecodeError) as error:
            raise ValueError('enabled_pages 参数无效') from error
    raw_page_slots = form.get('page_slots', '')
    page_slots = None
    if raw_page_slots:
        try:
            parsed_slots = json.loads(raw_page_slots)
            if not isinstance(parsed_slots, list):
                raise ValueError('page_slots 参数无效')
            page_slots = [
                None if value is None else _parse_page_index(value)
                for value in parsed_slots
            ]
        except (TypeError, ValueError, OverflowError, json.JSONDecodeError) as error:
            raise ValueError('page_slots 参数无效') from error
    raw_output_rotation = form.get('output_rotation', 0)
    try:
        output_rotation = int(raw_output_rotation)
    except (TypeError, ValueError) as error:
        raise ValueError('output_rotation 参数无效') from error
    if output_rotation not in {0, 90, 180, 270}:
        raise ValueError('output_rotation 只支持 0、90、180、270')
    return {
        'units_per_inch': parse_units_per_inch(form),
        'rows': max(1, min(24, int(number('rows', 1)))),
        'columns': max(1, min(24, int(number('columns', 1)))),
        'order': str(form.get('order', 'row')).lower(),
        'margin_mm': number('margin_mm', 0),
        'crop_left_mm': non_negative_number('crop_left_mm'),
        'crop_right_mm': non_negative_number('crop_right_mm'),
        'crop_top_mm': non_negative_number('crop_top_mm'),
        'crop_bottom_mm': non_negative_number('crop_bottom_mm'),
        'line_width_mm': number('line_width_mm', DEFAULT_PDF_TO_PLT_LINE_WIDTH_MM),
        'enabled_pages': enabled_pages,
        'page_slots': page_slots,
        'output_rotation': output_rotation,
        'metadata_mode': form.get('metadata_mode'),
        **({'simple_mode': True} if parse_pdf_boolean('simple_mode', form.get('simple_mode', False)) else {}),
        'preserve_outer_edges': parse_preserve_outer_edges(form.get('preserve_outer_edges', False)),
    }


def parse_pdf_to_pdf_options(form):
    paper_size = str(form.get('paper_size', '')).upper()
    if paper_size not in SUPPORTED_PAPER_SIZES | {SINGLE_PAGE_PAPER_SIZE}:
        raise ValueError('目标纸张只支持整张单页或 A0、A1、A2、A3、A4')
    return {'paper_size': paper_size}

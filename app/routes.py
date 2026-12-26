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
from .tasks import finalize_ready_conversion_job, settle_release_with_conflict_guard, validate_plt_dimensions
from .services.plt_metadata import inspect_plt
from .services.plt_conversion_parser import parse_conversion_plt, strip_conversion_header
from .services.pdf_renderer import measure_display_bounds
from .services.pdf_to_pdf import SINGLE_PAGE_PAPER_SIZE, SUPPORTED_PAPER_SIZES, pdf_page_count
from .services.pdf_to_plt import (
    DEFAULT_PDF_TO_PLT_LINE_WIDTH_MM, parse_pdf_boolean, parse_preserve_outer_edges,
    read_pdf_layout_metadata, validate_metadata_mode, load_fitz, transparent_preview,
    parse_page_crop_margins,
)
from .job_queue import (
    JOB_OUTPUT_VERSIONS,
    ConversionResultReadError,
    QueueRejected,
    SubmissionConflict,
    SubmissionLockBusy,
    SubmissionReservationRejected,
    SubmissionStateUncertain,
    cancel_job,
    claim_unsubmitted_reservation,
    confirm_job_billing,
    enforce_rate_limit,
    enqueue_pdf_layout_suggestion,
    load_job,
    queue_position,
    read_source_upload,
    redis_connection,
    result_file_size,
    store_source_upload,
    submission_fingerprint,
    submit_job,
    update_job,
    verified_conversion_result_available,
)
from redis.exceptions import RedisError


plt_bp = Blueprint('plt', __name__, url_prefix='/api/v1/plt')
pdf_bp = Blueprint('pdf', __name__, url_prefix='/api/v1/pdf')
ALLOWED_EXTENSIONS = {'plt', 'hpgl', 'txt'}
# WeChat may use the temporary path's basename in the multipart header.
# A transport suffix alone is never evidence of a drawing.
TEMP_UPLOAD_EXTENSIONS = {'', 'tmp', 'temp', 'bin', 'dat', 'file', 'unknown', 'wxfile'}
PDF_ALLOWED_EXTENSIONS = {'pdf'}
PDF_TO_PLT_UPLOAD_ENDPOINTS = {'pdf.preview_pdf', 'pdf.create_pdf_to_plt_job'}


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


def reservation_fields(billing):
    expiry = billing.get('expires_at')
    result = {'reservation_expires_at': expiry} if expiry else {}
    if billing.get('reservation_id'):
        result['reservation_id'] = billing['reservation_id']
    return result


def submission_conflict_response(error):
    payload = {'error': str(error), 'status': 'conflict'}
    if getattr(error, 'code', None) == 'conversion_result_unavailable':
        payload['code'] = error.code
    return jsonify(payload), 409


def rollback_conversion_submission(billing, record, billing_confirmed=False, *, retry_reservation=False):
    if billing_confirmed or not billing:
        return
    # Only the submission which first created this job owns rollback.
    # A retry can fail after the original was queued or already completed.
    if (record and record.get('deduplicated')) or (not record and billing.get('idempotent') and not retry_reservation):
        return
    job_id = record.get('job_id') if record else None
    if job_id:
        try:
            cancelled = cancel_job(job_id, f"user:{billing['user_id']}", only_unconfirmed=True)
            if (not cancelled or cancelled.get('status') != 'cancelled'
                    or cancelled.get('billing_confirmed') or cancelled.get('billing_expired')):
                return
        except (RedisError, QueueRejected, PermissionError):
            # A concurrent retry may already own a confirmed job.
            return
    elif billing.get('reservation_id'):
        try:
            if not claim_unsubmitted_reservation(
                f"user:{billing['user_id']}", billing['request_id'], billing['reservation_id'],
            ):
                return
        except RedisError:
            return
    try:
        release_conversion(billing['user_id'], billing['request_id'], job_id, **reservation_fields(billing))
    except BillingRejected:
        # A release conflict must not mask the original submission failure.
        pass


def confirm_submitted_job(record, user_key, admission=None):
    """Confirm a submitted job without dropping its replay marker."""
    deduplicated = record.get('deduplicated', False)
    expires_at = admission.get('expires_at') if isinstance(admission, dict) else None
    deadline = {'billing_expires_at': expires_at} if expires_at else {}
    confirmed = confirm_job_billing(record['job_id'], user_key, **deadline)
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
    if (record.get('billing_released') is True or record.get('billing_release_conflict') is True
            or record.get('billing_expired') is True):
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
    if record.get('billing_release_conflict') or record.get('billing_expired'):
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
    if request.endpoint in PDF_TO_PLT_UPLOAD_ENDPOINTS:
        # 解析 multipart 前只为 PDF 转 PLT 的当前请求使用专属上限。
        request.max_content_length = current_app.config['PDF_TO_PLT_MAX_CONTENT_LENGTH']
    try:
        enforce_upload_limits()
    except RedisError as error:
        return redis_unavailable(error)
    except QueueRejected as error:
        return queue_error(error)
    return None


def upload_too_large(_error=None):
    if request.endpoint in PDF_TO_PLT_UPLOAD_ENDPOINTS:
        limit = f"{current_app.config['PDF_TO_PLT_MAX_UPLOAD_MB']} MiB"
    else:
        limit = f"{current_app.config['PLT_MAX_UPLOAD_MB']}MB"
    return jsonify({'error': f'上传文件不能超过 {limit}'}), 413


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
        result_size = record.get('result_size_bytes') or result_file_size(record.get('result_path'))
        if result_size > 0:
            response['result_size_bytes'] = result_size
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
            response['supports_simple_layout'] = True
            response['supports_shared_layout'] = True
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
    filename, validation_error = validate_plt_upload(uploaded, request.form.get('original_filename'))
    if validation_error:
        return validation_error

    try:
        enforce_rate_limit(request_user_key(), scope='preview', limit_env='PLT_PREVIEW_RATE_LIMIT_PER_MINUTE')
    except RedisError as error:
        return redis_unavailable(error)
    except QueueRejected as error:
        return queue_error(error)
    source, metadata, error = read_plt_drawing(uploaded)
    if error:
        return error
    try:
        document = parse_conversion_plt(source, units_per_inch=metadata['units_per_inch'],
                             **_dash_options(request.form))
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
    filename, validation_error = validate_plt_upload(uploaded, request.form.get('original_filename'))
    if validation_error:
        return validation_error

    source, _, error = read_plt_drawing(uploaded)
    if error:
        return error
    try:
        options = parse_render_options(request.form)
    except ValueError as error:
        return jsonify({'error': str(error)}), 422
    billing = None
    record = None
    billing_confirmed = False
    try:
        billing = authorize_job('plt_to_pdf')
        record = submit_job(
            'plt_to_pdf',
            source,
            filename,
            options,
            f"user:{billing['user_id']}",
            billing_request_id=billing['request_id'],
            billing_access_method=billing.get('access_method'),
            billing_status=billing.get('status'),
            billing_job_id=billing.get('job_id'),
            **reservation_fields(billing),
        )
        admission = commit_conversion(billing['user_id'], billing['request_id'], record['job_id'], **reservation_fields(billing))
        billing_confirmed = True
        record = confirm_submitted_job(record, f"user:{billing['user_id']}", admission)
    except ConversionResultReadError:
        return conversion_result_read_unavailable()
    except SubmissionConflict as error:
        return submission_conflict_response(error)
    except BillingRejected as error:
        rollback_conversion_submission(billing, record, billing_confirmed)
        return billing_error(error)
    except SubmissionStateUncertain as error:
        return redis_unavailable(error)
    except RedisError as error:
        rollback_conversion_submission(billing, record, billing_confirmed)
        return redis_unavailable(error)
    except SubmissionLockBusy as error:
        return queue_error(error)
    except SubmissionReservationRejected as error:
        rollback_conversion_submission(billing, record, billing_confirmed, retry_reservation=True)
        return queue_error(error)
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


def conversion_result_read_unavailable():
    return jsonify({'error': '暂时无法读取成品，请稍后重试', 'status': 'unavailable'}), 503


def _send_conversion_download(record, *, fallback_filename, mimetype, unavailable_message):
    try:
        if verified_conversion_result_available(record):
            output_path = Path(record['result_path'])
            filename = (record.get('result') or {}).get('filename', fallback_filename)
            return send_file(
                output_path, mimetype=mimetype, as_attachment=True,
                download_name=filename, max_age=0,
            )
    except (FileNotFoundError, NotADirectoryError, IsADirectoryError):
        # 成品也可能在校验和发送之间按保留期清理。
        pass
    except (ConversionResultReadError, OSError):
        return conversion_result_read_unavailable()
    return jsonify({'error': unavailable_message}), 404


@plt_bp.get('/files/<job_id>.pdf')
def download_pdf(job_id):
    try:
        record = owned_job(job_id, 'plt_to_pdf')
    except BillingRejected as error:
        return billing_error(error)
    return _send_conversion_download(
        record, fallback_filename=f'{job_id}.pdf', mimetype='application/pdf',
        unavailable_message='文件不存在、已过期或不完整',
    )


@pdf_bp.get('/preview/limits')
def pdf_preview_limits():
    response = jsonify({'max_upload_bytes': current_app.config['PDF_TO_PLT_MAX_UPLOAD_BYTES']})
    response.cache_control.no_store = True
    return response


@pdf_bp.post('/preview')
def preview_pdf():
    uploaded = request.files.get('file')
    validation_error = validate_pdf_upload(uploaded)
    if validation_error:
        return validation_error
    try:
        simple_mode = parse_pdf_boolean('simple_mode', request.form.get('simple_mode', False))
        shared_layout = parse_pdf_boolean('shared_layout', request.form.get('shared_layout', False))
        selection = pdf_selection_id()
        source = uploaded.read()
        pdf_page_count(source)
        record = submit_job(
            'pdf_preview',
            source,
            pdf_source_filename(uploaded.filename),
            {**({'selection_id': selection} if selection else {}),
             **({'simple_mode': True} if simple_mode else {}),
             **({'shared_layout': True} if shared_layout else {})},
            request_user_key(),
        )
    except ValueError as error:
        return jsonify({'error': str(error)}), 422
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


def pdf_selection_id():
    selection = request.form.get('selection_id', '')
    if selection and not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', selection):
        raise ValueError('PDF 选择标记无效，请重新选择文件')
    return selection


def pdf_source_filename(fallback):
    original = request.form.get('original_filename', '').strip()
    return safe_uploaded_filename(original or fallback)


def read_completed_pdf_preview(preview_id):
    # The client already sent these bytes for preview. A reference is accepted
    # only for its original device and the stored, completed PDF preview.
    if not request.headers.get('X-Client-Key') or not re.fullmatch(r'[0-9a-f]{32}', preview_id):
        return None
    try:
        stored = read_source_upload(preview_id, 'pdf_preview', request_user_key())
    except (PermissionError, FileNotFoundError):
        return None
    if not stored:
        return None
    record, source = stored
    if record.get('status') != 'done' or not record.get('output_version'):
        return None
    fingerprint = submission_fingerprint('pdf_preview', source, record['filename'],
                                         record.get('options') or {}, record['output_version'])
    if fingerprint != record.get('fingerprint'):
        return None
    # Older previews have no selection identity. Ask the existing upload
    # fallback for the actual file rather than trusting an unrelated preview.
    bound_selection = (record.get('options') or {}).get('selection_id')
    if not bound_selection:
        return None
    if bound_selection != pdf_selection_id():
        raise SubmissionConflict('PDF 预览与当前选择不一致，请重新选择文件')
    supplied_name = request.form.get('original_filename', '').strip()
    if supplied_name and safe_uploaded_filename(supplied_name) != record['filename']:
        raise SubmissionConflict('PDF 文件名与当前预览不一致，请重新选择文件')
    return record['filename'], source


@pdf_bp.post('/jobs')
def create_pdf_to_plt_job():
    uploaded = request.files.get('file')
    try:
        if uploaded is None and request.form.get('preview_id'):
            stored = read_completed_pdf_preview(request.form['preview_id'])
            if stored is None:
                return jsonify({'code': 'preview_source_unavailable',
                                'error': '原预览文件不可用，请重新上传 PDF'}), 404
            source_filename, source = stored
            if len(source) > current_app.config['PDF_TO_PLT_MAX_UPLOAD_BYTES']:
                return upload_too_large()
        else:
            validation_error = validate_pdf_upload(uploaded)
            if validation_error:
                return validation_error
            source, source_filename = uploaded.read(), uploaded.filename
        options = parse_pdf_render_options(request.form)
        pdf_page_count(source)
        options['metadata_mode'] = validate_metadata_mode(
            request.form.get('metadata_mode'), read_pdf_layout_metadata(source)
        )
    except SubmissionConflict as error:
        return submission_conflict_response(error)
    except RedisError as error:
        return redis_unavailable(error)
    except QueueRejected as error:
        return queue_error(error)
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
            pdf_source_filename(source_filename),
            options,
            f"user:{billing['user_id']}",
            billing_request_id=billing['request_id'],
            billing_access_method=billing.get('access_method'),
            billing_status=billing.get('status'),
            billing_job_id=billing.get('job_id'),
            **reservation_fields(billing),
        )
        admission = commit_conversion(billing['user_id'], billing['request_id'], record['job_id'], **reservation_fields(billing))
        billing_confirmed = True
        record = confirm_submitted_job(record, f"user:{billing['user_id']}", admission)
    except ConversionResultReadError:
        return conversion_result_read_unavailable()
    except SubmissionConflict as error:
        return submission_conflict_response(error)
    except BillingRejected as error:
        rollback_conversion_submission(billing, record, billing_confirmed)
        return billing_error(error)
    except SubmissionStateUncertain as error:
        return redis_unavailable(error)
    except RedisError as error:
        rollback_conversion_submission(billing, record, billing_confirmed)
        return redis_unavailable(error)
    except SubmissionLockBusy as error:
        return queue_error(error)
    except SubmissionReservationRejected as error:
        rollback_conversion_submission(billing, record, billing_confirmed, retry_reservation=True)
        return queue_error(error)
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
            return jsonify({'code': 'repage_source_unavailable',
                            'error': '页数识别结果已过期，请重新选择 PDF'}), 404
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
            if len(source) > current_app.config['PLT_MAX_UPLOAD_BYTES']:
                return jsonify({'error': f"上传文件不能超过 {current_app.config['PLT_MAX_UPLOAD_MB']}MB"}), 413
            source_page_count = pdf_page_count(source)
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
            pdf_source_filename(source_filename),
            options,
            f"user:{billing['user_id']}",
            billing_request_id=billing['request_id'],
            billing_access_method=billing.get('access_method'),
            billing_status=billing.get('status'),
            billing_job_id=billing.get('job_id'),
            **reservation_fields(billing),
            **({'billing_expires_at': billing['expires_at']}
               if billing.get('access_method') == 'free' and billing.get('expires_at') else {}),
        )
        admission = None
        if billing.get('access_method') == 'ad':
            admission = commit_conversion(billing['user_id'], billing['request_id'], record['job_id'], **reservation_fields(billing))
            billing_confirmed = True
        record = confirm_submitted_job(record, f"user:{billing['user_id']}", admission)
        billing_confirmed = True
    except ConversionResultReadError:
        return conversion_result_read_unavailable()
    except SubmissionConflict as error:
        return submission_conflict_response(error)
    except BillingRejected as error:
        rollback_conversion_submission(billing, record, billing_confirmed)
        return billing_error(error, {'source_page_count': source_page_count})
    except SubmissionStateUncertain as error:
        return redis_unavailable(error)
    except RedisError as error:
        rollback_conversion_submission(billing, record, billing_confirmed)
        return redis_unavailable(error)
    except SubmissionLockBusy as error:
        return queue_error(error)
    except SubmissionReservationRejected as error:
        rollback_conversion_submission(billing, record, billing_confirmed, retry_reservation=True)
        return queue_error(error)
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
            pdf_source_filename(uploaded.filename),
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
    return _send_conversion_download(
        record, fallback_filename=f'{job_id}.pdf', mimetype='application/pdf',
        unavailable_message='PDF 文件不存在、已过期或不完整',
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
        simple_mode = parse_pdf_boolean('simple_mode', request.args.get(
            'simple_mode', (record.get('options') or {}).get('simple_mode', False)))
        shared_layout = parse_pdf_boolean('shared_layout', request.args.get('shared_layout', False))
        record = enqueue_pdf_layout_suggestion(
            job_id,
            request_user_key(),
            retry_failed=request.args.get('retry') == '1',
            metadata_mode=metadata_mode,
            page_indexes=page_indexes,
            **({'simple_mode': True} if simple_mode else {}),
            **({'shared_layout': True} if shared_layout else {}),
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
    return _send_conversion_download(
        record, fallback_filename=f'{job_id}.plt', mimetype='application/octet-stream',
        unavailable_message='PLT 文件不存在、已过期或不完整',
    )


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


def _upload_suffix(name):
    # Do not sanitize an unsupported suffix into an allowed one (e.g. p-l-t).
    return name.rpartition('.')[2].lower() if '.' in name else ''


def _upload_name_allowed(transport, original, allowed):
    """Accept a temporary basename only with a genuine supported picker name."""
    if original and _upload_suffix(original) not in allowed:
        return False
    extension = _upload_suffix(transport)
    if extension in allowed:
        return True
    return bool(original) and (extension in TEMP_UPLOAD_EXTENSIONS
                               or _upload_suffix(transport.rstrip()) in allowed)


def validate_plt_upload(uploaded, original_filename):
    original = (original_filename or '').strip()
    if uploaded is None or not (uploaded.filename or original):
        return None, (jsonify({'error': '请选择 PLT 文件'}), 400)
    transport = uploaded.filename or ''
    if not _upload_name_allowed(transport, original, ALLOWED_EXTENSIONS):
        return None, (jsonify({'error': '只支持 .plt、.hpgl 或 .txt 文件'}), 415)
    return safe_uploaded_filename(original or transport), validate_uploaded_file_size(uploaded)


def _dash_options(form):
    # Older clients have no way to display the estimate notice.
    if str(form.get('allow_dash_estimate', '')).lower() == 'true':
        return {'allow_dash_estimate': True}
    return {}


def read_plt_drawing(uploaded):
    """Use the same grammar and original bytes for preview and admission."""
    maximum = current_app.config['PLT_MAX_UPLOAD_BYTES']
    source = uploaded.stream.read(maximum + 1)
    if len(source) > maximum:
        return None, None, (jsonify({'error': f"上传文件不能超过 {current_app.config['PLT_MAX_UPLOAD_MB']}MB"}), 413)
    temporary = _upload_suffix(uploaded.filename or '') not in ALLOWED_EXTENSIONS
    try:
        # Compact HPGL may start with INSP1. Don't require a delimiter
        # between valid instructions or silently strip embedded NULs.
        prefix = strip_conversion_header(source)
        if prefix.startswith((b'%PDF-', b'PK\x03\x04', b'\x89PNG', b'\xff\xd8', b'GIF8')):
            raise ValueError('文件内容不是 PLT 绘图，请选择正确的文件')
        metadata = inspect_plt(source, units_per_inch=parse_units_per_inch(request.form),
                               include_dimension_bounds=True, **_dash_options(request.form))
    except (ValueError, OverflowError) as error:
        status = 415 if temporary else 422
        message = str(error) if isinstance(error, ValueError) else 'PLT 数值超过可识别范围'
        if message.startswith('PLT 命令数量过多，'):
            status = 422
            message += '。请检查是否有重复图形，或拆分后重新导出。'
        return None, None, (jsonify({'error': message}), status)
    try:
        validate_plt_dimensions(metadata)
    except ValueError as error:
        return None, None, (jsonify({'error': str(error)}), 422)
    metadata.pop('_dimension_bounds', None)
    return source, metadata, None


def validate_pdf_upload(uploaded):
    original = request.form.get('original_filename', '').strip()
    if uploaded is None or not (uploaded.filename or original):
        return jsonify({'error': '请选择 PDF 文件'}), 400
    if not _upload_name_allowed(uploaded.filename or '', original, PDF_ALLOWED_EXTENSIONS):
        return jsonify({'error': '只支持 .pdf 文件'}), 415
    return validate_uploaded_file_size(uploaded)


def validate_uploaded_file_size(uploaded):
    maximum_key = ('PDF_TO_PLT_MAX_UPLOAD_BYTES' if request.endpoint in PDF_TO_PLT_UPLOAD_ENDPOINTS
                   else 'PLT_MAX_UPLOAD_BYTES')
    maximum_bytes = int(current_app.config[maximum_key])
    try:
        position = uploaded.stream.tell()
        uploaded.stream.seek(0, os.SEEK_END)
        size = uploaded.stream.tell()
        uploaded.stream.seek(position)
    except (AttributeError, OSError, ValueError):
        return None
    if size > maximum_bytes:
        return upload_too_large()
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

    grid = {}
    if 'preview_rows' in form or 'preview_columns' in form:
        for name in ('preview_rows', 'preview_columns'):
            grid[name] = _parse_page_index(form.get(name))
            if grid[name] < 1:
                raise ValueError('预览行列数无效，请重新排版')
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
        **grid,
        **_dash_options(form),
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
    page_crop_margins = parse_page_crop_margins(form.get('page_crop_margins_mm'))
    fit_cells = parse_pdf_boolean('fit_cropped_cells', form.get('fit_cropped_cells', False))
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
        **({'page_crop_margins_mm': page_crop_margins} if page_crop_margins else {}),
        **({'fit_cropped_cells': True} if fit_cells else {}),
        'output_rotation': output_rotation,
        'metadata_mode': form.get('metadata_mode'),
        **({'simple_mode': True} if parse_pdf_boolean('simple_mode', form.get('simple_mode', False)) else {}),
        **({'allow_plain_fallback': True} if parse_pdf_boolean(
            'allow_plain_fallback', form.get('allow_plain_fallback', False)) else {}),
        'preserve_outer_edges': parse_preserve_outer_edges(form.get('preserve_outer_edges', False)),
    }


def parse_pdf_to_pdf_options(form):
    paper_size = str(form.get('paper_size', '')).upper()
    if paper_size not in SUPPORTED_PAPER_SIZES | {SINGLE_PAGE_PAPER_SIZE}:
        raise ValueError('目标纸张只支持整张单页或 A0、A1、A2、A3、A4')
    options = {'paper_size': paper_size}
    if parse_pdf_boolean('allow_pagewise_fallback', form.get('allow_pagewise_fallback', False)):
        options['allow_pagewise_fallback'] = True
    return options

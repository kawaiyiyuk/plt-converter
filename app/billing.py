import json
import os
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


class BillingRejected(Exception):
    def __init__(self, message, status_code=400, data=None):
        super().__init__(message)
        self.status_code = status_code
        self.data = data or {}


def _backend_url(path):
    base_url = os.getenv('WX_BACKEND_URL', '').rstrip('/')
    if not base_url:
        raise BillingRejected('转换计费服务未配置', 503)
    return f'{base_url}{path}'


def _json_request(path, payload, headers=None, *, method='POST'):
    request = Request(
        _backend_url(path),
        data=None if method == 'GET' else json.dumps(payload).encode('utf-8'),
        headers={'Content-Type': 'application/json', **(headers or {})},
        method=method,
    )
    try:
        with urlopen(request, timeout=8) as response:
            return response.status, json.loads(response.read().decode('utf-8') or '{}')
    except HTTPError as error:
        try:
            body = json.loads(error.read().decode('utf-8') or '{}')
        except (OSError, HTTPException, UnicodeDecodeError, json.JSONDecodeError):
            body = {}
        return error.code, body
    except (URLError, OSError, HTTPException, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise BillingRejected('转换计费服务暂时不可用，请稍后重试', 503) from error


def authorize_conversion(authorization, request_id, conversion_type, allow_charge=False):
    if not authorization:
        raise BillingRejected('请先登录后再使用转换功能', 401)
    if not request_id or len(request_id) > 64:
        raise BillingRejected('转换请求编号无效', 400)

    status, body = _json_request(
        '/api/v1/points/conversion/authorize',
        {
            'request_id': request_id,
            'conversion_type': conversion_type,
            'allow_charge': bool(allow_charge),
            'bind_reservation': True,
        },
        {'Authorization': authorization},
    )
    if status != 200:
        raise BillingRejected(body.get('message') or '转换额度确认失败', status, body.get('data'))
    data = body.get('data') or {}
    if not data.get('user_id'):
        raise BillingRejected('转换计费服务返回无效用户', 503)
    return data


def authorize_pattern_pdf(authorization, layout_token, request_id, allow_charge=False):
    if not authorization and not layout_token:
        raise BillingRejected('请先登录后再使用转换功能', 401)
    if not request_id or len(request_id) > 64:
        raise BillingRejected('转换请求编号无效', 400)

    headers = (
        {'Authorization': authorization}
        if authorization
        else {'X-Layout-Token': layout_token}
    )
    status, body = _json_request(
        '/api/v1/points/conversion/pattern-pdf/authorize',
        {
            'request_id': request_id,
            'allow_charge': bool(allow_charge),
        },
        headers,
    )
    if status != 200:
        raise BillingRejected(body.get('message') or '转换额度确认失败', status, body.get('data'))
    data = body.get('data') or {}
    if not data.get('user_id'):
        raise BillingRejected('转换计费服务返回无效用户', 503)
    return data


def identify_layout_user(token):
    if not token:
        raise BillingRejected('请先登录后再使用转换功能', 401)
    status, body = _json_request(
        '/api/v1/pattern-layout/identity',
        {},
        {'X-Layout-Token': token},
        method='GET',
    )
    if status != 200:
        raise BillingRejected(body.get('message') or '登录状态验证失败', status)
    user_id = (body.get('data') or {}).get('user_id')
    if not user_id:
        raise BillingRejected('登录状态验证失败', 401)
    return f'user:{user_id}'


def identify_user(authorization):
    if not authorization:
        raise BillingRejected('请先登录后再使用转换功能', 401)
    status, body = _json_request(
        '/api/v1/points/conversion/identity',
        {},
        {'Authorization': authorization},
    )
    if status != 200:
        raise BillingRejected(body.get('message') or '登录状态验证失败', status)
    user_id = (body.get('data') or {}).get('user_id')
    if not user_id:
        raise BillingRejected('登录状态验证失败', 401)
    return f'user:{user_id}'


def release_conversion(user_id, request_id, job_id=None, rollback_completed=False, reservation_expires_at=None, reservation_id=None):
    service_token = os.getenv('CONVERSION_SERVICE_TOKEN', '')
    if not service_token:
        return False
    try:
        payload = {'user_id': user_id, 'request_id': request_id, 'job_id': job_id}
        if reservation_id is not None:
            payload['reservation_id'] = reservation_id
        if reservation_expires_at is not None:
            payload['reservation_expires_at'] = reservation_expires_at
        if rollback_completed:
            payload['rollback_completed'] = True
        status, body = _json_request(
            '/api/v1/points/conversion/release',
            payload,
            {'X-Conversion-Service-Token': service_token},
        )
        if status == 409:
            # The billing record no longer matches this job id. Retrying cannot
            # succeed, so surface it instead of reporting a temporary failure.
            raise BillingRejected(
                body.get('message') or '转换任务编号与计费记录不匹配',
                409,
                body.get('data'),
            )
        if status != 200:
            return False
        data = body.get('data') or {}
        return data.get('released') is True or data.get('idempotent') is True
    except BillingRejected as error:
        if error.status_code == 409:
            raise
        return False


def verify_completed_conversion(user_id, request_id, job_id):
    """Recover a lost completion reply without consuming a new reservation."""
    token = os.getenv('CONVERSION_SERVICE_TOKEN', '')
    if not token:
        raise BillingRejected('转换计费服务未配置', 503)
    # Intentionally omit job_id and completed. An older backend must reject
    # this request as invalid, never treat it as a new admission or charge.
    status, body = _json_request(
        '/api/v1/points/conversion/commit',
        {'user_id': user_id, 'request_id': request_id, 'verify_completed_job_id': job_id},
        {'X-Conversion-Service-Token': token},
    )
    if status == 409:
        raise BillingRejected('原转换任务未结算或已过期', 409)
    data = body.get('data') if isinstance(body, dict) and body.get('code', 200) == 200 else None
    if status != 200 or not isinstance(data, dict) or data.get('completed') is not True:
        raise BillingRejected('暂时无法核对原转换任务，请稍后重试', 503)
    return True


def commit_conversion(user_id, request_id, job_id, completed=False, reservation_expires_at=None, reservation_id=None):
    service_token = os.getenv('CONVERSION_SERVICE_TOKEN', '')
    if not service_token:
        raise BillingRejected('转换计费服务未配置', 503)
    status, body = _json_request(
        '/api/v1/points/conversion/commit',
        {
            'user_id': user_id,
            'request_id': request_id,
            'job_id': job_id,
            'completed': bool(completed),
            **({'reservation_id': reservation_id} if reservation_id is not None else {}),
            **({'reservation_expires_at': reservation_expires_at} if reservation_expires_at is not None else {}),
        },
        {'X-Conversion-Service-Token': service_token},
    )
    if status != 200:
        body = body if isinstance(body, dict) else {}
        raise BillingRejected(body.get('message') or '转换额度提交失败', status, body.get('data'))
    data = body.get('data') if isinstance(body, dict) and body.get('code', 200) == 200 else None
    if not isinstance(data, dict) or data.get('success') is not True:
        raise BillingRejected('转换计费服务未返回有效确认，请稍后重试', 503)
    return data

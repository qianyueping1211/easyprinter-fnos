import io
import logging
import os
import platform
import re
import socket
import time
from urllib.parse import quote

import requests
from flask import Response, jsonify, request

import app as base_app
import config
from cloud_identity import cloud_identity
from cups_manager import cups_mgr

logger = logging.getLogger('easyprinter.fnos-account-extras')
_STARTED_AT = time.time()
_DEVICE_ALIAS_PATH = os.path.join('/data/cloud', 'device_alias.txt')


class ExtensionApiError(RuntimeError):
    def __init__(self, code, message='', status=0, data=None):
        super().__init__(message or code)
        self.code = str(code or 'FNOS_EXTENSION_ERROR')
        self.status = int(status or 0)
        self.data = data if isinstance(data, dict) else {}


def _ok(data=None):
    return jsonify({'success': True, 'data': data or {}})


def _error(exc):
    status = int(getattr(exc, 'status', 0) or 0)
    if status < 400 or status > 599:
        status = 500
    code = str(getattr(exc, 'code', '') or 'FNOS_EXTENSION_ERROR')
    data = getattr(exc, 'data', {})
    if not isinstance(data, dict):
        data = {}
    if status >= 500 and not isinstance(exc, ExtensionApiError):
        logger.exception('fnOS account extension failed')
    return jsonify({
        'success': False,
        'error_code': code,
        'message': str(exc) or code,
        'data': data,
    }), status


def _require_ajax():
    if request.headers.get('X-Requested-With', '') != 'XMLHttpRequest':
        raise ExtensionApiError('REQUEST_REJECTED', '请求来源校验失败，请刷新页面后重试', 403)


def _clean_id(value, field='参数', max_len=160):
    value = str(value or '').strip()
    if not value or len(value) > max_len or any(ord(ch) < 32 for ch in value):
        raise ExtensionApiError('INVALID_REQUEST', '{}无效'.format(field), 400)
    return value


def _client_headers():
    token = str(cloud_identity.client_token or '').strip()
    if not token:
        raise ExtensionApiError('CLIENT_NOT_REGISTERED', '当前飞牛设备尚未完成云端注册', 503)
    headers = {'X-EasyPrinter-Client-Token': token}
    session_id = str(cloud_identity.client_session_id or '').strip()
    if session_id:
        headers['X-EasyPrinter-Client-Session'] = session_id
    return headers


def _fresh_access_token(account_session):
    with account_session._lock:
        token = str(account_session.access_token or '')
        refresh = str(account_session.refresh_token or '')
        expired = (not token) or time.time() >= float(account_session.access_valid_until or 0)
    if refresh and expired:
        if not account_session.refresh():
            with account_session._lock:
                token = str(account_session.access_token or '')
                refresh = str(account_session.refresh_token or '')
                expired = (not token) or time.time() >= float(account_session.access_valid_until or 0)
            if refresh and expired:
                raise ExtensionApiError('AUTH_REFRESH_UNAVAILABLE', '账号会话刷新暂时失败，请稍后重试', 503)
    with account_session._lock:
        token = str(account_session.access_token or '')
    if not token:
        raise ExtensionApiError('AUTH_REQUIRED', '请先登录 EasyPrinter 账号', 401)
    return token


def _support_json(account_session, method, path, body=None):
    return account_session._authorized(method, path, body, headers=_client_headers())


def _support_request(account_session, method, path, *, data=None, files=None, timeout=20, retry=True):
    token = _fresh_access_token(account_session)
    headers = {'Accept': 'application/json', 'Authorization': 'Bearer ' + token}
    headers.update(_client_headers())
    response = account_session._session.request(
        method, account_session._url(path), headers=headers,
        data=data, files=files, timeout=timeout, allow_redirects=False)
    if response.status_code == 401 and retry:
        try:
            response.close()
        except Exception:
            pass
        if account_session.refresh(force=True, failed_access_token=token):
            return _support_request(
                account_session, method, path, data=data, files=files,
                timeout=timeout, retry=False)
    return response


def _support_multipart(account_session, path, fields, file_field, filename, payload, mime, timeout=30):
    files = {file_field: (filename, payload, mime)}
    try:
        response = _support_request(
            account_session, 'POST', path, data=fields, files=files,
            timeout=timeout)
    except requests.RequestException as exc:
        raise ExtensionApiError('SUPPORT_NETWORK_ERROR', '在线客服暂时无法连接服务器，请稍后重试', 503) from exc
    try:
        return account_session._decode(response)
    finally:
        response.close()


def _read_image(storage, limit=5 * 1024 * 1024):
    if not storage or not storage.filename:
        raise ExtensionApiError('SUPPORT_IMAGE_REQUIRED', '请选择要发送的图片', 400)
    data = storage.stream.read(limit + 1)
    if not data or len(data) > limit:
        raise ExtensionApiError('SUPPORT_IMAGE_TOO_LARGE', '客服图片必须小于 5MB', 413)
    if data.startswith(b'\xff\xd8'):
        return data, 'image/jpeg', '.jpg'
    if data.startswith(b'\x89PNG\r\n\x1a\n'):
        return data, 'image/png', '.png'
    if len(data) >= 12 and data[:4] == b'RIFF' and data[8:12] == b'WEBP':
        return data, 'image/webp', '.webp'
    raise ExtensionApiError('SUPPORT_IMAGE_INVALID', '在线客服仅支持 JPG、PNG、WebP 图片', 400)


def _save_device_alias(alias):
    alias = str(alias or '').strip()[:100]
    if not alias:
        return
    directory = os.path.dirname(_DEVICE_ALIAS_PATH)
    os.makedirs(directory, mode=0o700, exist_ok=True)
    tmp = _DEVICE_ALIAS_PATH + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as handle:
        handle.write(alias)
        handle.flush()
        os.fsync(handle.fileno())
    os.chmod(tmp, 0o600)
    os.replace(tmp, _DEVICE_ALIAS_PATH)
    try:
        os.chmod(_DEVICE_ALIAS_PATH, 0o600)
    except OSError:
        pass


def _support_version():
    base = str(os.environ.get('EASYPRINTER_VERSION', '') or '1.6.9').strip()
    hotfix = str(os.environ.get('EASYPRINTER_ACTIVE_HOTFIX', '') or '').strip()
    return ('{} / hotfix {}'.format(base, hotfix) if hotfix else base)[:80]


def _printer_connection(printer):
    uri = str((printer or {}).get('device_uri') or '').lower()
    if uri.startswith('usb://'):
        return 'USB'
    if uri.startswith(('ipp://', 'ipps://', 'socket://', 'lpd://', 'http://', 'https://')):
        return '网络'
    return 'CUPS'


def _diagnostics():
    printers = []
    try:
        printers = list(cups_mgr.get_printers() or [])
    except Exception:
        printers = []
    default = next((item for item in printers if item.get('is_default')), printers[0] if printers else {})
    state = str(default.get('state') or '').lower()
    online = bool(default) and bool(default.get('accepting', True)) and state != 'stopped'
    cloud = base_app.cloud_client.status()
    last_error = str(cloud.get('last_error') or '').lower()
    if 'timeout' in last_error:
        last_error_code = 'CLOUD_TIMEOUT'
    elif 'offline' in last_error or '离线' in last_error:
        last_error_code = 'CLOUD_OFFLINE'
    elif last_error:
        last_error_code = 'CLOUD_ERROR'
    else:
        last_error_code = ''
    return {
        'client_version': _support_version(),
        'device_id': str(cloud_identity.device_id or ''),
        # Reuse the existing cross-client protocol field. The server's support
        # diagnostics whitelist still calls this windows_version, but its value
        # is a generic OS descriptor and can safely carry fnOS/Linux details.
        'windows_version': '{} {} ({})'.format(platform.system() or 'Linux', platform.release(), platform.machine()),
        'cloud_state': 'online' if cloud.get('online') else 'offline',
        'uptime_seconds': max(0, int(time.time() - _STARTED_AT)),
        'printer_name': str(default.get('display_name') or default.get('name') or '')[:160],
        'printer_status': 'online' if online else ('offline' if default else 'unknown'),
        'printer_connection': _printer_connection(default),
        'printer_count': len(printers),
        'last_error_code': last_error_code,
    }


_SECRET_RE = re.compile(
    r'(?i)((?:access_token|refresh_token|client_token|password|passwd|cookie|session|secret|authorization)'
    r'[\"\']?\s*[:=]\s*[\"\']?)[^\s\"\',}]+')
_QUERY_SECRET_RE = re.compile(r'(?i)([?&](?:token|sign|signature|secret|credential|key|password)=)[^&\s]+')
_BEARER_RE = re.compile(r'(?i)(Bearer\s+)[A-Za-z0-9._~+/=-]+')
_PRINT_FILE_RE = re.compile(r'(?i)[^\s\"\']+\.(?:pdf|doc|docx|xls|xlsx|ppt|pptx|txt|jpg|jpeg|png|webp|ofd)')
_LINUX_PATH_RE = re.compile(r'(?<![A-Za-z0-9_])/(?:data|home|mnt|media|tmp|var/tmp)/[^\s\"\']*')
_PHONE_RE = re.compile(r'(?<!\d)1\d{10}(?!\d)')
_EMAIL_RE = re.compile(r'(?i)\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b')
_LOG_TIMESTAMP_RE = re.compile(r'^(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2}:\d{2})(?:[,.]\d+)?')


def _redact_log_line(text):
    text = str(text or '').replace('\r', ' ').replace('\n', ' ')
    text = _BEARER_RE.sub(r'\1***', text)
    text = _SECRET_RE.sub(r'\1***', text)
    text = _QUERY_SECRET_RE.sub(r'\1***', text)
    text = _PRINT_FILE_RE.sub('<PRINT_FILE>', text)
    text = _LINUX_PATH_RE.sub('<LOCAL_PATH>', text)
    text = _PHONE_RE.sub('<PHONE>', text)
    text = _EMAIL_RE.sub('<EMAIL>', text)
    return text


def _log_line_recency(text, cutoff):
    match = _LOG_TIMESTAMP_RE.match(str(text or ''))
    if not match:
        return None
    try:
        timestamp = time.mktime(time.strptime(
            '{} {}'.format(match.group(1), match.group(2)),
            '%Y-%m-%d %H:%M:%S'))
    except (ValueError, OverflowError):
        return None
    return timestamp >= cutoff


def _sanitized_debug_log():
    output = io.StringIO()
    header = (
        'EasyPrinter fnOS Support Debug Log\n'
        'Generated: {}\n'
        'Scope: recent 30 minutes; text sanitized; print files are never uploaded\n\n'
    ).format(time.strftime('%Y-%m-%dT%H:%M:%S%z'))
    output.write(header)
    # The cloud endpoint rejects log_file above 2 MiB. Count actual UTF-8
    # bytes, not StringIO characters, so Chinese logs cannot exceed the wire
    # limit even when every visible character takes multiple bytes.
    max_bytes = 1800 * 1024
    written_bytes = len(header.encode('utf-8'))
    cutoff = time.time() - 30 * 60
    root = os.path.realpath(config.LOG_DIR)
    candidates = []
    try:
        for name in os.listdir(root):
            path = os.path.realpath(os.path.join(root, name))
            if not (path == root or path.startswith(root + os.sep)):
                continue
            if os.path.islink(os.path.join(root, name)) or not os.path.isfile(path):
                continue
            if not name.lower().endswith(('.log', '.txt')):
                continue
            stat = os.stat(path)
            if stat.st_mtime < cutoff:
                continue
            candidates.append((stat.st_mtime, path))
    except OSError:
        candidates = []
    for _, path in sorted(candidates, reverse=True)[:6]:
        try:
            size = os.path.getsize(path)
            include_continuation = False
            with open(path, 'rb') as handle:
                if size > 512 * 1024:
                    handle.seek(size - 512 * 1024)
                    handle.readline()
                for raw in handle:
                    line = raw.decode('utf-8', errors='replace').strip()
                    if not line:
                        continue
                    recency = _log_line_recency(line, cutoff)
                    if recency is True:
                        include_continuation = True
                    elif recency is False:
                        include_continuation = False
                        continue
                    elif not include_continuation:
                        # Only keep un-timestamped lines when they continue a
                        # timestamped recent entry (for example a traceback).
                        continue
                    safe_line = _redact_log_line(line) + '\n'
                    safe_bytes = safe_line.encode('utf-8')
                    if written_bytes + len(safe_bytes) > max_bytes:
                        return output.getvalue().encode('utf-8')
                    output.write(safe_line)
                    written_bytes += len(safe_bytes)
        except OSError:
            continue
    return output.getvalue().encode('utf-8')


def init_account_extras(app, account_session):
    """Register optional account/support routes without touching print workers."""
    if 'fnos_account_devices' in app.view_functions:
        return

    login_required = base_app.login_required

    @login_required
    def account_devices():
        try:
            data = account_session._authorized('GET', '/api/v1/me/devices')
            return _ok({
                'devices': data.get('devices') or [],
                'device_count': int(data.get('device_count') or 0),
                'max_devices': int(data.get('max_devices') or 0),
                'current_device_id': str(cloud_identity.device_id or ''),
            })
        except Exception as exc:
            return _error(exc)

    @login_required
    def account_device_settings(device_id):
        try:
            _require_ajax()
            device_id = _clean_id(device_id, '设备 ID', 160)
            body = request.get_json(silent=True) or {}
            alias = str(body.get('alias') or '').strip()
            if not alias or len(alias) > 100:
                raise ExtensionApiError('INVALID_DEVICE_ALIAS', '设备名称不能为空且不能超过 100 个字符', 400)
            set_default = bool(body.get('set_default'))
            data = account_session._authorized(
                'POST', '/api/v1/devices/{}/settings'.format(quote(device_id, safe='')),
                {'alias': alias, 'set_default': set_default})
            if device_id == str(cloud_identity.device_id or ''):
                _save_device_alias(alias)
            return _ok(data)
        except Exception as exc:
            return _error(exc)

    @login_required
    def account_device_unbind(binding_id):
        try:
            _require_ajax()
            binding_id = _clean_id(binding_id, '绑定 ID', 160)
            data = account_session._authorized(
                'DELETE', '/api/v1/bind/{}'.format(quote(binding_id, safe='')))
            return _ok(data)
        except Exception as exc:
            return _error(exc)

    @login_required
    def support_access():
        try:
            path = '/api/v1/support/access?device_id=' + quote(str(cloud_identity.device_id or ''), safe='')
            return _ok(_support_json(account_session, 'GET', path))
        except Exception as exc:
            return _error(exc)

    @login_required
    def support_open():
        try:
            _require_ajax()
            return _ok(_support_json(account_session, 'POST', '/api/v1/support/conversations/open', {
                'device_id': str(cloud_identity.device_id or '')
            }))
        except Exception as exc:
            return _error(exc)

    @login_required
    def support_messages():
        try:
            conversation_id = _clean_id(request.args.get('conversation_id'), '会话 ID')
            after_id = max(0, int(request.args.get('after_id', 0) or 0))
            path = '/api/v1/support/messages?device_id={}&conversation_id={}&after_id={}'.format(
                quote(str(cloud_identity.device_id or ''), safe=''),
                quote(conversation_id, safe=''), after_id)
            return _ok(_support_json(account_session, 'GET', path))
        except Exception as exc:
            return _error(exc)

    @login_required
    def support_send_text():
        try:
            _require_ajax()
            body = request.get_json(silent=True) or {}
            conversation_id = _clean_id(body.get('conversation_id'), '会话 ID')
            text = str(body.get('text') or '').strip()
            if not text or len(text) > 4000:
                raise ExtensionApiError('SUPPORT_TEXT_INVALID', '消息不能为空且不能超过 4000 字', 400)
            data = _support_json(account_session, 'POST', '/api/v1/support/messages/send', {
                'device_id': str(cloud_identity.device_id or ''),
                'conversation_id': conversation_id,
                'text': text,
            })
            return _ok(data)
        except Exception as exc:
            return _error(exc)

    @login_required
    def support_send_image():
        try:
            _require_ajax()
            conversation_id = _clean_id(request.form.get('conversation_id'), '会话 ID')
            payload, mime, ext = _read_image(request.files.get('image'))
            data = _support_multipart(
                account_session, '/api/v1/support/images',
                {'device_id': str(cloud_identity.device_id or ''), 'conversation_id': conversation_id},
                'image', 'support-image' + ext, payload, mime, timeout=30)
            return _ok(data)
        except Exception as exc:
            return _error(exc)

    @login_required
    def support_diagnostics():
        try:
            _require_ajax()
            body = request.get_json(silent=True) or {}
            conversation_id = _clean_id(body.get('conversation_id'), '会话 ID')
            data = _support_json(account_session, 'POST', '/api/v1/support/diagnostics', {
                'device_id': str(cloud_identity.device_id or ''),
                'conversation_id': conversation_id,
                'diagnostics': _diagnostics(),
            })
            return _ok(data)
        except Exception as exc:
            return _error(exc)

    @login_required
    def support_status():
        try:
            path = '/api/v1/support/status?device_id=' + quote(str(cloud_identity.device_id or ''), safe='')
            return _ok(_support_json(account_session, 'GET', path))
        except Exception as exc:
            return _error(exc)

    @login_required
    def support_log_respond(request_id):
        try:
            _require_ajax()
            request_id = _clean_id(request_id, '日志请求 ID', 160)
            body = request.get_json(silent=True) or {}
            approved = body.get('approved') is True
            data = _support_json(
                account_session, 'POST',
                '/api/v1/support/log-requests/{}/respond'.format(quote(request_id, safe='')),
                {'device_id': str(cloud_identity.device_id or ''), 'approved': approved})
            return _ok(data)
        except Exception as exc:
            return _error(exc)

    @login_required
    def support_log_upload(request_id):
        try:
            _require_ajax()
            request_id = _clean_id(request_id, '日志请求 ID', 160)
            payload = _sanitized_debug_log()
            data = _support_multipart(
                account_session,
                '/api/v1/support/log-requests/{}/upload'.format(quote(request_id, safe='')),
                {'device_id': str(cloud_identity.device_id or '')},
                'log_file', 'easyprinter-fnos-debug.log', payload,
                'text/plain; charset=utf-8', timeout=30)
            return _ok(data)
        except Exception as exc:
            return _error(exc)

    @login_required
    def support_attachment(attachment_id):
        try:
            attachment_id = _clean_id(attachment_id, '附件 ID', 160)
            path = '/api/v1/support/attachments/{}?device_id={}'.format(
                quote(attachment_id, safe=''), quote(str(cloud_identity.device_id or ''), safe=''))
            try:
                response = _support_request(account_session, 'GET', path, timeout=15)
            except requests.RequestException as exc:
                raise ExtensionApiError('SUPPORT_ATTACHMENT_UNAVAILABLE', '客服图片读取失败', 503) from exc
            try:
                if response.status_code < 200 or response.status_code >= 300:
                    try:
                        account_session._decode(response)
                    except Exception as exc:
                        raise exc
                    raise ExtensionApiError('SUPPORT_ATTACHMENT_UNAVAILABLE', '客服图片读取失败', response.status_code)
                payload = response.content
                mime = str(response.headers.get('Content-Type') or '').split(';', 1)[0].strip().lower()
                if not payload or len(payload) > 5 * 1024 * 1024 or mime not in ('image/jpeg', 'image/png', 'image/webp', 'image/gif'):
                    raise ExtensionApiError('SUPPORT_ATTACHMENT_INVALID', '客服图片格式无效或文件过大', 400)
                return Response(payload, status=200, mimetype=mime,
                                headers={'Cache-Control': 'private, max-age=60', 'X-Content-Type-Options': 'nosniff'})
            finally:
                response.close()
        except Exception as exc:
            return _error(exc)

    app.add_url_rule('/api/cloud/account/devices', 'fnos_account_devices', account_devices, methods=['GET'])
    app.add_url_rule('/api/cloud/account/devices/<path:device_id>/settings', 'fnos_account_device_settings', account_device_settings, methods=['POST'])
    app.add_url_rule('/api/cloud/account/devices/<path:binding_id>/unbind', 'fnos_account_device_unbind', account_device_unbind, methods=['POST'])
    app.add_url_rule('/api/cloud/support/access', 'fnos_support_access', support_access, methods=['GET'])
    app.add_url_rule('/api/cloud/support/open', 'fnos_support_open', support_open, methods=['POST'])
    app.add_url_rule('/api/cloud/support/messages', 'fnos_support_messages', support_messages, methods=['GET'])
    app.add_url_rule('/api/cloud/support/messages/send', 'fnos_support_send_text', support_send_text, methods=['POST'])
    app.add_url_rule('/api/cloud/support/images', 'fnos_support_send_image', support_send_image, methods=['POST'])
    app.add_url_rule('/api/cloud/support/diagnostics', 'fnos_support_diagnostics', support_diagnostics, methods=['POST'])
    app.add_url_rule('/api/cloud/support/status', 'fnos_support_status', support_status, methods=['GET'])
    app.add_url_rule('/api/cloud/support/log-requests/<path:request_id>/respond', 'fnos_support_log_respond', support_log_respond, methods=['POST'])
    app.add_url_rule('/api/cloud/support/log-requests/<path:request_id>/upload', 'fnos_support_log_upload', support_log_upload, methods=['POST'])
    app.add_url_rule('/api/cloud/support/attachments/<path:attachment_id>', 'fnos_support_attachment', support_attachment, methods=['GET'])

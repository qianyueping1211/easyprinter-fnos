import json
import logging
import os
import shutil
import threading
import time
import uuid

import requests
from flask import jsonify, request
from werkzeug.utils import secure_filename

import cloud_identity
import config
import fnos_update_manager
from specialty_processor import SpecialtyProcessingError, specialty_processor

logger = logging.getLogger('easyprinter.fnos.production')

DATA_DIR = os.environ.get('DATA_DIR', '/data')
CLOUD_DIR = os.path.join(DATA_DIR, 'cloud')
NOTICE_CACHE = os.path.join(CLOUD_DIR, 'fnos_notifications.json')
NOTICE_STATE = os.path.join(CLOUD_DIR, 'fnos_notification_state.json')

_SPECIALTY_MODES = {
    'INVOICE_2UP': {'min': 2, 'max': 2, 'label': '发票上下拼接', 'source_type': 'INVOICE'},
    'ID_CARD': {'min': 2, 'max': 2, 'label': '身份证正反面', 'source_type': 'FILE'},
    'DRIVER_LICENSE': {'min': 2, 'max': 2, 'label': '驾驶证/行驶证', 'source_type': 'FILE'},
    'HOUSEHOLD_REGISTER': {'min': 2, 'max': 2, 'label': '户口簿正反面', 'source_type': 'FILE'},
    'COLLAGE': {'min': 2, 'max': 9, 'label': '多图拼接', 'source_type': 'PHOTO'},
}


def _atomic_json(path, payload):
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    tmp = path + '.tmp-' + uuid.uuid4().hex[:8]
    with open(tmp, 'w', encoding='utf-8') as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
        handle.flush()
        os.fsync(handle.fileno())
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def _read_json(path, default):
    try:
        with open(path, 'r', encoding='utf-8') as handle:
            value = json.load(handle)
        return value
    except Exception:
        return default


def _cloud_headers():
    headers = {
        'Accept': 'application/json',
        'User-Agent': 'EasyPrinter-fnOS-Production/' + str(os.environ.get('EASYPRINTER_VERSION', '1.6.9')),
        'X-EasyPrinter-Client-Token': cloud_identity.cloud_identity.client_token,
    }
    session_id = str(getattr(cloud_identity.cloud_identity, 'client_session_id', '') or '')
    if session_id:
        headers['X-EasyPrinter-Client-Session'] = session_id
    return headers


def _cloud_api_base(base_app):
    try:
        value = str(base_app.cloud_client.api_base or '').strip().rstrip('/')
        if value:
            return value
    except Exception:
        pass
    return str(os.environ.get('EASYPRINTER_CLOUD_API_URL', 'https://api.ccwl.net.cn')).rstrip('/')


def _cloud_json(base_app, method, path, params=None, payload=None, timeout=20):
    url = _cloud_api_base(base_app) + path
    kwargs = {
        'headers': _cloud_headers(),
        'timeout': timeout,
        'allow_redirects': False,
    }
    if params:
        kwargs['params'] = params
    if payload is not None:
        kwargs['json'] = payload
    response = requests.request(method, url, **kwargs)
    if response.status_code >= 400:
        try:
            body = response.json()
        except Exception:
            body = {}
        message = str(body.get('message') or body.get('msg') or 'HTTP {}'.format(response.status_code))
        code = str(body.get('error_code') or body.get('code') or 'CLOUD_REQUEST_FAILED')
        raise RuntimeError('{}: {}'.format(code, message))
    data = response.json()
    if isinstance(data, dict) and data.get('code') not in (None, 0, '0'):
        raise RuntimeError('{}: {}'.format(data.get('code'), data.get('msg') or data.get('message') or '云服务器请求失败'))
    if isinstance(data, dict) and isinstance(data.get('data'), dict):
        return data['data']
    return data if isinstance(data, dict) else {}


class NotificationService:
    def __init__(self, base_app):
        self.base_app = base_app
        self._lock = threading.RLock()
        self._started = False
        os.makedirs(CLOUD_DIR, mode=0o700, exist_ok=True)

    def _state(self):
        value = _read_json(NOTICE_STATE, {})
        return value if isinstance(value, dict) else {}

    def _cache(self):
        value = _read_json(NOTICE_CACHE, {})
        return value if isinstance(value, dict) else {}

    def refresh(self):
        version = str(os.environ.get('EASYPRINTER_VERSION', '1.6.9') or '1.6.9')
        params = {
            'device_id': cloud_identity.cloud_identity.device_id,
            'last_id': 0,
            'version': version,
        }
        try:
            data = _cloud_json(self.base_app, 'GET', '/api/v1/notifications', params=params, timeout=15)
            items = data.get('notifications') if isinstance(data, dict) else []
            if not isinstance(items, list):
                items = []
            cleaned = []
            seen = set()
            for item in items[:50]:
                if not isinstance(item, dict):
                    continue
                try:
                    notice_id = int(item.get('id') or 0)
                except Exception:
                    continue
                if notice_id <= 0 or notice_id in seen:
                    continue
                seen.add(notice_id)
                cleaned.append({
                    'id': notice_id,
                    'title': str(item.get('title') or 'EasyPrinter 通知')[:200],
                    'content': str(item.get('content') or '')[:10000],
                    'created_at': str(item.get('created_at') or '')[:80],
                })
            cleaned.sort(key=lambda row: row['id'], reverse=True)
            payload = {'notifications': cleaned, 'fetched_at': time.time(), 'error': ''}
            with self._lock:
                _atomic_json(NOTICE_CACHE, payload)
            return payload
        except Exception as exc:
            logger.warning('Cloud notification refresh failed: %s', exc)
            cached = self._cache()
            cached['error'] = str(exc)[:300]
            cached.setdefault('notifications', [])
            return cached

    def snapshot(self, refresh=False):
        with self._lock:
            cached = self._cache()
        fetched = float(cached.get('fetched_at') or 0)
        if refresh or time.time() - fetched > 600:
            cached = self.refresh()
        state = self._state()
        last_read = int(state.get('last_read_id') or 0)
        items = cached.get('notifications') if isinstance(cached.get('notifications'), list) else []
        unread = sum(1 for row in items if int(row.get('id') or 0) > last_read)
        return {
            'notifications': items,
            'unread_count': unread,
            'last_read_id': last_read,
            'fetched_at': cached.get('fetched_at', 0),
            'error': cached.get('error', ''),
        }

    def mark_read(self, notice_id=None):
        snapshot = self.snapshot(False)
        newest = max([int(row.get('id') or 0) for row in snapshot['notifications']] or [0])
        target = newest if notice_id is None else max(0, int(notice_id))
        state = self._state()
        state['last_read_id'] = max(int(state.get('last_read_id') or 0), target)
        state['updated_at'] = time.time()
        _atomic_json(NOTICE_STATE, state)
        return state['last_read_id']

    def start(self):
        if self._started:
            return
        self._started = True

        def loop():
            time.sleep(12)
            while True:
                try:
                    self.refresh()
                except Exception:
                    pass
                time.sleep(600)

        threading.Thread(target=loop, name='fnos-cloud-notifications', daemon=True).start()


def _font_reminder_required(base_app):
    try:
        return not bool(base_app.get_app_config().get('font_import_reminder_ack', False))
    except Exception:
        return True


def _ack_font_reminder(base_app):
    cfg = base_app.get_app_config()
    cfg['font_import_reminder_ack'] = True
    config.save_config(cfg)


def _save_specialty_sources(base_app, files, work_dir):
    source_paths = []
    names = []
    for index, uploaded in enumerate(files):
        original = str(uploaded.filename or '').strip()
        if not original or not base_app.allowed_file(original):
            raise SpecialtyProcessingError('UNSUPPORTED_FILE', '文件格式不支持：' + (original or '未命名文件'))
        ext = os.path.splitext(original)[1].lower()
        safe = secure_filename(original) or ('source-' + str(index + 1) + ext)
        if ext and not safe.lower().endswith(ext):
            safe += ext
        path = os.path.join(work_dir, '{:02d}-{}'.format(index + 1, safe))
        uploaded.save(path)
        if not os.path.isfile(path) or os.path.getsize(path) <= 0:
            raise SpecialtyProcessingError('UPLOAD_FAILED', '文件保存失败：' + original)
        source_paths.append(path)
        names.append(original)
    return source_paths, names


def _handle_specialty_upload(base_app):
    mode = str(request.form.get('print_mode') or '').strip().upper()
    spec = _SPECIALTY_MODES.get(mode)
    if not spec:
        return None
    files = request.files.getlist('files') or request.files.getlist('file')
    files = [item for item in files if item and item.filename]
    if len(files) < spec['min'] or len(files) > spec['max']:
        return jsonify({'success': False, 'message': '{}需要 {} 个文件'.format(
            spec['label'], spec['min'] if spec['min'] == spec['max'] else '{}–{}'.format(spec['min'], spec['max']))}), 400

    printer_name = str(request.form.get('printer') or '').strip() or base_app.cups_mgr.get_default_printer()
    printer = base_app.cups_mgr.get_printer(printer_name) if printer_name else None
    if not printer:
        return jsonify({'success': False, 'message': '所选打印机不存在或已离线'}), 400
    capabilities = base_app.cups_mgr.get_printer_capabilities(printer_name)
    supported_papers = capabilities.get('paper_sizes') or []
    if capabilities.get('known') and supported_papers and 'A4' not in supported_papers:
        return jsonify({'success': False, 'message': '{}固定生成 A4 版式，但当前打印机未声明支持 A4'.format(spec['label'])}), 400

    try:
        copies = max(1, min(99, int(request.form.get('copies', 1) or 1)))
    except Exception:
        return jsonify({'success': False, 'message': '打印份数无效'}), 400
    color_mode = str(request.form.get('color_mode') or 'color').strip().lower()
    if capabilities.get('known') and color_mode == 'color' and not capabilities.get('color'):
        color_mode = 'mono'
    duplex = str(request.form.get('duplex') or 'none').strip().lower()
    if capabilities.get('known') and duplex != 'none' and not capabilities.get('duplex'):
        duplex = 'none'

    work_dir = os.path.join(config.UPLOAD_DIR, '.specialty-' + uuid.uuid4().hex)
    os.makedirs(work_dir, mode=0o700, exist_ok=False)
    output_path = ''
    try:
        source_paths, names = _save_specialty_sources(base_app, files, work_dir)
        processing_options = {}
        if mode == 'INVOICE_2UP':
            processing_options['layout'] = 'TWO_PER_A4'
        elif mode == 'COLLAGE':
            processing_options['layout'] = 'FOUR_PER_PAGE'
        job = {
            'source_type': spec['source_type'],
            'print_mode': mode,
            'processing_options': processing_options,
            'source_files': [{'name': names[i], 'path': source_paths[i]} for i in range(len(source_paths))],
        }
        processed = specialty_processor.process(job, source_paths, work_dir)
        if not processed or not os.path.isfile(processed) or os.path.getsize(processed) <= 0:
            raise SpecialtyProcessingError('CONVERT_FAILED', '专项版式未生成可打印 PDF')
        output_name = '{}_{}.pdf'.format(uuid.uuid4().hex[:12], mode.lower())
        output_path = os.path.join(config.UPLOAD_DIR, output_name)
        shutil.copy2(processed, output_path)
        local_job_id = base_app.print_engine.submit_job(
            printer_name=printer_name,
            file_name='{}-{}.pdf'.format(spec['label'], int(time.time())),
            file_path=output_path,
            copies=copies,
            page_range='',
            paper_size='A4',
            orientation='portrait',
            duplex=duplex,
            color_mode=color_mode,
            scale_mode='actual',
            scale=100,
            margin='none',
            submitted_by='web-specialty',
            status='pending',
        )
        return jsonify({
            'success': True,
            'message': '{}已加入打印队列'.format(spec['label']),
            'job_id': local_job_id,
            'print_mode': mode,
        })
    except SpecialtyProcessingError as exc:
        if output_path and os.path.isfile(output_path):
            try:
                os.remove(output_path)
            except OSError:
                pass
        return jsonify({'success': False, 'error_code': exc.code, 'message': str(exc)}), 400
    except Exception as exc:
        logger.exception('Local specialty print failed mode=%s', mode)
        if output_path and os.path.isfile(output_path):
            try:
                os.remove(output_path)
            except OSError:
                pass
        return jsonify({'success': False, 'error_code': 'SPECIALTY_PRINT_FAILED', 'message': '专项打印处理失败：' + str(exc)[:220]}), 500
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


def apply_production_polish(flask_app, base_app):
    """Attach production UI/runtime features without rewriting legacy app.py."""
    notification_service = NotificationService(base_app)

    original_upload = flask_app.view_functions.get('upload_page')
    if original_upload and not getattr(original_upload, '_easyprinter_polish_wrapped', False):
        def upload_wrapper(*args, **kwargs):
            if request.method == 'POST':
                specialty = _handle_specialty_upload(base_app)
                if specialty is not None:
                    return specialty
            return original_upload(*args, **kwargs)
        upload_wrapper.__name__ = getattr(original_upload, '__name__', 'upload_page')
        upload_wrapper._easyprinter_polish_wrapped = True
        flask_app.view_functions['upload_page'] = upload_wrapper

    @flask_app.route('/api/system/polish/status', methods=['GET'])
    def fnos_polish_status():
        latest = {}
        update_error = ''
        manager = getattr(fnos_update_manager, 'update_manager', None)
        if manager is not None:
            try:
                latest = manager.check(force=request.args.get('refresh') in ('1', 'true', 'yes'))
            except Exception as exc:
                update_error = str(exc)[:300]
        notices = notification_service.snapshot(refresh=request.args.get('refresh') in ('1', 'true', 'yes'))
        update_available = bool(latest.get('docker_update_available') or latest.get('hotfix_update_available')) if isinstance(latest, dict) else False
        return jsonify({
            'success': True,
            'data': {
                'font_reminder_required': _font_reminder_required(base_app),
                'notifications': notices,
                'update': latest if isinstance(latest, dict) else {},
                'update_available': update_available,
                'update_error': update_error,
            },
        })

    @flask_app.route('/api/system/font-reminder/ack', methods=['POST'])
    def fnos_font_reminder_ack():
        _ack_font_reminder(base_app)
        return jsonify({'success': True, 'data': {'acknowledged': True}})

    @flask_app.route('/api/system/notifications/read', methods=['POST'])
    def fnos_notifications_read():
        body = request.get_json(silent=True) or {}
        value = body.get('id')
        try:
            last_read = notification_service.mark_read(None if value in (None, '') else int(value))
        except Exception:
            return jsonify({'success': False, 'message': '通知已读状态保存失败'}), 400
        return jsonify({'success': True, 'data': {'last_read_id': last_read}})

    @flask_app.route('/api/cloud/device-settings', methods=['GET', 'POST'])
    def fnos_cloud_device_settings():
        device_id = cloud_identity.cloud_identity.device_id
        try:
            if request.method == 'GET':
                data = _cloud_json(base_app, 'GET', '/api/v1/client/device-settings', params={'device_id': device_id})
            else:
                body = request.get_json(silent=True) or {}
                password = str(body.get('access_password') or '')
                data = _cloud_json(base_app, 'POST', '/api/v1/client/device-settings', payload={
                    'device_id': device_id,
                    'access_password': password,
                })
            return jsonify({'success': True, 'data': data})
        except Exception as exc:
            logger.warning('Cloud device settings failed: %s', exc)
            return jsonify({'success': False, 'message': str(exc)[:300]}), 502

    @flask_app.after_request
    def inject_production_script(response):
        try:
            content_type = str(response.headers.get('Content-Type') or '').lower()
            if response.status_code == 200 and 'text/html' in content_type and not response.direct_passthrough:
                body = response.get_data(as_text=True)
                marker = '</body>'
                if marker in body and 'fnos_production_polish.js' not in body:
                    script = '<script src="/static/js/fnos_production_polish.js?v={}"></script>'.format(
                        str(os.environ.get('EASYPRINTER_VERSION', '1.6.9')))
                    response.set_data(body.replace(marker, script + marker, 1))
                    response.headers['Content-Length'] = str(len(response.get_data()))
        except Exception as exc:
            logger.debug('Production script injection skipped: %s', exc)
        return response

    notification_service.start()
    logger.info('fnOS production polish enabled: specialty local print, cloud settings, notices and update reminders')
    return notification_service

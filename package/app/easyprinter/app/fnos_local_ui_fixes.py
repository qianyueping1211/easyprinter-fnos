import json
import logging
import os
import shutil
import time
import uuid
from urllib.parse import urljoin, urlparse

import requests
from flask import Response, jsonify, request, url_for
from werkzeug.utils import secure_filename

import config
from specialty_processor import SpecialtyProcessingError, specialty_processor

logger = logging.getLogger('easyprinter.fnos.local-ui')
_applied = False

_SPECIALTY_MODES = {
    'INVOICE_2UP': {'min': 2, 'max': 2, 'label': '发票上下拼接', 'source_type': 'INVOICE'},
    'ID_CARD': {'min': 2, 'max': 2, 'label': '身份证正反面', 'source_type': 'FILE'},
    'DRIVER_LICENSE': {'min': 2, 'max': 2, 'label': '驾驶证 / 行驶证正反面', 'source_type': 'FILE'},
    'HOUSEHOLD_REGISTER': {'min': 2, 'max': 2, 'label': '户口簿正反面', 'source_type': 'FILE'},
    'COLLAGE': {'min': 2, 'max': 9, 'label': '多图拼接', 'source_type': 'PHOTO'},
}
_SPECIALTY_EXTENSIONS = {'.pdf', '.jpg', '.jpeg', '.png', '.bmp', '.tif', '.tiff', '.webp'}
_PRODUCT_IMAGE_HOSTS = ('pddpic.com', 'yangkeduo.com', 'pinduoduo.com')
_MAX_PRODUCT_IMAGE_BYTES = 8 * 1024 * 1024


def _specialty_mode():
    return str(request.form.get('print_mode') or '').strip().upper()


def _specialty_files():
    files = request.files.getlist('files') or request.files.getlist('file')
    return [item for item in files if item and item.filename]


def _validate_specialty_count(mode, files):
    spec = _SPECIALTY_MODES.get(mode)
    if not spec:
        raise SpecialtyProcessingError('PROCESSOR_UNAVAILABLE', '不支持的专项打印模式')
    if len(files) < spec['min'] or len(files) > spec['max']:
        expected = str(spec['min']) if spec['min'] == spec['max'] else '{}–{}'.format(spec['min'], spec['max'])
        raise SpecialtyProcessingError('INVALID_FILE_COUNT', '{}需要 {} 个文件'.format(spec['label'], expected))
    return spec


def _validate_a4_printer(base_app, printer_name, label):
    printer = base_app.cups_mgr.get_printer(printer_name) if printer_name else None
    if not printer:
        raise SpecialtyProcessingError('PRINTER_OFFLINE', '所选打印机不存在或已离线')
    capabilities = base_app.cups_mgr.get_printer_capabilities(printer_name)
    supported = capabilities.get('paper_sizes') or []
    if capabilities.get('known') and supported and 'A4' not in supported:
        raise SpecialtyProcessingError('PAPER_UNSUPPORTED', '{}固定生成 A4 版式，但当前打印机未声明支持 A4'.format(label))
    return capabilities


def _save_specialty_sources(base_app, files, work_dir):
    source_paths = []
    source_names = []
    for index, uploaded in enumerate(files):
        original = str(uploaded.filename or '').strip()
        ext = os.path.splitext(original)[1].lower()
        if not original or ext not in _SPECIALTY_EXTENSIONS or not base_app.allowed_file(original):
            raise SpecialtyProcessingError('UNSUPPORTED_FILE', '专项打印不支持该文件格式：' + (original or '未命名文件'))
        safe = secure_filename(original) or ('source-{}{}'.format(index + 1, ext))
        if ext and not safe.lower().endswith(ext):
            safe += ext
        path = os.path.join(work_dir, '{:02d}-{}'.format(index + 1, safe))
        uploaded.save(path)
        if not os.path.isfile(path) or os.path.getsize(path) <= 0:
            raise SpecialtyProcessingError('UPLOAD_FAILED', '文件保存失败：' + original)
        source_paths.append(path)
        source_names.append(original)
    return source_paths, source_names


def _specialty_job(mode, spec, source_paths, source_names):
    options = {}
    if mode == 'INVOICE_2UP':
        options['layout'] = 'TWO_PER_A4'
    elif mode == 'COLLAGE':
        options['layout'] = 'FOUR_PER_PAGE'
    elif mode in ('ID_CARD', 'DRIVER_LICENSE', 'HOUSEHOLD_REGISTER'):
        options['certificateType'] = mode
    return {
        'source_type': spec['source_type'],
        'print_mode': mode,
        'processing_options': options,
        'source_files': [
            {'name': source_names[index], 'path': source_paths[index]}
            for index in range(len(source_paths))
        ],
    }


def _handle_specialty_preview(base_app):
    mode = _specialty_mode()
    files = _specialty_files()
    try:
        spec = _validate_specialty_count(mode, files)
        printer_name = str(request.form.get('printer') or '').strip() or base_app.cups_mgr.get_default_printer()
        _validate_a4_printer(base_app, printer_name, spec['label'])
        try:
            base_app._cleanup_preview_cache()
        except Exception:
            pass

        token = uuid.uuid4().hex
        work_dir = os.path.join(config.PREVIEW_DIR, token)
        os.makedirs(work_dir, mode=0o700, exist_ok=False)
        try:
            source_paths, source_names = _save_specialty_sources(base_app, files, work_dir)
            job = _specialty_job(mode, spec, source_paths, source_names)
            processed = specialty_processor.process(job, source_paths, work_dir)
            if not processed or not os.path.isfile(processed) or os.path.getsize(processed) <= 0:
                raise SpecialtyProcessingError('CONVERT_FAILED', '专项版式未生成可打印 PDF')

            preview_path = os.path.join(work_dir, 'preview.pdf')
            if os.path.abspath(processed) != os.path.abspath(preview_path):
                shutil.copy2(processed, preview_path)
            pages = max(1, int(base_app.print_engine._pdf_page_count(preview_path) or 1))
            page_w, page_h, detected_orientation = base_app._pdf_page_geometry(preview_path, 1)
            meta = {
                'token': token,
                'source_name': '{}-{}个文件.pdf'.format(spec['label'], len(source_names)),
                'source_names': source_names,
                'source_ext': '.pdf',
                'created_at': time.time(),
                'page_count': pages,
                'paper_size': 'A4',
                'requested_orientation': 'portrait',
                'detected_orientation': detected_orientation or 'portrait',
                'page_width_pt': page_w,
                'page_height_pt': page_h,
                'image_paper_preview': False,
                'specialty': True,
                'print_mode': mode,
                'specialty_label': spec['label'],
            }
            with open(os.path.join(work_dir, 'meta.json'), 'w', encoding='utf-8') as handle:
                json.dump(meta, handle, ensure_ascii=False)
            warm_meta = dict(meta)
            warm_meta['pdf_path'] = preview_path
            warm_meta['workspace'] = work_dir
            base_app._preview_page_image(warm_meta, 1)
            return jsonify({
                'success': True,
                'preview_token': token,
                'file_name': meta['source_name'],
                'page_count': pages,
                'paper_size': 'A4',
                'detected_orientation': meta['detected_orientation'],
                'specialty': True,
                'print_mode': mode,
                'preview_url': url_for('preview_pdf', token=token),
                'preview_page_url': url_for('preview_page_png', token=token, page=1),
                'preview_page_template': url_for('preview_page_png', token=token, page=999999).replace('999999', '{page}'),
                'message': '{}预览已生成'.format(spec['label']),
            })
        except Exception:
            shutil.rmtree(work_dir, ignore_errors=True)
            raise
    except SpecialtyProcessingError as exc:
        return jsonify({'success': False, 'error_code': exc.code, 'message': str(exc)}), 400
    except Exception as exc:
        logger.exception('Specialty preview failed mode=%s', mode)
        return jsonify({'success': False, 'error_code': 'SPECIALTY_PREVIEW_FAILED',
                        'message': '专项打印预览生成失败：' + str(exc)[:220]}), 500


def _handle_specialty_preview_print(base_app):
    mode = _specialty_mode()
    spec = _SPECIALTY_MODES.get(mode)
    preview_token = str(request.form.get('preview_token') or '').strip().lower()
    if not spec or not preview_token:
        return None
    preview_meta = base_app._read_preview_meta(preview_token)
    if not preview_meta:
        return jsonify({'success': False, 'message': '打印预览已失效，请重新选择文件并生成预览'}), 400
    if not preview_meta.get('specialty') or str(preview_meta.get('print_mode') or '').upper() != mode:
        return jsonify({'success': False, 'message': '预览与当前打印模式不一致，请重新生成预览'}), 409

    printer_name = str(request.form.get('printer') or '').strip() or base_app.cups_mgr.get_default_printer()
    try:
        capabilities = _validate_a4_printer(base_app, printer_name, spec['label'])
        copies = max(1, min(99, int(request.form.get('copies', 1) or 1)))
        color_mode = str(request.form.get('color_mode') or 'color').strip().lower()
        if capabilities.get('known') and color_mode == 'color' and not capabilities.get('color'):
            color_mode = 'mono'
        duplex = str(request.form.get('duplex') or 'none').strip().lower()
        if capabilities.get('known') and duplex != 'none' and not capabilities.get('duplex'):
            duplex = 'none'

        output_name = '{}_{}_preview.pdf'.format(uuid.uuid4().hex[:12], mode.lower())
        output_path = os.path.join(config.UPLOAD_DIR, output_name)
        os.makedirs(config.UPLOAD_DIR, exist_ok=True)
        shutil.copy2(preview_meta['pdf_path'], output_path)
        try:
            local_job_id = base_app.print_engine.submit_job(
                printer_name=printer_name,
                file_name='{}-预览.pdf'.format(spec['label']),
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
        except Exception:
            try:
                os.remove(output_path)
            except OSError:
                pass
            raise
        shutil.rmtree(preview_meta.get('workspace', ''), ignore_errors=True)
        return jsonify({
            'success': True,
            'message': '已提交预览中的同一份专项 PDF',
            'job_id': local_job_id,
            'printer': printer_name,
            'print_mode': mode,
            'preview_reused': True,
            'queue_url': url_for('queue_page'),
        })
    except SpecialtyProcessingError as exc:
        return jsonify({'success': False, 'error_code': exc.code, 'message': str(exc)}), 400
    except Exception as exc:
        logger.exception('Specialty preview print failed mode=%s', mode)
        return jsonify({'success': False, 'error_code': 'SPECIALTY_PRINT_FAILED',
                        'message': '专项打印提交失败：' + str(exc)[:220]}), 500


def _allowed_product_image_url(value):
    text = str(value or '').strip()
    if not text or len(text) > 4096:
        return False
    try:
        parsed = urlparse(text)
        if parsed.scheme.lower() not in ('http', 'https') or not parsed.hostname:
            return False
        if parsed.username or parsed.password:
            return False
        if parsed.port not in (None, 80, 443):
            return False
        host = parsed.hostname.lower().rstrip('.')
        return any(host == suffix or host.endswith('.' + suffix) for suffix in _PRODUCT_IMAGE_HOSTS)
    except Exception:
        return False


def _proxy_product_image():
    current = str(request.args.get('url') or '').strip()
    if not _allowed_product_image_url(current):
        return ('商品图片地址不受信任', 400, {'Content-Type': 'text/plain; charset=utf-8'})
    headers = {
        'User-Agent': 'Mozilla/5.0 (EasyPrinter fnOS product image proxy)',
        'Accept': 'image/avif,image/webp,image/apng,image/svg+xml,image/*,*/*;q=0.8',
        'Referer': 'https://mobile.yangkeduo.com/',
    }
    response = None
    try:
        for _ in range(4):
            response = requests.get(current, headers=headers, timeout=(5, 12), stream=True, allow_redirects=False)
            if response.status_code in (301, 302, 303, 307, 308):
                location = str(response.headers.get('Location') or '').strip()
                response.close()
                current = urljoin(current, location)
                if not _allowed_product_image_url(current):
                    return ('商品图片重定向被拒绝', 403, {'Content-Type': 'text/plain; charset=utf-8'})
                continue
            break
        if response is None or response.status_code != 200:
            status = response.status_code if response is not None else 502
            if response is not None:
                response.close()
            return ('商品图片获取失败', 502 if status >= 500 else 404,
                    {'Content-Type': 'text/plain; charset=utf-8'})
        content_type = str(response.headers.get('Content-Type') or '').split(';', 1)[0].strip().lower()
        if not content_type.startswith('image/'):
            response.close()
            return ('商品图片格式无效', 415, {'Content-Type': 'text/plain; charset=utf-8'})
        declared = int(response.headers.get('Content-Length') or 0)
        if declared > _MAX_PRODUCT_IMAGE_BYTES:
            response.close()
            return ('商品图片过大', 413, {'Content-Type': 'text/plain; charset=utf-8'})
        chunks = []
        size = 0
        for chunk in response.iter_content(chunk_size=64 * 1024):
            if not chunk:
                continue
            size += len(chunk)
            if size > _MAX_PRODUCT_IMAGE_BYTES:
                response.close()
                return ('商品图片过大', 413, {'Content-Type': 'text/plain; charset=utf-8'})
            chunks.append(chunk)
        response.close()
        result = Response(b''.join(chunks), status=200, mimetype=content_type)
        result.headers['Cache-Control'] = 'private, max-age=21600'
        result.headers['X-Content-Type-Options'] = 'nosniff'
        return result
    except Exception as exc:
        if response is not None:
            try:
                response.close()
            except Exception:
                pass
        logger.warning('Consumable image proxy failed: %s', exc)
        return ('商品图片暂时无法获取', 502, {'Content-Type': 'text/plain; charset=utf-8'})


def _inject_ui_fix(response, base_app):
    ctype = str(response.headers.get('Content-Type') or '').lower()
    if request.method != 'GET' or 'text/html' not in ctype:
        return response
    try:
        html = response.get_data(as_text=True)
    except Exception:
        return response
    if '</body>' not in html or 'fnos_local_ui_fix.js' in html:
        return response
    defaults_script = ''
    if request.path == '/upload':
        try:
            cfg = base_app.get_app_config()
            defaults = {
                'paper_size': str(cfg.get('default_paper_size') or 'A4'),
                'orientation': str(cfg.get('default_orientation') or 'portrait'),
                'color_mode': str(cfg.get('default_color_mode') or 'color'),
                'duplex': str(cfg.get('default_duplex') or 'none'),
                'copies': max(1, min(99, int(cfg.get('default_copies') or 1))),
            }
            encoded = json.dumps(defaults, ensure_ascii=False).replace('<', '\\u003c')
            defaults_script = '<script id="ep-local-print-defaults">window.EP_PRINT_DEFAULTS={};</script>'.format(encoded)
        except Exception:
            defaults_script = ''
    version = str(os.environ.get('EASYPRINTER_VERSION', '1.6.9') or '1.6.9')
    script = '{}<script id="ep-local-ui-fix" src="/static/js/fnos_local_ui_fix.js?v={}"></script>'.format(
        defaults_script, version.replace('"', ''))
    response.set_data(html.replace('</body>', script + '</body>', 1).encode('utf-8'))
    response.content_length = len(response.get_data())
    return response


def apply_local_ui_fixes(flask_app, base_app):
    global _applied
    if _applied:
        return

    original_preview = flask_app.view_functions.get('api_preview')
    if original_preview and not getattr(original_preview, '_easyprinter_specialty_preview_wrapped', False):
        def preview_wrapper(*args, **kwargs):
            if request.method == 'POST' and _specialty_mode() in _SPECIALTY_MODES:
                return _handle_specialty_preview(base_app)
            return original_preview(*args, **kwargs)
        preview_wrapper.__name__ = getattr(original_preview, '__name__', 'api_preview')
        preview_wrapper._easyprinter_specialty_preview_wrapped = True
        flask_app.view_functions['api_preview'] = preview_wrapper

    current_upload = flask_app.view_functions.get('upload_page')
    if current_upload and not getattr(current_upload, '_easyprinter_preview_print_wrapped', False):
        def upload_wrapper(*args, **kwargs):
            if request.method == 'POST' and _specialty_mode() in _SPECIALTY_MODES and request.form.get('preview_token'):
                handled = _handle_specialty_preview_print(base_app)
                if handled is not None:
                    return handled
            return current_upload(*args, **kwargs)
        upload_wrapper.__name__ = getattr(current_upload, '__name__', 'upload_page')
        upload_wrapper._easyprinter_preview_print_wrapped = True
        flask_app.view_functions['upload_page'] = upload_wrapper

    if 'ep_consumable_image_proxy' not in flask_app.view_functions:
        flask_app.add_url_rule('/api/consumables/image', 'ep_consumable_image_proxy', _proxy_product_image, methods=['GET'])

    @flask_app.after_request
    def _ep_local_ui_after_request(response):
        return _inject_ui_fix(response, base_app)

    _applied = True
    logger.info('fnOS local UI fixes enabled: unified specialty preview + safe product images + layout polish')

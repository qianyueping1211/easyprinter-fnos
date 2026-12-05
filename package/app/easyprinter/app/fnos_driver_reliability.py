"""HTTP/UI integration for reliable vendor-driver verification."""
import os
import tempfile
from urllib.parse import unquote

from flask import jsonify, request
from werkzeug.utils import secure_filename

import driver_installer
from driver_validation import DriverValidationError

_PATCHED = False
UPLOAD_LIMIT = 50 * 1024 * 1024
ALLOWED_SUFFIXES = (
    '.ppd', '.ppd.gz', '.deb', '.tar', '.tar.gz', '.tgz',
    '.tar.bz2', '.tbz2', '.tar.xz', '.txz', '.zip',
)


def _allowed(filename):
    low = str(filename or '').lower()
    return any(low.endswith(suffix) for suffix in ALLOWED_SUFFIXES)


def _font_path():
    candidates = [
        '/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc',
        '/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.otf',
        '/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc',
        '/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf',
    ]
    for path in candidates:
        if os.path.isfile(path):
            return path
    return ''


def _make_verification_pdf(path, printer_name):
    """Create one deterministic A4 PDF containing CJK/Latin text and geometry."""
    from PIL import Image, ImageDraw, ImageFont

    image = Image.new('RGB', (1240, 1754), 'white')
    draw = ImageDraw.Draw(image)
    font_path = _font_path()
    try:
        title = ImageFont.truetype(font_path, 54) if font_path else ImageFont.load_default()
        body = ImageFont.truetype(font_path, 34) if font_path else ImageFont.load_default()
    except Exception:
        title = body = ImageFont.load_default()

    draw.text((100, 110), 'EasyPrinter 真实打印验证', fill='black', font=title)
    draw.text((100, 210), 'EasyPrinter Real Print Verification', fill='black', font=body)
    draw.text((100, 285), '中文：驱动、过滤器、后端与实际 PDF 打印链验证', fill='black', font=body)
    draw.text((100, 360), 'Printer: ' + str(printer_name or ''), fill='black', font=body)
    draw.rectangle((100, 500, 1140, 1120), outline='black', width=6)
    draw.line((150, 1050, 1090, 570), fill='black', width=5)
    draw.line((150, 570, 1090, 1050), fill='black', width=5)
    draw.ellipse((470, 690, 770, 990), outline='black', width=6)
    draw.text((100, 1240), 'Black text / simple graphics / A4 / one page', fill='black', font=body)
    image.save(path, 'PDF', resolution=150.0)


def _binding_or_error(printer_name):
    manifest = driver_installer.bundle_for_printer(printer_name)
    if not manifest:
        return None, ({
            'success': False,
            'error_code': 'DRIVER_BUNDLE_BINDING_REQUIRED',
            'message': '当前打印队列没有唯一的已验证 driver bundle 绑定，请重新选择并绑定驱动后再验证。',
        }, 409)
    return manifest, None


def apply_driver_reliability(app, base_app):
    global _PATCHED
    if _PATCHED:
        return

    @base_app.login_required
    def strict_driver_upload():
        if 'driver_file' not in request.files:
            return jsonify({'success': False, 'error_code': 'DRIVER_PACKAGE_INVALID',
                            'message': '请选择要上传的驱动文件'}), 400
        storage = request.files['driver_file']
        original = storage.filename or ''
        if not original:
            return jsonify({'success': False, 'error_code': 'DRIVER_PACKAGE_INVALID',
                            'message': '未选择文件'}), 400
        if not _allowed(original):
            return jsonify({
                'success': False,
                'error_code': 'DRIVER_FORMAT_UNSUPPORTED',
                'message': '当前仅支持 DEB、PPD/PPD.GZ 和安全 ZIP/TAR 驱动容器包；RPM 与普通 SH 不执行。',
            }), 400
        if request.content_length and request.content_length > UPLOAD_LIMIT:
            return jsonify({'success': False, 'error_code': 'DRIVER_PACKAGE_INVALID',
                            'message': '驱动文件不能超过 50MB'}), 413

        temp_dir = tempfile.mkdtemp(prefix='easyprinter-driver-upload-')
        try:
            safe = secure_filename(original) or 'vendor-driver'
            path = os.path.join(temp_dir, safe)
            storage.save(path)
            if os.path.getsize(path) > UPLOAD_LIMIT:
                return jsonify({'success': False, 'error_code': 'DRIVER_PACKAGE_INVALID',
                                'message': '驱动文件不能超过 50MB'}), 413
            result = driver_installer.install_driver_file(path, original_filename=original)
            try:
                # A successful or failed DEB import may change lpinfo -m. Refresh
                # either way; the review-blocker quarantine filter prevents failed
                # package-owned models from re-entering candidates.
                base_app.cups_mgr._refresh_ppd_cache()
            except Exception:
                pass
            if result.get('success'):
                return jsonify(result), 200
            code = result.get('error_code') or ''
            status = 409 if code in (
                'DRIVER_INSTALL_BUSY', 'DRIVER_DEPENDENCY_FAILED',
                'DRIVER_CUPS_NOT_READY', 'DRIVER_NOT_DISCOVERABLE',
                'DRIVER_INSTALL_CONFLICT',
            ) else 400
            return jsonify(result), status
        finally:
            import shutil
            shutil.rmtree(temp_dir, ignore_errors=True)

    app.view_functions['api_upload_driver'] = strict_driver_upload

    original_quick_add = app.view_functions.get('api_quick_add_printer')
    if original_quick_add:
        def quick_add_with_verification_state(*args, **kwargs):
            response = app.make_response(original_quick_add(*args, **kwargs))
            if response.is_json:
                data = response.get_json(silent=True)
                if isinstance(data, dict) and data.get('success'):
                    data['verified'] = False
                    data['print_verified'] = False
                    data['driver_validation_state'] = 'BOUND'
                    response.set_data(app.json.dumps(data, ensure_ascii=False))
                    response.mimetype = 'application/json'
            return response
        app.view_functions['api_quick_add_printer'] = quick_add_with_verification_state

    @base_app.login_required
    def driver_print_verify(name):
        printer_name = unquote(name).strip()
        if not printer_name or not base_app.cups_mgr.get_printer(printer_name):
            return jsonify({'success': False, 'error_code': 'PRINTER_OFFLINE',
                            'message': '打印机不存在或当前不可用'}), 404
        manifest, binding_error = _binding_or_error(printer_name)
        if binding_error:
            payload, status = binding_error
            return jsonify(payload), status
        bundle_id = manifest.get('bundle_id', '')

        fd, pdf_path = tempfile.mkstemp(prefix='easyprinter-driver-verify-', suffix='.pdf')
        os.close(fd)
        try:
            _make_verification_pdf(pdf_path, printer_name)
            result = base_app.print_engine.execute_file_job(
                printer_name=printer_name,
                file_name='EasyPrinter_Driver_Verification.pdf',
                file_path=pdf_path,
                options={
                    'copies': 1,
                    'paper_size': 'A4',
                    'orientation': 'portrait',
                    'duplex': 'none',
                    'color_mode': 'mono',
                    'page_range': '',
                    'scale_mode': 'actual',
                    'scale': 100,
                    'margin': 'normal',
                },
                submitted_by='driver_verify',
            )
            cups_completed = driver_installer.print_result_is_verified(result)
            details = {
                'bundle_id': bundle_id,
                'printer_name': printer_name,
                'cups_job_id': int(result.get('cups_job_id') or 0),
                'cups_state': result.get('cups_state', ''),
                'error_code': result.get('error_code', ''),
                'message': result.get('message', ''),
            }
            if cups_completed:
                pending = driver_installer.start_physical_confirmation(
                    printer_name, bundle_id, details['cups_job_id'], details=details)
                return jsonify({
                    'success': True,
                    'state': 'PENDING_PHYSICAL_CONFIRMATION',
                    'confirmation_required': True,
                    'message': 'CUPS 已完成任务，但尚未证明纸张内容正确。请检查实际验证页的中文、英文、黑色文字和图形，确认无空白/乱码/缺页/额外页后再确认。',
                    'cups_job_id': details['cups_job_id'],
                    'driver_bundle_id': (pending or {}).get('bundle_id', bundle_id),
                })

            failed = driver_installer.mark_print_verification(
                printer_name, False, details=details)
            return jsonify({
                'success': False,
                'state': 'BOUND' if failed else '',
                'error_code': 'DRIVER_PRINT_VERIFY_FAILED',
                'message': '真实打印链未达到 CUPS terminal state=completed，物理确认阶段未开放。',
                'cups_state': result.get('cups_state', ''),
                'details': details,
                'driver_bundle_id': bundle_id,
            }), 409
        except Exception as exc:
            details = {'bundle_id': bundle_id, 'printer_name': printer_name, 'message': str(exc)}
            try:
                driver_installer.mark_print_verification(printer_name, False, details=details)
            except Exception:
                pass
            base_app.logger.exception('Driver real-print verification failed')
            return jsonify({
                'success': False,
                'state': 'BOUND',
                'error_code': getattr(exc, 'code', 'DRIVER_PRINT_VERIFY_FAILED'),
                'message': '真实打印验证失败：' + str(exc)[:300],
                'driver_bundle_id': bundle_id,
            }), 500
        finally:
            try:
                os.remove(pdf_path)
            except OSError:
                pass

    @base_app.login_required
    def driver_print_confirm(name):
        printer_name = unquote(name).strip()
        if not printer_name or not base_app.cups_mgr.get_printer(printer_name):
            return jsonify({'success': False, 'error_code': 'PRINTER_OFFLINE',
                            'message': '打印机不存在或当前不可用'}), 404
        payload = request.get_json(silent=True) or {}
        if not isinstance(payload.get('correct'), bool):
            return jsonify({'success': False, 'error_code': 'DRIVER_PHYSICAL_CONFIRMATION_REQUIRED',
                            'message': '必须明确确认验证页“打印正确”或“打印有问题”。'}), 400
        bundle_id = str(payload.get('bundle_id') or '').strip()
        try:
            cups_job_id = int(payload.get('cups_job_id') or 0)
        except Exception:
            cups_job_id = 0
        if not bundle_id or cups_job_id <= 0:
            return jsonify({'success': False, 'error_code': 'DRIVER_PHYSICAL_CONFIRMATION_STALE',
                            'message': '缺少 bundle_id 或 cups_job_id，请重新执行真实打印验证。'}), 409
        try:
            manifest = driver_installer.confirm_physical_verification(
                printer_name, bundle_id, cups_job_id, payload['correct'],
                details={'user_note': str(payload.get('note') or '')[:300]})
        except DriverValidationError as exc:
            return jsonify({'success': False, 'error_code': exc.code, 'message': str(exc)}), 409
        if payload['correct']:
            bundle_verified = manifest.get('validation_state') == 'PRINT_VERIFIED'
            return jsonify({
                'success': True,
                'queue_print_verified': True,
                'bundle_print_verified': bundle_verified,
                'state': manifest.get('validation_state', 'BOUND'),
                'message': (
                    '已确认实际验证页输出正确；该 bundle 当前所有绑定队列均已完成两阶段验证。'
                    if bundle_verified else
                    '当前打印队列的实际验证页已确认正确；同一 driver bundle 仍有其他绑定队列待完成物理确认，因此 bundle 保持 BOUND。'
                ),
                'driver_bundle_id': manifest.get('bundle_id', ''),
                'cups_job_id': cups_job_id,
            })
        return jsonify({
            'success': False,
            'queue_print_verified': False,
            'bundle_print_verified': False,
            'state': manifest.get('validation_state', 'BOUND'),
            'error_code': 'DRIVER_PHYSICAL_OUTPUT_FAILED',
            'message': '已记录验证页物理输出异常；驱动保持 BOUND，不能标记 PRINT_VERIFIED。',
            'driver_bundle_id': manifest.get('bundle_id', ''),
            'cups_job_id': cups_job_id,
        }), 409

    app.add_url_rule(
        '/api/printers/<path:name>/driver-verify',
        endpoint='api_driver_print_verify',
        view_func=driver_print_verify,
        methods=['POST'],
    )
    app.add_url_rule(
        '/api/printers/<path:name>/driver-verify/confirm',
        endpoint='api_driver_print_confirm',
        view_func=driver_print_confirm,
        methods=['POST'],
    )

    _PATCHED = True

"""User-facing connection/download guidance and release-safe account extensions.

The guide is generated from the appliance's current LAN address and real CUPS
queue names so users do not have to copy example URLs that may be wrong for
their NAS. Protocol paths intentionally match CUPS/AirPrint and the released
Virtual Client V2 implementation.

This module is already part of the ordinary hotfix application chain.  It also
registers optional account/support routes here rather than changing the
protected runtime bootstrap, so customer-support and account UI additions stay
inside the normal business-code hotfix boundary.
"""

import os
from urllib.parse import quote

from flask import jsonify, redirect, request, url_for


DEFAULT_OFFICIAL_WEBSITE = 'https://www.ccwl.net.cn'
DEFAULT_VIRTUAL_CLIENT_URL = (
    'https://www.ccwl.net.cn/download/EasyPrinterVirtualClientSetup.exe'
)
_DEVICE_ALIAS_PATH = os.path.join('/data/cloud', 'device_alias.txt')


def _clean_https_url(value, fallback):
    text = str(value or '').strip()
    return text if text.lower().startswith('https://') else fallback


def _wrap_device_name_with_saved_alias(account_session):
    if getattr(account_session, '_easyprinter_alias_wrapped', False):
        return
    original = account_session._device_name

    def device_name_with_alias():
        # A deployment-supplied name remains authoritative. Otherwise read the
        # account-center alias on every use so a rename takes effect immediately
        # and survives both service and container restarts.
        configured = str(os.environ.get('EASYPRINTER_DEVICE_NAME', '') or '').strip()
        if configured:
            return configured[:100]
        try:
            with open(_DEVICE_ALIAS_PATH, 'r', encoding='utf-8') as handle:
                alias = handle.read().strip()[:100]
            if alias:
                return alias
        except OSError:
            pass
        return original()

    account_session._device_name = device_name_with_alias
    account_session._easyprinter_alias_wrapped = True


def _register_account_extensions(app):
    # cloud_account_app has already been imported by runtime_entry before this
    # hook runs. Importing it here therefore reuses the established account
    # session (including the serialized rotating-refresh-token lock) instead of
    # creating a second session or exposing tokens to the browser.
    import cloud_account_app
    from fnos_account_extras import init_account_extras

    account_session = cloud_account_app.account_session
    _wrap_device_name_with_saved_alias(account_session)
    init_account_extras(app, account_session)

    # The feedback UI already sends this same-origin AJAX marker. Enforce it on
    # the existing write route without rewriting cloud_account_app, so ordinary
    # cross-site form posts cannot create feedback records on an authenticated
    # fnOS administrator's behalf.
    original_feedback = app.view_functions.get('fnos_cloud_feedback')
    if original_feedback and not getattr(original_feedback, '_easyprinter_ajax_guarded', False):
        def feedback_guard(*args, **kwargs):
            if request.headers.get('X-Requested-With', '') != 'XMLHttpRequest':
                return jsonify({
                    'success': False,
                    'error_code': 'REQUEST_REJECTED',
                    'message': '请求来源校验失败，请刷新页面后重试',
                }), 403
            return original_feedback(*args, **kwargs)
        feedback_guard.__name__ = getattr(original_feedback, '__name__', 'fnos_cloud_feedback')
        feedback_guard._easyprinter_ajax_guarded = True
        app.view_functions['fnos_cloud_feedback'] = feedback_guard

    # The browser consent prompt is not the trust boundary for debug-log upload.
    # Before any local upload route can read/sanitize logs, confirm from the
    # cloud support service that this exact request is already APPROVED for the
    # current device. A forged same-origin POST therefore cannot skip consent.
    original_log_upload = app.view_functions.get('fnos_support_log_upload')
    if original_log_upload and not getattr(original_log_upload, '_easyprinter_approval_guarded', False):
        def log_upload_guard(request_id, *args, **kwargs):
            device_id = str(cloud_account_app.cloud_identity.device_id or '')
            status_path = '/api/v1/support/status?device_id=' + quote(device_id, safe='')
            try:
                status = account_session._authorized(
                    'GET', status_path, headers=account_session._client_headers())
            except Exception as exc:
                code = str(getattr(exc, 'code', '') or 'SUPPORT_STATUS_UNAVAILABLE')
                http_status = int(getattr(exc, 'status', 0) or 0)
                if http_status < 400 or http_status > 599:
                    http_status = 503
                return jsonify({
                    'success': False,
                    'error_code': code,
                    'message': str(exc) or '无法确认 Debug 日志授权状态',
                }), http_status
            pending = status.get('pending_log_request') if isinstance(status, dict) else None
            pending = pending if isinstance(pending, dict) else {}
            approved = (str(pending.get('id') or '') == str(request_id or '')
                        and str(pending.get('status') or '').strip().upper() == 'APPROVED')
            if not approved:
                return jsonify({
                    'success': False,
                    'error_code': 'SUPPORT_LOG_NOT_APPROVED',
                    'message': '本次 Debug 日志尚未获得用户授权，禁止上传',
                }), 403
            return original_log_upload(request_id, *args, **kwargs)
        log_upload_guard.__name__ = getattr(original_log_upload, '__name__', 'fnos_support_log_upload')
        log_upload_guard._easyprinter_approval_guarded = True
        app.view_functions['fnos_support_log_upload'] = log_upload_guard


def apply_user_guidance(app, base_app):
    if getattr(app, '_easyprinter_user_guidance_applied', False):
        return

    _register_account_extensions(app)

    official_url = _clean_https_url(
        os.environ.get('EASYPRINTER_OFFICIAL_WEBSITE_URL'),
        DEFAULT_OFFICIAL_WEBSITE,
    ).rstrip('/')
    virtual_client_url = _clean_https_url(
        os.environ.get('EASYPRINTER_WINDOWS_VIRTUAL_CLIENT_URL'),
        DEFAULT_VIRTUAL_CLIENT_URL,
    )

    @app.context_processor
    def easyprinter_user_links():
        return {
            'official_website_url': official_url,
            'virtual_client_installer_url': virtual_client_url,
        }

    @app.route('/connection-guide', methods=['GET'])
    @base_app.login_required
    def connection_guide_page():
        lan_ip = str(base_app.qr_service.get_local_ip() or '').strip()
        if not lan_ip or lan_ip.startswith('127.'):
            lan_ip = '<NAS-IP>'

        rows = []
        for printer in base_app.cups_mgr.get_printers() or []:
            queue = str(printer.get('name') or '').strip()
            if not queue:
                continue
            encoded = quote(queue, safe='')
            rows.append({
                'queue_name': queue,
                'display_name': str(printer.get('display_name') or queue),
                'online': str(printer.get('state') or '').lower() != 'stopped'
                          and bool(printer.get('accepting', True)),
                'ipp_url': 'ipp://{}:631/printers/{}'.format(lan_ip, encoded),
                'windows_url': 'http://{}:631/printers/{}/.printer'.format(lan_ip, encoded),
                'mac_queue': 'printers/{}'.format(queue),
            })

        return base_app.render_template(
            'connection_guide.html',
            active_page='connection_guide',
            lan_ip=lan_ip,
            printers=rows,
            official_website_url=official_url,
            virtual_client_installer_url=virtual_client_url,
        )

    # /clients used to contain another copy of the Windows/IPP/AirPrint guide
    # and now only survives for old bookmarks and legacy buttons. Make the
    # connection guide the single source of truth instead of bouncing users to
    # About, without touching any printer-management endpoint.
    if 'clients_page' in app.view_functions:
        def legacy_clients_redirect():
            return redirect(url_for('connection_guide_page'))
        app.view_functions['clients_page'] = legacy_clients_redirect

    app._easyprinter_user_guidance_applied = True
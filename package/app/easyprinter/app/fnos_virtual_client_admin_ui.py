"""Admin-side UI bridge for Virtual Client V2 on fnOS.

The protocol service owns pairing, join approval/rejection and token issuance.
This module only exposes authenticated UI state.  Discovery diagnostics are
read-only except for the explicit "republish" action, which refreshes the same
Avahi record and restarts the fnOS-only compatibility responder; it never
changes Windows client authorization or any printing path.
"""

import logging
import os
import subprocess
import time

from flask import jsonify, request, url_for


logger = logging.getLogger('easyprinter.virtual-client-admin-ui')
_APPLIED_ATTR = '_easyprinter_virtual_client_admin_ui_applied'


def _clean(value, limit=240):
    return str(value or '').strip()[:limit]


def _pairing_payload(service, rotate=False):
    code, expires_at = service.store.pairing_code(create=True, rotate=rotate)
    return {
        'code': str(code or ''),
        'expires_at': float(expires_at or 0),
        'expires_seconds': max(0, int(float(expires_at or 0) - time.time())),
    }


def _join_payload(service):
    # The console polls every two seconds. Keep the idle path SQLite-only and
    # do not ask CUPS for printer state unless there is an actual join to show.
    rows = service.store.list_pending_joins()
    if not rows:
        return []
    printers = service.printer_targets()
    printer_names = {
        str(item.get('share_id') or ''): str(item.get('printer_name') or '')
        for item in printers
    }
    now = time.time()
    result = []
    for row in rows:
        identity = row.get('identity') if isinstance(row.get('identity'), dict) else {}
        request_id = _clean(row.get('request_id'), 180)
        share_id = str(row.get('share_id') or '')
        result.append({
            'request_id': request_id,
            'client_id': _clean(row.get('client_id'), 180),
            'client_name': _clean(identity.get('client_name') or row.get('client_id'), 180),
            'machine_name': _clean(identity.get('machine_name'), 180),
            'user_name': _clean(identity.get('user_name'), 180),
            'user_domain': _clean(identity.get('user_domain'), 180),
            'os_name': _clean(identity.get('os_name'), 180),
            'printer_name': _clean(printer_names.get(share_id) or '打印机已不存在', 180),
            'remote_ip': _clean(row.get('remote_ip'), 80),
            'created_at': float(row.get('created_at') or 0),
            'expires_at': float(row.get('expires_at') or 0),
            'expires_seconds': max(0, int(float(row.get('expires_at') or 0) - now)),
            # Approval/rejection continues to use the original service routes;
            # this UI bridge never issues a token itself.
            'approve_url': url_for('virtual_clients_join_approve', request_id=request_id),
            'reject_url': url_for('virtual_clients_join_reject', request_id=request_id),
        })
    return result


def _avahi_running():
    try:
        result = subprocess.run(
            ['pgrep', '-x', 'avahi-daemon'], stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, timeout=3, check=False)
        return result.returncode == 0
    except Exception:
        return False


def _discovery_payload(service):
    responder = getattr(service, 'mdns_responder', None)
    native = responder.status() if responder is not None else {
        'running': False,
        'bind_ok': False,
        'service_type': '_easyprinter-share._tcp.local',
        'udp_port': 5353,
        'api_port': int(getattr(service.base_app.config, 'WEB_PORT', 6310) or 6310),
        'addresses': [],
        'queries_seen': 0,
        'replies_sent': 0,
        'last_reply_at': 0,
        'last_error': 'native responder not attached',
        'avahi_service_file': False,
    }
    avahi_service_file = bool(native.get('avahi_service_file')) or os.path.exists(
        '/etc/avahi/services/easyprinter-virtual-client.service')
    avahi_running = _avahi_running()
    native_ok = bool(native.get('running') and native.get('bind_ok'))
    configured = bool(native_ok or (avahi_running and avahi_service_file))
    return {
        'available': configured,
        'state': 'ok' if configured else 'error',
        'service_type': str(native.get('service_type') or '_easyprinter-share._tcp.local'),
        'udp_port': int(native.get('udp_port') or 5353),
        'api_port': int(native.get('api_port') or 6310),
        'addresses': list(native.get('addresses') or []),
        'native_responder': native_ok,
        'avahi_running': avahi_running,
        'avahi_service_file': avahi_service_file,
        'queries_seen': int(native.get('queries_seen') or 0),
        'replies_sent': int(native.get('replies_sent') or 0),
        'last_reply_at': float(native.get('last_reply_at') or 0),
        'last_error': _clean(native.get('last_error'), 300),
    }


def _no_store(response):
    response.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
    response.headers['Pragma'] = 'no-cache'
    return response


def apply_virtual_client_admin_ui(app, service):
    """Register authenticated admin UI helpers without changing V2 protocol."""
    if getattr(app, _APPLIED_ATTR, False):
        return
    setattr(app, _APPLIED_ATTR, True)

    @app.context_processor
    def inject_virtual_client_pairing_ui():
        # The printer page only shows the current code as a compact shortcut.
        # Rotation, terminal authorization and discovery diagnostics belong to
        # the dedicated Virtual Terminal page.
        if request.endpoint != 'printers_page':
            return {}
        try:
            pairing = _pairing_payload(service)
        except Exception as exc:
            logger.warning('Virtual Client printer-page pairing code read failed: %s', exc)
            pairing = {'code': '', 'expires_at': 0, 'expires_seconds': 0}
        return {
            'virtual_pairing_code': pairing['code'],
            'virtual_pairing_expires_at': pairing['expires_at'],
            'virtual_pairing_expires_seconds': pairing['expires_seconds'],
        }

    @app.get('/api/virtual-client/admin/pending-joins')
    def virtual_client_admin_pending_joins():
        # This path is deliberately NOT in the protocol-auth bypass list.
        # The existing fnOS admin guard therefore requires a valid admin session.
        try:
            payload = {'success': True, 'joins': _join_payload(service)}
            return _no_store(jsonify(payload))
        except Exception as exc:
            logger.warning('Virtual Client admin pending join read failed: %s', exc)
            return _no_store(jsonify({
                'success': False,
                'message': '读取虚拟客户端加入申请失败',
                'joins': [],
            })), 500

    @app.route('/api/virtual-client/admin/pairing-code', methods=['GET', 'POST'])
    def virtual_client_admin_pairing_code():
        # POST rotates intentionally; GET only returns/creates the current code.
        try:
            pairing = _pairing_payload(service, rotate=request.method == 'POST')
            payload = {'success': True}
            payload.update(pairing)
            return _no_store(jsonify(payload))
        except Exception as exc:
            logger.warning('Virtual Client admin pairing code read failed: %s', exc)
            return _no_store(jsonify({
                'success': False,
                'message': '读取安全码失败',
                'code': '',
                'expires_seconds': 0,
            })), 500

    @app.get('/api/virtual-client/admin/discovery-status')
    def virtual_client_admin_discovery_status():
        try:
            payload = {'success': True}
            payload.update(_discovery_payload(service))
            return _no_store(jsonify(payload))
        except Exception as exc:
            logger.warning('Virtual Client discovery status read failed: %s', exc)
            return _no_store(jsonify({
                'success': False,
                'available': False,
                'state': 'error',
                'message': '读取局域网发现状态失败',
                'last_error': str(exc)[:300],
            })), 500

    @app.post('/api/virtual-client/admin/discovery-republish')
    def virtual_client_admin_discovery_republish():
        try:
            # Keep Avahi publication for standard DNS-SD consumers.
            service._publish_mdns_service()
            responder = getattr(service, 'mdns_responder', None)
            if responder is not None:
                responder.restart()
                # Give the background thread a short chance to bind so the UI
                # reports a meaningful result without delaying printing paths.
                time.sleep(0.12)
            payload = {'success': True, 'message': '局域网发现服务已重新发布'}
            payload.update(_discovery_payload(service))
            return _no_store(jsonify(payload))
        except Exception as exc:
            logger.warning('Virtual Client discovery republish failed: %s', exc)
            return _no_store(jsonify({
                'success': False,
                'message': '重新发布局域网发现服务失败',
                'last_error': str(exc)[:300],
            })), 500

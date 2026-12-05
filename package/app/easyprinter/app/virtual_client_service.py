"""Virtual Client V2 compatibility layer for EasyPrinter fnOS.

This module deliberately leaves the Windows client protocol unchanged. It
publishes the same DNS-SD service as the Windows host and implements the fixed
/api/virtual-client/* contract already consumed by EasyPrinterClient.
"""

import atexit
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import shutil
import subprocess
import threading
import time
import uuid
from functools import wraps
from xml.sax.saxutils import escape as xml_escape

from flask import jsonify, redirect, render_template, request
from werkzeug.utils import secure_filename

import config
import models
from cloud_identity import cloud_identity

logger = logging.getLogger('easyprinter.virtual-client')

_SERVICE_TYPE = '_easyprinter-share._tcp'
_AVAHI_SERVICE_PATH = '/etc/avahi/services/easyprinter-virtual-client.service'
_PROTOCOL = 2
_JOIN_TTL_SECONDS = 15 * 60
_PAIRING_TTL_SECONDS = 10 * 60
_UPLOAD_RETENTION_SECONDS = 7 * 24 * 60 * 60
_MAX_ID_LEN = 160
_ALLOWED_VIRTUAL_EXTENSIONS = {'pdf', 'xps', 'oxps', 'txt'}
_PUBLIC_PROTOCOL_PATHS = {
    '/api/virtual-client/info',
    '/api/virtual-client/pair',
    '/api/virtual-client/join-request',
    '/api/virtual-client/join-status',
    '/api/virtual-client/upload',
    '/api/virtual-client/heartbeat',
}
_JOB_STATUS_RE = re.compile(r'^/api/share/job/([^/]+)/status$')
_SAFE_ID_RE = re.compile(r'^[A-Za-z0-9_.:@-]{3,160}$')


def _now():
    return time.time()


def _hash_secret(value):
    return hashlib.sha256(str(value or '').encode('utf-8')).hexdigest()


def _constant_equal(left, right):
    return hmac.compare_digest(str(left or ''), str(right or ''))


def _clamp_text(value, limit=255):
    return str(value or '').strip()[:limit]


def _parse_int(value, default=0, low=None, high=None):
    try:
        result = int(value)
    except Exception:
        result = int(default)
    if low is not None:
        result = max(int(low), result)
    if high is not None:
        result = min(int(high), result)
    return result


def _json_response(data=None, message='success', status=200):
    payload = {'code': 0, 'message': message, 'data': data if isinstance(data, dict) else {}}
    return jsonify(payload), status


def _error_response(code, message, status=400, data=None):
    payload = {
        'success': False,
        'code': str(code or 'VIRTUAL_CLIENT_ERROR'),
        'error_code': str(code or 'VIRTUAL_CLIENT_ERROR'),
        'message': str(message or '请求失败'),
    }
    if isinstance(data, dict) and data:
        payload['data'] = data
    return jsonify(payload), int(status)


def _is_protocol_public_request():
    path = request.path or ''
    if path in _PUBLIC_PROTOCOL_PATHS:
        return True
    return request.method == 'GET' and bool(_JOB_STATUS_RE.fullmatch(path))


def _install_protocol_auth_bypass(app, base_app):
    """Keep browser admin protected while allowing token-auth protocol calls."""
    funcs = app.before_request_funcs.setdefault(None, [])
    base_guard = getattr(base_app, 'check_auth', None)
    for index, func in enumerate(list(funcs)):
        if getattr(func, '_easyprinter_virtual_client_wrapped', False):
            continue
        name = getattr(func, '__name__', '')
        if func is not base_guard and name != '_fnos_security_request_guard':
            continue

        @wraps(func)
        def wrapped_guard(_original=func):
            if _is_protocol_public_request():
                return None
            return _original()

        wrapped_guard._easyprinter_virtual_client_wrapped = True
        funcs[index] = wrapped_guard


class VirtualClientStore:
    def ensure_schema(self):
        with models.db_cursor() as cur:
            cur.executescript('''
                CREATE TABLE IF NOT EXISTS virtual_clients (
                    client_id TEXT PRIMARY KEY,
                    client_name TEXT DEFAULT '',
                    machine_name TEXT DEFAULT '',
                    machine_fingerprint TEXT DEFAULT '',
                    user_name TEXT DEFAULT '',
                    user_domain TEXT DEFAULT '',
                    os_name TEXT DEFAULT '',
                    os_version TEXT DEFAULT '',
                    cpu_arch TEXT DEFAULT '',
                    client_version TEXT DEFAULT '',
                    token_hash TEXT NOT NULL,
                    share_id TEXT DEFAULT '',
                    allowed_shares TEXT DEFAULT '["*"]',
                    default_locked INTEGER DEFAULT 0,
                    enabled INTEGER DEFAULT 1,
                    last_ip TEXT DEFAULT '',
                    created_at REAL DEFAULT 0,
                    updated_at REAL DEFAULT 0,
                    last_seen REAL DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS virtual_join_requests (
                    request_id TEXT PRIMARY KEY,
                    request_secret_hash TEXT NOT NULL,
                    client_id TEXT NOT NULL,
                    share_id TEXT DEFAULT '',
                    identity_json TEXT DEFAULT '{}',
                    status TEXT DEFAULT 'pending',
                    reason TEXT DEFAULT '',
                    issued_token TEXT DEFAULT '',
                    remote_ip TEXT DEFAULT '',
                    created_at REAL DEFAULT 0,
                    expires_at REAL DEFAULT 0,
                    decided_at REAL DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS virtual_upload_requests (
                    request_id TEXT PRIMARY KEY,
                    client_id TEXT NOT NULL,
                    share_id TEXT DEFAULT '',
                    local_job_id INTEGER DEFAULT 0,
                    state TEXT DEFAULT 'receiving',
                    file_path TEXT DEFAULT '',
                    error_message TEXT DEFAULT '',
                    created_at REAL DEFAULT 0,
                    updated_at REAL DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS virtual_client_settings (
                    key TEXT PRIMARY KEY,
                    value TEXT DEFAULT ''
                );

                CREATE INDEX IF NOT EXISTS idx_virtual_clients_seen
                    ON virtual_clients(last_seen DESC);
                CREATE INDEX IF NOT EXISTS idx_virtual_join_status
                    ON virtual_join_requests(status, created_at DESC);
                CREATE INDEX IF NOT EXISTS idx_virtual_upload_client
                    ON virtual_upload_requests(client_id, created_at DESC);
            ''')

    def _setting(self, key, default=''):
        with models.db_cursor() as cur:
            cur.execute('SELECT value FROM virtual_client_settings WHERE key=?', (key,))
            row = cur.fetchone()
            return str(row['value']) if row else str(default)

    def _set_setting(self, key, value):
        with models.db_cursor() as cur:
            cur.execute('''
                INSERT INTO virtual_client_settings(key, value) VALUES(?, ?)
                ON CONFLICT(key) DO UPDATE SET value=excluded.value
            ''', (key, str(value)))

    def pairing_code(self, create=False, rotate=False):
        now = _now()
        code = self._setting('pairing_code', '')
        try:
            expires_at = float(self._setting('pairing_code_expires_at', '0') or 0)
        except Exception:
            expires_at = 0
        if rotate or not code or expires_at <= now:
            if not create and not rotate:
                return '', 0
            code = '{:06d}'.format(secrets.randbelow(900000) + 100000)
            expires_at = now + _PAIRING_TTL_SECONDS
            self._set_setting('pairing_code', code)
            self._set_setting('pairing_code_expires_at', expires_at)
        return code, expires_at

    def consume_pairing_code(self):
        self._set_setting('pairing_code_expires_at', 0)

    def verify_pairing_code(self, code):
        current, expires_at = self.pairing_code(create=False)
        return bool(current and expires_at > _now() and _constant_equal(current, str(code or '').strip()))

    @staticmethod
    def _identity_fields(identity):
        identity = identity if isinstance(identity, dict) else {}
        return {
            'client_name': _clamp_text(identity.get('client_name'), 160),
            'machine_name': _clamp_text(identity.get('machine_name'), 160),
            'machine_fingerprint': _clamp_text(identity.get('machine_fingerprint'), 160),
            'user_name': _clamp_text(identity.get('user_name'), 160),
            'user_domain': _clamp_text(identity.get('user_domain'), 160),
            'os_name': _clamp_text(identity.get('os_name'), 200),
            'os_version': _clamp_text(identity.get('os_version'), 120),
            'cpu_arch': _clamp_text(identity.get('cpu_arch'), 80),
            'client_version': _clamp_text(identity.get('client_version'), 80),
        }

    def get_client(self, client_id):
        with models.db_cursor() as cur:
            cur.execute('SELECT * FROM virtual_clients WHERE client_id=?', (client_id,))
            row = cur.fetchone()
            return dict(row) if row else None

    def list_clients(self):
        with models.db_cursor() as cur:
            cur.execute('SELECT * FROM virtual_clients ORDER BY last_seen DESC, created_at DESC')
            return [dict(row) for row in cur.fetchall()]

    def upsert_client(self, client_id, identity, share_id, raw_token, remote_ip=''):
        existing = self.get_client(client_id)
        fields = self._identity_fields(identity)
        now = _now()
        allowed = '["*"]'
        default_locked = 0
        enabled = 1
        created_at = now
        effective_share = share_id
        if existing:
            allowed = str(existing.get('allowed_shares') or '["*"]')
            default_locked = int(existing.get('default_locked') or 0)
            enabled = int(existing.get('enabled') if existing.get('enabled') is not None else 1)
            created_at = float(existing.get('created_at') or now)
            try:
                allowed_ids = json.loads(allowed)
            except Exception:
                allowed_ids = ['*']
            if '*' not in allowed_ids and effective_share not in allowed_ids:
                old_share = str(existing.get('share_id') or '')
                effective_share = old_share if old_share in allowed_ids else (allowed_ids[0] if allowed_ids else '')
        with models.db_cursor() as cur:
            cur.execute('''
                INSERT INTO virtual_clients (
                    client_id, client_name, machine_name, machine_fingerprint,
                    user_name, user_domain, os_name, os_version, cpu_arch,
                    client_version, token_hash, share_id, allowed_shares,
                    default_locked, enabled, last_ip, created_at, updated_at, last_seen)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(client_id) DO UPDATE SET
                    client_name=excluded.client_name,
                    machine_name=excluded.machine_name,
                    machine_fingerprint=excluded.machine_fingerprint,
                    user_name=excluded.user_name,
                    user_domain=excluded.user_domain,
                    os_name=excluded.os_name,
                    os_version=excluded.os_version,
                    cpu_arch=excluded.cpu_arch,
                    client_version=excluded.client_version,
                    token_hash=excluded.token_hash,
                    share_id=excluded.share_id,
                    allowed_shares=excluded.allowed_shares,
                    default_locked=excluded.default_locked,
                    enabled=excluded.enabled,
                    last_ip=excluded.last_ip,
                    updated_at=excluded.updated_at,
                    last_seen=excluded.last_seen
            ''', (
                client_id, fields['client_name'], fields['machine_name'], fields['machine_fingerprint'],
                fields['user_name'], fields['user_domain'], fields['os_name'], fields['os_version'],
                fields['cpu_arch'], fields['client_version'], _hash_secret(raw_token), effective_share,
                allowed, default_locked, enabled, _clamp_text(remote_ip, 80), created_at, now, now,
            ))
        return self.get_client(client_id)

    def update_client_seen(self, client_id, identity=None, remote_ip='', share_id=None):
        fields = self._identity_fields(identity or {})
        now = _now()
        assignments = ['last_seen=?', 'updated_at=?', 'last_ip=?']
        values = [now, now, _clamp_text(remote_ip, 80)]
        for column, value in fields.items():
            if value:
                assignments.append(column + '=?')
                values.append(value)
        if share_id is not None:
            assignments.append('share_id=?')
            values.append(str(share_id or ''))
        values.append(client_id)
        with models.db_cursor() as cur:
            cur.execute('UPDATE virtual_clients SET {} WHERE client_id=?'.format(', '.join(assignments)), values)

    def update_client_policy(self, client_id, allowed_shares, default_share_id, default_locked, enabled=True):
        encoded = json.dumps(list(allowed_shares), ensure_ascii=False, separators=(',', ':'))
        with models.db_cursor() as cur:
            cur.execute('''
                UPDATE virtual_clients
                SET allowed_shares=?, share_id=?, default_locked=?, enabled=?, updated_at=?
                WHERE client_id=?
            ''', (encoded, default_share_id, 1 if default_locked else 0, 1 if enabled else 0, _now(), client_id))
            return cur.rowcount == 1

    def delete_client(self, client_id):
        with models.db_cursor() as cur:
            cur.execute('DELETE FROM virtual_clients WHERE client_id=?', (client_id,))
            cur.execute("DELETE FROM virtual_join_requests WHERE client_id=? AND status='pending'", (client_id,))

    def create_join(self, client_id, share_id, identity, request_secret, remote_ip=''):
        request_id = 'JOIN-' + uuid.uuid4().hex.upper()
        now = _now()
        expires_at = now + _JOIN_TTL_SECONDS
        safe_identity = dict(identity or {})
        safe_identity.pop('pairing_code', None)
        safe_identity.pop('request_secret', None)
        with models.db_cursor() as cur:
            cur.execute('''
                INSERT INTO virtual_join_requests(
                    request_id, request_secret_hash, client_id, share_id,
                    identity_json, status, remote_ip, created_at, expires_at)
                VALUES (?, ?, ?, ?, ?, 'pending', ?, ?, ?)
            ''', (
                request_id, _hash_secret(request_secret), client_id, share_id,
                json.dumps(safe_identity, ensure_ascii=False, separators=(',', ':')),
                _clamp_text(remote_ip, 80), now, expires_at,
            ))
        return request_id, expires_at

    def get_join(self, request_id):
        with models.db_cursor() as cur:
            cur.execute('SELECT * FROM virtual_join_requests WHERE request_id=?', (request_id,))
            row = cur.fetchone()
            return dict(row) if row else None

    def list_pending_joins(self):
        now = _now()
        with models.db_cursor() as cur:
            cur.execute("UPDATE virtual_join_requests SET status='expired' WHERE status='pending' AND expires_at<=?", (now,))
            cur.execute("SELECT * FROM virtual_join_requests WHERE status='pending' ORDER BY created_at ASC")
            rows = [dict(row) for row in cur.fetchall()]
        for row in rows:
            try:
                row['identity'] = json.loads(row.get('identity_json') or '{}')
            except Exception:
                row['identity'] = {}
        return rows

    def approve_join(self, request_id, raw_token, canonical_client_id, share_id):
        with models.db_cursor() as cur:
            cur.execute('''
                UPDATE virtual_join_requests
                SET status='approved', issued_token=?, client_id=?, share_id=?, decided_at=?, expires_at=?
                WHERE request_id=? AND status='pending'
            ''', (raw_token, canonical_client_id, share_id, _now(), _now() + _JOIN_TTL_SECONDS, request_id))
            return cur.rowcount == 1

    def reject_join(self, request_id, reason):
        with models.db_cursor() as cur:
            cur.execute('''
                UPDATE virtual_join_requests
                SET status='rejected', reason=?, issued_token='', decided_at=?
                WHERE request_id=? AND status='pending'
            ''', (_clamp_text(reason, 300), _now(), request_id))
            return cur.rowcount == 1

    def claim_upload(self, request_id, client_id, share_id):
        now = _now()
        with models.db_cursor() as cur:
            cur.execute('SELECT * FROM virtual_upload_requests WHERE request_id=?', (request_id,))
            row = cur.fetchone()
            if row:
                return False, dict(row)
            cur.execute('''
                INSERT INTO virtual_upload_requests(
                    request_id, client_id, share_id, state, created_at, updated_at)
                VALUES (?, ?, ?, 'receiving', ?, ?)
            ''', (request_id, client_id, share_id, now, now))
        return True, None

    def get_upload(self, request_id):
        with models.db_cursor() as cur:
            cur.execute('SELECT * FROM virtual_upload_requests WHERE request_id=?', (request_id,))
            row = cur.fetchone()
            return dict(row) if row else None

    def complete_upload(self, request_id, local_job_id, file_path):
        with models.db_cursor() as cur:
            cur.execute('''
                UPDATE virtual_upload_requests
                SET local_job_id=?, file_path=?, state='accepted', error_message='', updated_at=?
                WHERE request_id=?
            ''', (int(local_job_id), file_path, _now(), request_id))

    def fail_upload(self, request_id, error_message):
        with models.db_cursor() as cur:
            cur.execute('''
                UPDATE virtual_upload_requests
                SET state='failed', error_message=?, updated_at=? WHERE request_id=?
            ''', (_clamp_text(error_message, 500), _now(), request_id))

    def reset_failed_upload(self, request_id, client_id, share_id):
        with models.db_cursor() as cur:
            cur.execute('''
                UPDATE virtual_upload_requests
                SET client_id=?, share_id=?, local_job_id=0, file_path='', state='receiving',
                    error_message='', created_at=?, updated_at=?
                WHERE request_id=? AND state='failed'
            ''', (client_id, share_id, _now(), _now(), request_id))
            return cur.rowcount == 1

    def cleanup(self):
        now = _now()
        with models.db_cursor() as cur:
            cur.execute("UPDATE virtual_join_requests SET issued_token='' WHERE issued_token<>'' AND expires_at<=?", (now,))
            cur.execute("DELETE FROM virtual_join_requests WHERE expires_at < ? AND status IN ('approved','expired','rejected')", (now - 86400,))
            cur.execute('DELETE FROM virtual_upload_requests WHERE created_at < ?', (now - _UPLOAD_RETENTION_SECONDS,))


class VirtualClientService:
    def __init__(self, app, base_app, account_session=None):
        self.app = app
        self.base_app = base_app
        self.account_session = account_session
        self.store = VirtualClientStore()
        self._started = False
        self._start_lock = threading.Lock()
        self._pair_failures = {}
        self._pair_lock = threading.Lock()

    def device_name(self):
        configured = str(os.environ.get('EASYPRINTER_DEVICE_NAME', '') or '').strip()
        if configured:
            return configured[:100]
        if self.account_session is not None:
            try:
                value = self.account_session._device_name()
                if value:
                    return str(value)[:100]
            except Exception:
                pass
        try:
            host = os.uname().nodename
        except Exception:
            host = 'fnOS'
        return ('飞牛NAS-' + host)[:100]

    @staticmethod
    def _share_id(printer_name):
        digest = hashlib.sha256(str(printer_name or '').strip().encode('utf-8')).hexdigest()[:24]
        return 'printer:' + digest

    def printer_targets(self):
        targets = []
        try:
            printers = self.base_app.cups_mgr.get_printers()
        except Exception:
            printers = []
        for printer in printers or []:
            name = str(printer.get('name') or '').strip()
            if not name:
                continue
            state = str(printer.get('state') or '').lower()
            online = state != 'stopped' and bool(printer.get('accepting', True))
            targets.append({
                'share_id': self._share_id(name),
                'printer_name': str(printer.get('display_name') or name),
                'queue_name': name,
                'online': online,
                'target_type': 'DIRECT_PRINTER',
            })
        return targets

    def _target_by_share(self, share_id):
        share_id = str(share_id or '').strip()
        for target in self.printer_targets():
            if target['share_id'] == share_id:
                return target
        return None

    @staticmethod
    def _prepare_virtual_payload(file_path, extension):
        """Convert Windows 7 XPS/OXPS captures to a persistent PDF sibling."""
        ext = str(extension or '').lower().lstrip('.')
        if ext not in ('xps', 'oxps'):
            return file_path
        converter = shutil.which('xpstopdf')
        if not converter:
            raise RuntimeError('xpstopdf is unavailable; install libgxps-utils')
        output_path = os.path.splitext(file_path)[0] + '.pdf'
        result = subprocess.run(
            [converter, file_path, output_path],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            timeout=120, check=False,
        )
        if result.returncode != 0 or not os.path.exists(output_path) or os.path.getsize(output_path) < 5:
            detail = (result.stderr or result.stdout or b'').decode('utf-8', 'replace').strip()[:300]
            raise RuntimeError('XPS conversion failed' + (': ' + detail if detail else ''))
        with open(output_path, 'rb') as handle:
            if handle.read(5) != b'%PDF-':
                raise RuntimeError('XPS conversion returned an invalid PDF')
        try:
            os.remove(file_path)
        except OSError:
            pass
        return output_path

    @staticmethod
    def _allowed_ids(client):
        try:
            ids = json.loads(str((client or {}).get('allowed_shares') or '["*"]'))
            return [str(item) for item in ids if str(item)]
        except Exception:
            return ['*']

    def effective_targets(self, client):
        all_targets = self.printer_targets()
        allowed = self._allowed_ids(client)
        if '*' in allowed:
            return all_targets
        allowed_set = set(allowed)
        return [target for target in all_targets if target['share_id'] in allowed_set]

    def _policy_payload(self, client):
        targets = self.effective_targets(client)
        allowed_ids = {item['share_id'] for item in targets}
        default_share = str((client or {}).get('share_id') or '')
        if default_share not in allowed_ids:
            default_share = targets[0]['share_id'] if targets else ''
        default_target = next((item for item in targets if item['share_id'] == default_share), None)
        managed = '*' not in self._allowed_ids(client) or bool((client or {}).get('default_locked'))
        return {
            'client_id': str((client or {}).get('client_id') or ''),
            'share_id': default_share,
            'default_share_id': default_share,
            'printer_name': str((default_target or {}).get('printer_name') or ''),
            'printers': targets,
            'enterprise_managed': managed,
            'default_printer_locked': bool((client or {}).get('default_locked')) and managed,
        }

    @staticmethod
    def _normalize_client_id(value):
        value = str(value or '').strip()
        if value and len(value) <= _MAX_ID_LEN and _SAFE_ID_RE.fullmatch(value):
            return value
        return 'VC-FNOS-' + uuid.uuid4().hex.upper()

    @staticmethod
    def _identity_from_payload(data):
        data = data if isinstance(data, dict) else {}
        return {
            'client_id': _clamp_text(data.get('client_id'), _MAX_ID_LEN),
            'client_name': _clamp_text(data.get('client_name'), 160),
            'machine_name': _clamp_text(data.get('machine_name'), 160),
            'machine_fingerprint': _clamp_text(data.get('machine_fingerprint'), 160),
            'user_name': _clamp_text(data.get('user_name'), 160),
            'user_domain': _clamp_text(data.get('user_domain'), 160),
            'os_name': _clamp_text(data.get('os_name'), 200),
            'os_version': _clamp_text(data.get('os_version'), 120),
            'cpu_arch': _clamp_text(data.get('cpu_arch'), 80),
            'client_version': _clamp_text(data.get('client_version'), 80),
        }

    def _validate_device_and_target(self, data):
        device_id = str((data or {}).get('device_id') or '').strip()
        if not _constant_equal(device_id, cloud_identity.device_id):
            return None, _error_response('DEVICE_ID_MISMATCH', '目标飞牛设备标识不匹配，请重新搜索设备', 409)
        target = self._target_by_share((data or {}).get('share_id'))
        if not target:
            return None, _error_response('PRINTER_NOT_FOUND', '所选打印机已不存在，请重新搜索或选择打印机', 404)
        return target, None

    def _pair_blocked(self, remote_ip):
        key = str(remote_ip or 'unknown')[:80]
        now = _now()
        with self._pair_lock:
            recent = [stamp for stamp in self._pair_failures.get(key, []) if now - stamp < 300]
            self._pair_failures[key] = recent
            return len(recent) >= 8

    def _pair_failed(self, remote_ip):
        key = str(remote_ip or 'unknown')[:80]
        now = _now()
        with self._pair_lock:
            recent = [stamp for stamp in self._pair_failures.get(key, []) if now - stamp < 300]
            recent.append(now)
            self._pair_failures[key] = recent[-16:]

    def _pair_succeeded(self, remote_ip):
        with self._pair_lock:
            self._pair_failures.pop(str(remote_ip or 'unknown')[:80], None)

    def _authenticate(self):
        header = str(request.headers.get('Authorization') or '')
        if not header.lower().startswith('bearer '):
            return None, _error_response('AUTH_REQUIRED', '虚拟客户端缺少授权令牌，请重新配对', 401)
        raw_token = header[7:].strip()
        header_device = str(request.headers.get('X-EasyPrinter-Device-Id') or '').strip()
        if not _constant_equal(header_device, cloud_identity.device_id):
            return None, _error_response('DEVICE_ID_MISMATCH', '设备标识已变化，请重新搜索飞牛设备', 410)
        client_id = str(request.headers.get('X-EasyPrinter-Client-Id') or '').strip()
        if not client_id:
            return None, _error_response('CLIENT_ID_REQUIRED', '虚拟客户端标识缺失', 401)
        client = self.store.get_client(client_id)
        if not client or not int(client.get('enabled') or 0):
            return None, _error_response('CLIENT_AUTH_REVOKED', '该虚拟客户端授权已被撤销，请重新申请加入', 410)
        if not _constant_equal(str(client.get('token_hash') or ''), _hash_secret(raw_token)):
            return None, _error_response('TOKEN_INVALID', '虚拟客户端授权令牌无效，请重新配对', 401)
        return client, None

    def register_routes(self):
        app = self.app

        @app.get('/api/virtual-client/info')
        def virtual_client_info():
            return _json_response({
                'protocol': _PROTOCOL,
                'device_id': cloud_identity.device_id,
                'device_name': self.device_name(),
                'pairing_required': True,
                'shares': self.printer_targets(),
            })

        @app.post('/api/virtual-client/pair')
        def virtual_client_pair():
            remote_ip = request.remote_addr or ''
            if self._pair_blocked(remote_ip):
                response = _error_response('PAIR_RATE_LIMITED', '安全码尝试次数过多，请稍后再试', 429)
                response[0].headers['Retry-After'] = '300'
                return response
            data = request.get_json(silent=True) or {}
            target, error = self._validate_device_and_target(data)
            if error:
                return error
            pairing_code = str(data.get('pairing_code') or '').strip()
            if not self.store.verify_pairing_code(pairing_code):
                self._pair_failed(remote_ip)
                return _error_response('PAIRING_CODE_INVALID', '安全码错误或已过期，请在飞牛管理页重新生成', 403)
            identity = self._identity_from_payload(data)
            client_id = self._normalize_client_id(identity.get('client_id'))
            identity['client_id'] = client_id
            token = secrets.token_urlsafe(48)
            client = self.store.upsert_client(client_id, identity, target['share_id'], token, remote_ip)
            self.store.consume_pairing_code()
            self._pair_succeeded(remote_ip)
            policy = self._policy_payload(client)
            policy.update({'token': token, 'client_id': client_id})
            logger.info('Virtual client paired by code client=%s ip=%s printer=%s', client_id, remote_ip, target['queue_name'])
            return _json_response(policy, '配对成功')

        @app.post('/api/virtual-client/join-request')
        def virtual_client_join_request():
            data = request.get_json(silent=True) or {}
            target, error = self._validate_device_and_target(data)
            if error:
                return error
            request_secret = str(data.get('request_secret') or '').strip()
            if len(request_secret) < 16 or len(request_secret) > 256:
                return _error_response('REQUEST_SECRET_INVALID', '加入申请凭据无效', 400)
            identity = self._identity_from_payload(data)
            client_id = self._normalize_client_id(identity.get('client_id'))
            identity['client_id'] = client_id
            request_id, expires_at = self.store.create_join(
                client_id, target['share_id'], identity, request_secret, request.remote_addr or '')
            logger.info('Virtual client join requested id=%s client=%s ip=%s printer=%s',
                        request_id, client_id, request.remote_addr, target['queue_name'])
            return _json_response({
                'request_id': request_id,
                'expires_ms': int(expires_at * 1000),
                'status': 'pending',
            }, '加入申请已提交')

        @app.post('/api/virtual-client/join-status')
        def virtual_client_join_status():
            data = request.get_json(silent=True) or {}
            request_id = _clamp_text(data.get('request_id'), 200)
            request_secret = str(data.get('request_secret') or '')
            row = self.store.get_join(request_id)
            if not row:
                return _error_response('JOIN_NOT_FOUND', '加入申请不存在或已清理', 404)
            if not _constant_equal(str(row.get('request_secret_hash') or ''), _hash_secret(request_secret)):
                return _error_response('JOIN_SECRET_INVALID', '加入申请凭据不匹配', 403)
            if str(row.get('status') or '') == 'pending' and float(row.get('expires_at') or 0) <= _now():
                with models.db_cursor() as cur:
                    cur.execute("UPDATE virtual_join_requests SET status='expired' WHERE request_id=? AND status='pending'", (request_id,))
                row['status'] = 'expired'
            status = str(row.get('status') or 'pending')
            payload = {'status': status}
            if status == 'approved':
                target = self._target_by_share(row.get('share_id'))
                payload.update({
                    'token': str(row.get('issued_token') or ''),
                    'client_id': str(row.get('client_id') or ''),
                    'share_id': str(row.get('share_id') or ''),
                    'printer_name': str((target or {}).get('printer_name') or ''),
                })
            elif status == 'rejected':
                payload['reason'] = str(row.get('reason') or '')
            return _json_response(payload)

        @app.post('/api/virtual-client/heartbeat')
        def virtual_client_heartbeat():
            client, error = self._authenticate()
            if error:
                return error
            identity = self._identity_from_payload(request.get_json(silent=True) or {})
            self.store.update_client_seen(client['client_id'], identity, request.remote_addr or '')
            client = self.store.get_client(client['client_id']) or client
            return _json_response(self._policy_payload(client))

        @app.post('/api/virtual-client/upload')
        def virtual_client_upload():
            client, error = self._authenticate()
            if error:
                return error
            if 'file' not in request.files:
                return _error_response('FILE_REQUIRED', '没有收到打印文件', 400)

            request_id = _clamp_text(request.form.get('request_id') or request.headers.get('X-EasyPrinter-Request-Id'), _MAX_ID_LEN)
            if not request_id or not _SAFE_ID_RE.fullmatch(request_id):
                return _error_response('REQUEST_ID_INVALID', '打印任务 request_id 无效', 400)

            requested_share = str(request.headers.get('X-EasyPrinter-Share-Id') or '').strip()
            if not requested_share:
                requested_share = str(client.get('share_id') or '')
            allowed_targets = {target['share_id']: target for target in self.effective_targets(client)}
            target = allowed_targets.get(requested_share)
            if not target:
                if self._target_by_share(requested_share):
                    return _error_response('PRINTER_NOT_ALLOWED', '该终端未获授权使用所选打印机', 403)
                return _error_response('PRINTER_NOT_FOUND', '绑定打印机已变化，请刷新打印机列表', 404)
            if not target.get('online', True):
                return _error_response('PRINTER_OFFLINE', '目标打印机当前离线或停止接收任务', 409)

            existing = self.store.get_upload(request_id)
            if existing:
                if str(existing.get('client_id') or '') != str(client.get('client_id') or ''):
                    return _error_response('REQUEST_ID_CONFLICT', 'request_id 已被其他终端占用', 403)
                recovered = self._recover_upload_job(existing)
                if recovered:
                    return self._duplicate_upload_response(request_id, recovered)
                state = str(existing.get('state') or '')
                age = _now() - float(existing.get('updated_at') or existing.get('created_at') or 0)
                if state == 'failed':
                    self.store.reset_failed_upload(request_id, client['client_id'], requested_share)
                elif state == 'receiving' and age > 90:
                    self.store.fail_upload(request_id, 'stale receiving state recovered for retry')
                    self.store.reset_failed_upload(request_id, client['client_id'], requested_share)
                else:
                    return _error_response('REQUEST_IN_PROGRESS', '同一打印任务仍在接收或入队，请稍后自动重试', 409)
            else:
                claimed, existing = self.store.claim_upload(request_id, client['client_id'], requested_share)
                if not claimed:
                    recovered = self._recover_upload_job(existing or {})
                    if recovered:
                        return self._duplicate_upload_response(request_id, recovered)
                    return _error_response('REQUEST_IN_PROGRESS', '同一打印任务正在处理，请稍后自动重试', 409)

            upload = request.files['file']
            original_name = str(upload.filename or '').strip() or 'virtual-print.pdf'
            ext = os.path.splitext(original_name)[1].lower().lstrip('.')
            if ext not in _ALLOWED_VIRTUAL_EXTENSIONS:
                self.store.fail_upload(request_id, 'Unsupported virtual print format: ' + ext)
                return _error_response('UNSUPPORTED_FORMAT', '飞牛端当前仅接收 PDF/XPS/OXPS/TXT 虚拟打印数据', 415)

            safe_name = secure_filename(original_name)
            if not safe_name:
                safe_name = 'virtual-print.' + ext
            if not safe_name.lower().endswith('.' + ext):
                safe_name = os.path.splitext(safe_name)[0].rstrip('._') + '.' + ext
            client_dir = re.sub(r'[^A-Za-z0-9_.-]+', '_', str(client['client_id']))[:100]
            target_dir = os.path.join(config.UPLOAD_DIR, 'virtual', client_dir)
            os.makedirs(target_dir, exist_ok=True)
            final_name = '{}_{}'.format(hashlib.sha256(request_id.encode('utf-8')).hexdigest()[:16], safe_name)
            final_path = os.path.join(target_dir, final_name)
            temp_path = final_path + '.part-' + uuid.uuid4().hex[:8]

            try:
                upload.save(temp_path)
                if not os.path.exists(temp_path) or os.path.getsize(temp_path) <= 0:
                    raise RuntimeError('received empty print payload')
                os.replace(temp_path, final_path)
                print_path = self._prepare_virtual_payload(final_path, ext)

                copies = _parse_int(request.form.get('copies'), 1, 1, 99)
                captured_pages = _parse_int(request.form.get('page_count'), 0, 0, 100000)
                document_title = _clamp_text(request.form.get('document_title'), 255) or original_name
                local_job_id = self.base_app.print_engine.submit_job(
                    printer_name=target['queue_name'],
                    file_name=document_title,
                    file_path=print_path,
                    copies=copies,
                    page_count=captured_pages,
                    page_range='' if str(request.form.get('pages') or 'all').lower() == 'all' else str(request.form.get('pages') or ''),
                    paper_size='A4',
                    orientation='auto',
                    duplex='none',
                    color_mode='color',
                    scale_mode='actual',
                    scale=100,
                    margin='normal',
                    submitted_by='virtual_client',
                    cloud_job_id='virtual:' + request_id,
                )
                self.store.complete_upload(request_id, local_job_id, print_path)
                self.store.update_client_seen(client['client_id'], {}, request.remote_addr or '', requested_share)
                logger.info('Virtual print accepted request=%s client=%s job=%s printer=%s file=%s',
                            request_id, client['client_id'], local_job_id, target['queue_name'], safe_name)
                return _json_response({
                    'status': 'pending',
                    'job_id': request_id,
                    'approval_required': False,
                    'duplicate': False,
                }, '打印任务已接收')
            except Exception as exc:
                try:
                    if os.path.exists(temp_path):
                        os.remove(temp_path)
                except Exception:
                    pass
                self.store.fail_upload(request_id, str(exc))
                logger.exception('Virtual print upload failed request=%s client=%s', request_id, client.get('client_id'))
                return _error_response('UPLOAD_FAILED', '飞牛端接收或创建打印任务失败：' + str(exc)[:220], 500)

        @app.get('/api/share/job/<job_id>/status')
        def virtual_client_job_status(job_id):
            request_id = _clamp_text(job_id, _MAX_ID_LEN)
            if not request_id or not _SAFE_ID_RE.fullmatch(request_id):
                return _error_response('JOB_NOT_FOUND', '打印任务不存在', 404)
            upload_row = self.store.get_upload(request_id)
            if not upload_row:
                return _error_response('JOB_NOT_FOUND', '打印任务不存在', 404)
            job = self._recover_upload_job(upload_row)
            if not job or not str(job.get('cloud_job_id') or '').startswith('virtual:'):
                return _error_response('JOB_NOT_FOUND', '打印任务不存在', 404)
            status = str(job.get('status') or 'pending').lower()
            mapped = {'processing': 'printing', 'cancelled': 'cancelled', 'canceled': 'cancelled'}.get(status, status)
            if mapped not in ('pending', 'printing', 'completed', 'failed', 'cancelled'):
                mapped = 'pending'
            return _json_response({
                'job_id': request_id,
                'status': mapped,
                'error_msg': str(job.get('error_message') or '')[:500],
            })

        @app.get('/virtual-clients')
        def virtual_clients_page():
            code, expires_at = self.store.pairing_code(create=True)
            printers = self.printer_targets()
            clients = self._admin_clients(printers)
            joins = self._admin_joins(printers)
            return render_template(
                'virtual_clients.html', active_page='virtual_clients',
                pairing_code=code, pairing_expires_at=expires_at,
                pairing_expires_seconds=max(0, int(expires_at - _now())),
                clients=clients, joins=joins, printers=printers, now_ts=_now())

        @app.post('/virtual-clients/pairing-code')
        def virtual_clients_pairing_code():
            self.store.pairing_code(create=True, rotate=True)
            return redirect('/virtual-clients')

        @app.post('/virtual-clients/join/<request_id>/approve')
        def virtual_clients_join_approve(request_id):
            row = self.store.get_join(request_id)
            if not row or str(row.get('status') or '') != 'pending':
                return redirect('/virtual-clients')
            if float(row.get('expires_at') or 0) <= _now():
                with models.db_cursor() as cur:
                    cur.execute("UPDATE virtual_join_requests SET status='expired' WHERE request_id=?", (request_id,))
                return redirect('/virtual-clients')
            target = self._target_by_share(row.get('share_id'))
            if not target:
                self.store.reject_join(request_id, '申请的打印机已不存在，请重新申请')
                return redirect('/virtual-clients')
            try:
                identity = json.loads(row.get('identity_json') or '{}')
            except Exception:
                identity = {}
            client_id = self._normalize_client_id(row.get('client_id'))
            identity['client_id'] = client_id
            token = secrets.token_urlsafe(48)
            client = self.store.upsert_client(client_id, identity, target['share_id'], token, row.get('remote_ip') or '')
            effective_share = str(client.get('share_id') or target['share_id'])
            self.store.approve_join(request_id, token, client_id, effective_share)
            logger.info('Virtual client join approved request=%s client=%s', request_id, client_id)
            return redirect('/virtual-clients')

        @app.post('/virtual-clients/join/<request_id>/reject')
        def virtual_clients_join_reject(request_id):
            reason = _clamp_text(request.form.get('reason'), 300) or '管理员拒绝了本次加入申请'
            self.store.reject_join(request_id, reason)
            return redirect('/virtual-clients')

        @app.post('/virtual-clients/<client_id>/settings')
        def virtual_clients_settings(client_id):
            client = self.store.get_client(client_id)
            if not client:
                return redirect('/virtual-clients')
            all_targets = self.printer_targets()
            valid_ids = {item['share_id'] for item in all_targets}
            allow_all = request.form.get('allow_all') == 'on'
            selected = [item for item in request.form.getlist('allowed_share_ids') if item in valid_ids]
            allowed = ['*'] if allow_all else selected
            default_share = str(request.form.get('default_share_id') or '')
            if allow_all:
                if default_share not in valid_ids:
                    default_share = all_targets[0]['share_id'] if all_targets else ''
            elif default_share not in selected:
                default_share = selected[0] if selected else ''
            default_locked = request.form.get('default_locked') == 'on'
            enabled = request.form.get('enabled') == 'on'
            self.store.update_client_policy(client_id, allowed, default_share, default_locked, enabled)
            return redirect('/virtual-clients')

        @app.post('/virtual-clients/<client_id>/delete')
        def virtual_clients_delete(client_id):
            self.store.delete_client(client_id)
            logger.info('Virtual client authorization revoked client=%s', client_id)
            return redirect('/virtual-clients')

    def _admin_clients(self, printers):
        result = []
        for client in self.store.list_clients():
            allowed = self._allowed_ids(client)
            client['allow_all'] = '*' in allowed
            client['allowed_ids'] = allowed
            client['online'] = _now() - float(client.get('last_seen') or 0) <= 75
            result.append(client)
        return result

    def _admin_joins(self, printers):
        printer_names = {item['share_id']: item['printer_name'] for item in printers}
        result = []
        for row in self.store.list_pending_joins():
            row['printer_name'] = printer_names.get(str(row.get('share_id') or ''), '打印机已不存在')
            result.append(row)
        return result

    def _find_job_by_virtual_request(self, request_id):
        with models.db_cursor() as cur:
            cur.execute('SELECT * FROM print_jobs WHERE cloud_job_id=? ORDER BY id DESC LIMIT 1', ('virtual:' + request_id,))
            row = cur.fetchone()
            return dict(row) if row else None

    def _recover_upload_job(self, upload_row):
        local_id = int((upload_row or {}).get('local_job_id') or 0)
        if local_id:
            job = models.get_job(local_id)
            if job:
                return job
        request_id = str((upload_row or {}).get('request_id') or '')
        if not request_id:
            return None
        job = self._find_job_by_virtual_request(request_id)
        if job:
            self.store.complete_upload(request_id, job['id'], str(job.get('file_path') or ''))
        return job

    @staticmethod
    def _job_protocol_status(job):
        status = str((job or {}).get('status') or 'pending').lower()
        if status == 'processing':
            return 'printing'
        if status in ('canceled', 'cancelled'):
            return 'cancelled'
        return status if status in ('pending', 'printing', 'completed', 'failed', 'cancelled') else 'pending'

    def _duplicate_upload_response(self, request_id, job):
        return _json_response({
            'status': self._job_protocol_status(job),
            'job_id': request_id,
            'approval_required': False,
            'duplicate': True,
        }, '重复请求已安全去重')

    def _publish_mdns_service(self):
        """Publish DNS-SD through Avahi static service files (no D-Bus needed)."""
        os.makedirs(os.path.dirname(_AVAHI_SERVICE_PATH), exist_ok=True)
        suffix = re.sub(r'[^A-Za-z0-9]+', '', cloud_identity.device_id)[-8:] or 'FNOS'
        service_name = 'EasyPrinter-fnOS-' + suffix
        txt = [
            'txtvers=1', 'protocol={}'.format(_PROTOCOL),
            'device_id=' + cloud_identity.device_id,
            'device_name=' + self.device_name(),
            'api=/api/virtual-client', 'pairing=required', 'product=EasyPrinter-fnOS',
        ]
        lines = [
            '<?xml version="1.0" standalone="no"?>',
            '<!DOCTYPE service-group SYSTEM "avahi-service.dtd">',
            '<service-group>',
            '  <name replace-wildcards="no">{}</name>'.format(xml_escape(service_name)),
            '  <service protocol="ipv4">',
            '    <type>{}</type>'.format(xml_escape(_SERVICE_TYPE)),
            '    <port>{}</port>'.format(int(config.WEB_PORT)),
        ]
        for item in txt:
            lines.append('    <txt-record>{}</txt-record>'.format(xml_escape(item)))
        lines.extend(['  </service>', '</service-group>', ''])
        temp_path = _AVAHI_SERVICE_PATH + '.tmp'
        with open(temp_path, 'w', encoding='utf-8') as handle:
            handle.write('\n'.join(lines))
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp_path, 0o644)
        os.replace(temp_path, _AVAHI_SERVICE_PATH)
        try:
            result = subprocess.run(
                ['avahi-daemon', '--reload'], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                timeout=5, check=False)
            if result.returncode != 0:
                logger.warning('Avahi reload returned rc=%s: %s', result.returncode,
                               (result.stderr or b'').decode('utf-8', 'replace')[:300])
        except Exception as exc:
            logger.warning('Avahi reload after Virtual Client publish failed: %s', exc)
        logger.info('Virtual Client DNS-SD service published type=%s port=%s device=%s',
                    _SERVICE_TYPE, config.WEB_PORT, cloud_identity.device_id)

    def start(self):
        with self._start_lock:
            if self._started:
                return
            self.store.ensure_schema()
            self.store.cleanup()
            self._publish_mdns_service()
            self._started = True
            logger.info('Virtual Client V2 fnOS compatibility service started')

    def stop(self):
        try:
            if os.path.exists(_AVAHI_SERVICE_PATH):
                os.remove(_AVAHI_SERVICE_PATH)
                try:
                    subprocess.run(['avahi-daemon', '--reload'], stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL, timeout=5, check=False)
                except Exception:
                    pass
        except OSError:
            pass
        self._started = False


def register_virtual_client_service(app, base_app, account_session=None):
    _install_protocol_auth_bypass(app, base_app)
    service = VirtualClientService(app, base_app, account_session)
    service.register_routes()
    atexit.register(service.stop)
    return service

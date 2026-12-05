"""Abuse and retry guard for the public Virtual Client join-request endpoint.

A legitimate Windows client keeps one request_secret while creating a join
request.  Replaying that same request after a lost HTTP response must return the
same request_id rather than creating another admin popup.  New secrets are
rate-limited per source IP and bounded by pending-request counts so a noisy LAN
host cannot fill SQLite or continuously interrupt the fnOS console.
"""

import hashlib
import logging
import threading
import time
from functools import wraps

from flask import jsonify, request

import models


logger = logging.getLogger('easyprinter.virtual-client-join-guard')
_MAX_NEW_PER_MINUTE = 6
_MAX_PENDING_PER_IP = 3
_MAX_PENDING_GLOBAL = 64


def _secret_hash(value):
    return hashlib.sha256(str(value or '').encode('utf-8')).hexdigest()


def _protocol_ok(request_id, expires_at, status='pending'):
    return jsonify({
        'code': 0,
        'message': '加入申请已提交',
        'data': {
            'request_id': str(request_id or ''),
            'expires_ms': int(float(expires_at or 0) * 1000),
            'status': str(status or 'pending'),
        },
    })


def _limited(message, retry_after=30):
    response = jsonify({
        'success': False,
        'code': 'JOIN_RATE_LIMITED',
        'error_code': 'JOIN_RATE_LIMITED',
        'message': message,
    })
    response.status_code = 429
    response.headers['Retry-After'] = str(max(1, int(retry_after)))
    return response


def apply_virtual_client_join_guard(service):
    app = service.app
    endpoint = 'virtual_client_join_request'
    original = app.view_functions.get(endpoint)
    if original is None or getattr(original, '_easyprinter_join_guarded', False):
        return

    lock = threading.Lock()
    attempts = {}

    @wraps(original)
    def guarded_join_request():
        data = request.get_json(silent=True) or {}
        request_secret = str(data.get('request_secret') or '').strip()
        now = time.time()
        remote_ip = str(request.remote_addr or 'unknown')[:80]

        # Network retries after a lost join-request response reuse the same
        # request_secret. Return the original request instead of adding another
        # pending row/popup. The client can then continue normal join-status.
        if 16 <= len(request_secret) <= 256:
            digest = _secret_hash(request_secret)
            with models.db_cursor() as cur:
                cur.execute('''
                    SELECT request_id, status, expires_at
                    FROM virtual_join_requests
                    WHERE request_secret_hash=? AND expires_at>?
                      AND status IN ('pending','approved','rejected')
                    ORDER BY created_at DESC
                    LIMIT 1
                ''', (digest, now))
                existing = cur.fetchone()
            if existing:
                return _protocol_ok(existing['request_id'], existing['expires_at'], existing['status'])

        # Count only genuinely new join attempts. Invalid payloads are still
        # bounded here before the public route performs its detailed validation.
        with lock:
            recent = [stamp for stamp in attempts.get(remote_ip, []) if now - stamp < 60]
            if len(recent) >= _MAX_NEW_PER_MINUTE:
                attempts[remote_ip] = recent
                logger.warning('Virtual join rate limited ip=%s attempts=%s', remote_ip, len(recent))
                return _limited('加入申请过于频繁，请稍后再试', 30)
            recent.append(now)
            attempts[remote_ip] = recent
            # Opportunistically keep the in-memory limiter bounded on long-lived NAS hosts.
            if len(attempts) > 256:
                for key in list(attempts):
                    kept = [stamp for stamp in attempts.get(key, []) if now - stamp < 60]
                    if kept:
                        attempts[key] = kept
                    else:
                        attempts.pop(key, None)

        with models.db_cursor() as cur:
            cur.execute("""
                SELECT COUNT(*) AS total
                FROM virtual_join_requests
                WHERE status='pending' AND expires_at>?
            """, (now,))
            row = cur.fetchone()
            global_pending = int(row['total'] or 0) if row else 0
            cur.execute("""
                SELECT COUNT(*) AS total
                FROM virtual_join_requests
                WHERE status='pending' AND expires_at>? AND remote_ip=?
            """, (now, remote_ip))
            row = cur.fetchone()
            ip_pending = int(row['total'] or 0) if row else 0

        if ip_pending >= _MAX_PENDING_PER_IP:
            logger.warning('Virtual join pending limit reached ip=%s pending=%s', remote_ip, ip_pending)
            return _limited('该设备已有多条待审批申请，请先在飞牛后台处理后再试', 30)
        if global_pending >= _MAX_PENDING_GLOBAL:
            logger.warning('Virtual join global pending limit reached pending=%s', global_pending)
            return _limited('当前待审批申请较多，请管理员先处理已有申请', 60)

        return original()

    guarded_join_request._easyprinter_join_guarded = True
    app.view_functions[endpoint] = guarded_join_request

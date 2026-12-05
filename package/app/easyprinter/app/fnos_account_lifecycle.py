import json
import types
import time
import random
import threading
from urllib.parse import unquote

from flask import request

from cloud_identity import cloud_identity


def apply_account_lifecycle_hardening(account_session, base_app, app=None):
    """Harden the account/device lifecycle without changing cloud protocol.

    The preview implementation cleared the local account session even when the
    cloud logout request failed. That could leave the server binding active and
    make the UI say "logged out" while the NAS was still eligible for remote
    jobs. Production logout is therefore fail-safe: network/server failures keep
    the local login so the user can retry instead of entering a split-brain
    state.
    """
    if getattr(account_session, "_binding_maintenance_installed", False):
        return account_session
    account_session._binding_maintenance_installed = True
    account_session._last_logout_error = None
    original_bind = account_session.ensure_current_device_bound
    original_list = account_session._binding_from_device_list
    original_clear = account_session._clear
    original_authorized = account_session._authorized
    account_session._runtime_session_generation = 0
    account_session._binding_timer = None
    account_session._binding_timer_generation = 0
    account_session._binding_failures = 0
    account_session._binding_check_running = False
    account_session._binding_startup_pending = True

    def _schedule_binding_check(self, retry, generation):
        with self._lock:
            if generation != self._runtime_session_generation or not (self.access_token or self.refresh_token):
                return
            if self._binding_timer:
                self._binding_timer.cancel()
            self._binding_timer_generation += 1
            timer_generation = self._binding_timer_generation
            if retry:
                delay = (30, 60, 120, 300)[min(self._binding_failures, 3)]
                self._binding_failures = min(self._binding_failures + 1, 3)
                delay += random.uniform(0, delay / 10)
            else:
                self._binding_failures = 0
                delay = random.uniform(1800, 3600)

            def reconcile():
                with self._lock:
                    if timer_generation != self._binding_timer_generation:
                        return
                    self._binding_timer = None
                self.binding_maintenance()

            self._binding_timer = threading.Timer(delay, reconcile)
            self._binding_timer.daemon = True
            self._binding_timer.start()

    def _publish_binding(self, active, generation):
        with self._lock:
            if generation != self._runtime_session_generation:
                return
            active = bool(active and (self.access_token or self.refresh_token))
            base_app.cloud_client.set_realtime_cloud_required(active)
            _schedule_binding_check(self, False, generation)

    def _authorized(self, method, path, *args, **kwargs):
        with self._lock:
            generation = self._runtime_session_generation
        try:
            result = original_authorized(method, path, *args, **kwargs)
        except Exception as exc:
            if int(getattr(exc, 'status', 0) or 0) == 401:
                _publish_binding(self, False, generation)
            raise
        if method == 'GET' and path == '/api/v1/me/devices':
            current = next((item for item in (result or {}).get('devices', [])
                            if str(item.get('id') or '') == cloud_identity.device_id
                            and str(item.get('status') or 'active').lower() == 'active'), None)
            with self._lock:
                if generation == self._runtime_session_generation:
                    self._binding_id = str((current or {}).get('binding_id') or '')
            _publish_binding(self, current is not None, generation)
        elif (method == 'DELETE' and path.startswith('/api/v1/bind/')
                and unquote(path.rsplit('/', 1)[-1]) == getattr(self, '_binding_id', '')):
            _publish_binding(self, False, generation)
        return result

    def _binding_list(self):
        with self._lock:
            generation = self._runtime_session_generation
        try:
            result = original_list()
        except Exception as exc:
            if int(getattr(exc, 'status', 0) or 0) == 401:
                _publish_binding(self, False, generation)
            _schedule_binding_check(self, True, generation)
            raise
        _publish_binding(self, str((result or {}).get('status') or '').lower() == 'active', generation)
        return result

    def _clear(self):
        with self._lock:
            self._runtime_session_generation += 1
            self._binding_timer_generation += 1
            if self._binding_timer:
                self._binding_timer.cancel()
                self._binding_timer = None
            self._binding_failures = 0
            self._binding_startup_pending = False
            original_clear()
            base_app.cloud_client.set_realtime_cloud_required(False)

    def _binding_maintenance(self):
        with self._lock:
            if not (self.access_token or self.refresh_token) or self._binding_check_running:
                return
            self._binding_check_running = True
            generation = self._runtime_session_generation
        try:
            current = self._binding_from_device_list()
            with self._lock:
                if generation != self._runtime_session_generation:
                    return
                startup = self._binding_startup_pending
                self._binding_startup_pending = False
            # Only the initial migration decision may bind. Periodic checks
            # must preserve explicit remote unbinding, even with an old schema.
            if (startup and str((current or {}).get('status') or '').lower() != 'active'
                    and self.binding_schema_version < self.BINDING_SCHEMA_VERSION):
                self.ensure_current_device_bound(force=False)
        except Exception:
            # The binding lookup schedules bounded retries; its last confirmed
            # authority is retained on transport/server errors.
            pass
        finally:
            with self._lock:
                self._binding_check_running = False

    def _startup_reconcile(self):
        self.binding_maintenance()

    account_session._authorized = types.MethodType(_authorized, account_session)
    account_session._binding_from_device_list = types.MethodType(_binding_list, account_session)
    account_session._clear = types.MethodType(_clear, account_session)
    account_session.binding_maintenance = types.MethodType(_binding_maintenance, account_session)
    account_session.startup_reconcile = types.MethodType(_startup_reconcile, account_session)

    def _hardened_bind(self, force=False):
        with self._lock:
            generation = self._runtime_session_generation
            if not (self.access_token or self.refresh_token):
                _publish_binding(self, False, generation)
                return {'status': 'logged_out'}
        current = self._binding_from_device_list()
        if str((current or {}).get('status') or '').lower() == 'active':
            with self._lock:
                if generation == self._runtime_session_generation:
                    self.binding_schema_version = self.BINDING_SCHEMA_VERSION
                    self._binding_status = 'active'
                    self._binding_id = str(current.get('binding_id') or '')
                    self._binding_last_checked = time.time()
                    self._save()
            return current
        # The existing bind-current/compatibility path still owns quota and
        # authorization. No success is inferred from login or a cached marker.
        try:
            result = original_bind(force=True)
        except Exception:
            _publish_binding(self, False, generation)
            raise
        _publish_binding(self, str((result or {}).get('status') or '').lower() == 'active', generation)
        return result

    def _hardened_logout(self):
        self._last_logout_error = None
        with self._lock:
            access = self.access_token
            refresh = self.refresh_token
        if not (access or refresh):
            self._clear()
            return {'logged_out': True, 'device_access_suspended': False}

        binding_before = {'status': 'unknown'}
        try:
            binding_before = self._binding_from_device_list()
        except Exception:
            # The logout call below is authoritative. If the network is down it
            # will fail too, and we deliberately keep the local session.
            pass

        try:
            result = self._raw(
                'POST', '/api/v1/auth/logout',
                {'refresh_token': refresh, 'device_id': cloud_identity.device_id},
                bearer=access, headers=self._client_headers())
        except Exception as exc:
            code = getattr(exc, 'code', 'LOGOUT_SYNC_FAILED')
            status = int(getattr(exc, 'status', 0) or 503)
            self._last_logout_error = {
                'error_code': str(code or 'LOGOUT_SYNC_FAILED'),
                'message': '无法确认云端已暂停当前飞牛设备权限，请检查网络后重试退出。',
                'status': status if 400 <= status <= 599 else 503,
            }
            # IMPORTANT: do not clear local credentials. Keeping the session is
            # safer than telling the user they logged out while the remote
            # binding may still be active.
            return {'logged_out': False, 'device_access_suspended': False}

        active_before = str((binding_before or {}).get('status') or '').lower() == 'active'
        suspended = bool((result or {}).get('device_access_suspended'))
        self._clear()
        if active_before and not suspended:
            # The cloud endpoint may already have revoked the bearer/refresh
            # tokens, so retaining stale account tokens would not help. Stop
            # this process from accepting cloud work until the next successful
            # login/bind and make the UI surface the inconsistency loudly.
            try:
                base_app.cloud_client.set_realtime_cloud_required(False)
            except Exception:
                pass
            self._last_logout_error = {
                'error_code': 'DEVICE_SUSPEND_UNCONFIRMED',
                'message': '账号会话已退出，但云端未确认设备权限暂停。为安全起见已停止本机云打印，请重新登录后检查设备绑定或在小程序中解除绑定。',
                'status': 409,
            }
            return {'logged_out': True, 'device_access_suspended': False}

        return result or {'logged_out': True, 'device_access_suspended': suspended}

    account_session.ensure_current_device_bound = types.MethodType(_hardened_bind, account_session)
    account_session.logout = types.MethodType(_hardened_logout, account_session)

    if app is not None:
        @app.after_request
        def _fnos_account_lifecycle_response(response):
            if request.path != '/api/cloud/account/logout':
                return response
            error = getattr(account_session, '_last_logout_error', None)
            if not error:
                return response
            account_session._last_logout_error = None
            payload = {
                'success': False,
                'error_code': error.get('error_code') or 'LOGOUT_SYNC_FAILED',
                'message': error.get('message') or '退出账号同步失败',
                'data': {'device_id': cloud_identity.device_id},
            }
            response.set_data(json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode('utf-8'))
            response.status_code = int(error.get('status') or 503)
            response.content_type = 'application/json; charset=utf-8'
            response.content_length = len(response.get_data())
            response.headers['Cache-Control'] = 'no-store, max-age=0'
            return response

    return account_session

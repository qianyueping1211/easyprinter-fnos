import logging
import time
import types

from cloud_identity import cloud_identity
from cloud_account_app import AccountApiError

logger = logging.getLogger('easyprinter.fnos-binding-repair')


def apply_binding_repair(account_session, base_app):
    """Make fnOS account binding verifiable and backward-compatible.

    Older cloud deployments may not expose /me/devices/bind-current yet, while
    some preview builds could locally mark a binding active before the device
    was visible through /me/devices.  The repaired flow therefore treats the
    account device list as the source of truth and falls back to the established
    bind-token/confirm protocol when the direct endpoint is unavailable.
    """
    if getattr(account_session, '_fnos_verified_binding_applied', False):
        return account_session

    original_bind = account_session.ensure_current_device_bound

    def _set_failed(self, exc):
        with self._lock:
            self._binding_status = 'failed'
            self._binding_error = '{}: {}'.format(
                getattr(exc, 'code', type(exc).__name__), str(exc))[:500]
            self._binding_last_checked = time.time()

    def _persist_verified(self, verified):
        with self._lock:
            self.binding_schema_version = self.BINDING_SCHEMA_VERSION
            self._binding_status = 'active'
            self._binding_id = str((verified or {}).get('binding_id') or '')
            self._binding_error = ''
            self._binding_last_checked = time.time()
            self._save()

    def _verify_visible(self):
        verified = self._binding_from_device_list()
        if str((verified or {}).get('status') or '').lower() != 'active':
            raise AccountApiError(
                'DEVICE_BIND_NOT_VISIBLE',
                '云服务器未在当前账号设备列表中返回这台飞牛设备',
                409,
                {'device_id': cloud_identity.device_id})
        return verified

    def _should_use_compat(exc):
        code = str(getattr(exc, 'code', '') or '').upper()
        status = int(getattr(exc, 'status', 0) or 0)
        if status in (401, 403) or code in (
                'AUTH_REQUIRED', 'DEVICE_CREDENTIAL_REQUIRED',
                'CLIENT_AUTH_REQUIRED', 'DEVICE_LIMIT_REACHED'):
            return False
        if status in (404, 405, 410, 500, 501, 502, 503, 504):
            return True
        return code in (
            'NOT_FOUND', 'ROUTE_NOT_FOUND', 'NEW_API_ROUTE_ONLY',
            'V1_ORIGIN_RETIRED', 'DEVICE_BIND_FAILED',
            'DEVICE_BIND_NOT_VISIBLE')

    def _compat_bind(self):
        # This is the same possession proof used by the normal device QR bind:
        # the NAS creates a short-lived bind token using its private client
        # credential, then the authenticated account confirms that token.
        created = self._raw(
            'POST', '/api/v1/bind/create',
            {'device_id': cloud_identity.device_id},
            headers=self._client_headers())
        bind_token = str((created or {}).get('bind_token') or '').strip()
        if not bind_token:
            raise AccountApiError(
                'BIND_TOKEN_MISSING',
                '兼容绑定接口未返回绑定票据', 502,
                {'device_id': cloud_identity.device_id})
        return self._authorized(
            'POST', '/api/v1/bind/confirm',
            {'bind_token': bind_token})

    def _verified_bind(self, force=False):
        primary_result = None
        primary_error = None

        try:
            primary_result = original_bind(force=force)
        except AccountApiError as exc:
            primary_error = exc
            if not _should_use_compat(exc):
                _set_failed(self, exc)
                raise
            logger.warning(
                'fnOS direct account binding failed; trying compatibility path '
                'device=%s code=%s status=%s message=%s',
                cloud_identity.device_id, exc.code, exc.status, str(exc))

        if primary_error is None:
            try:
                verified = _verify_visible(self)
                _persist_verified(self, verified)
                result = dict(primary_result or {})
                result.update(verified)
                result['status'] = 'active'
                result['synced'] = True
                result['verified'] = True
                result['bind_method'] = 'direct'
                return result
            except AccountApiError as exc:
                primary_error = exc
                # Never keep a local success marker when the authoritative
                # account device list says the binding does not exist.
                with self._lock:
                    self.binding_schema_version = 0
                    self._binding_status = 'syncing'
                    self._binding_id = ''
                    self._binding_error = ''
                    self._save()
                logger.warning(
                    'fnOS direct binding was not visible after success; trying '
                    'compatibility bind device=%s: %s',
                    cloud_identity.device_id, str(exc))

        try:
            compat_result = _compat_bind(self)
            try:
                base_app.cloud_client.heartbeat()
            except Exception as heartbeat_exc:
                logger.info(
                    'Compatibility binding succeeded; immediate heartbeat deferred: %s',
                    heartbeat_exc)
            verified = _verify_visible(self)
            _persist_verified(self, verified)
            result = dict(compat_result or {})
            result.update(verified)
            result['status'] = 'active'
            result['synced'] = True
            result['verified'] = True
            result['bind_method'] = 'compat_bind_token'
            logger.info(
                'fnOS account binding verified device=%s user=%s method=compat_bind_token',
                cloud_identity.device_id, getattr(self, 'user_id', ''))
            return result
        except AccountApiError as compat_exc:
            with self._lock:
                self.binding_schema_version = 0
                self._binding_id = ''
                self._save()
            _set_failed(self, compat_exc)
            detail = {
                'device_id': cloud_identity.device_id,
                'direct_error_code': getattr(primary_error, 'code', ''),
                'direct_error': str(primary_error or ''),
                'compat_error_code': compat_exc.code,
                'compat_error': str(compat_exc),
            }
            raise AccountApiError(
                'DEVICE_BIND_SYNC_FAILED',
                '设备绑定未能同步到云服务器；请确认云服务器已部署最新 API 后重试',
                compat_exc.status if 400 <= compat_exc.status <= 599 else 502,
                detail)

    account_session.ensure_current_device_bound = types.MethodType(
        _verified_bind, account_session)
    account_session._fnos_verified_binding_applied = True
    logger.info('fnOS verified account-binding repair enabled device=%s',
                cloud_identity.device_id)
    return account_session

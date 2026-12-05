import base64
import json
import logging
import os
import threading
import time
import uuid

import requests
from flask import jsonify, request

import app as base_app
import qr_service
from cloud_identity import cloud_identity

app = base_app.app
logger = logging.getLogger('easyprinter.cloud-account')


class AccountApiError(RuntimeError):
    def __init__(self, code, message='', status=0, data=None):
        super().__init__(message or code)
        self.code = str(code or 'CLOUD_ACCOUNT_ERROR')
        self.status = int(status or 0)
        self.data = data if isinstance(data, dict) else {}


class CloudAccountSession:
    """Server-side EasyPrinter account session for a single fnOS appliance.

    Account tokens never enter browser localStorage/cookies.  The refresh token
    is kept under /data/cloud with mode 0600 so a NAS restart can restore the
    login.  Device ownership is a separate cloud-side binding: a successful
    account login must prove both the user bearer token and this appliance's
    client credential before the device becomes visible to Web/mini-program.
    """

    BINDING_SCHEMA_VERSION = 1

    def __init__(self):
        self.base_url = base_app.cloud_client.base_url.rstrip('/')
        self.timeout = max(5, int(os.environ.get('EASYPRINTER_CLOUD_TIMEOUT_SECONDS', '20') or 20))
        self.state_path = os.path.join('/data/cloud', 'account_session.json')
        self._lock = threading.RLock()
        self._refresh_lock = threading.Lock()
        self._session = requests.Session()
        self._session.headers.update({'User-Agent': 'EasyPrinter-fnOS/1.6.9'})
        self.access_token = ''
        self.refresh_token = ''
        self.user_id = ''
        self.access_valid_until = 0.0
        self.binding_schema_version = 0
        self._binding_status = 'unknown'
        self._binding_id = ''
        self._binding_error = ''
        self._binding_last_checked = 0.0
        self._load()

    def _url(self, path):
        return self.base_url + '/' + str(path or '').lstrip('/')

    def _load(self):
        try:
            os.makedirs(os.path.dirname(self.state_path), mode=0o700, exist_ok=True)
            try:
                os.chmod(os.path.dirname(self.state_path), 0o700)
            except OSError:
                pass
            with open(self.state_path, 'r', encoding='utf-8') as handle:
                data = json.load(handle)
            self.access_token = str(data.get('access_token') or '')
            self.refresh_token = str(data.get('refresh_token') or '')
            self.user_id = str(data.get('user_id') or '')
            self.access_valid_until = float(data.get('access_valid_until') or 0)
            self.binding_schema_version = int(data.get('binding_schema_version') or 0)
        except Exception:
            self.access_token = ''
            self.refresh_token = ''
            self.user_id = ''
            self.access_valid_until = 0.0
            self.binding_schema_version = 0

    def _save(self):
        directory = os.path.dirname(self.state_path)
        os.makedirs(directory, mode=0o700, exist_ok=True)
        try:
            os.chmod(directory, 0o700)
        except OSError:
            pass
        tmp = self.state_path + '.tmp'
        payload = {
            'access_token': self.access_token,
            'refresh_token': self.refresh_token,
            'user_id': self.user_id,
            'access_valid_until': self.access_valid_until,
            'binding_schema_version': self.binding_schema_version,
        }
        with open(tmp, 'w', encoding='utf-8') as handle:
            json.dump(payload, handle, ensure_ascii=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.state_path)
        try:
            os.chmod(self.state_path, 0o600)
        except OSError:
            pass

    def _clear(self):
        with self._lock:
            self.access_token = ''
            self.refresh_token = ''
            self.user_id = ''
            self.access_valid_until = 0.0
            self.binding_schema_version = 0
            self._binding_status = 'unknown'
            self._binding_id = ''
            self._binding_error = ''
            self._binding_last_checked = 0.0
            try:
                os.remove(self.state_path)
            except OSError:
                pass

    @staticmethod
    def _decode(response):
        try:
            payload = response.json()
        except Exception:
            raise AccountApiError('INVALID_RESPONSE', '云服务器返回了无效响应', response.status_code)
        if not isinstance(payload, dict):
            raise AccountApiError('INVALID_RESPONSE', '云服务器返回格式错误', response.status_code)
        code = payload.get('code')
        if response.status_code >= 400 or code not in (None, 0, '0'):
            error_code = payload.get('error_code') or code or 'HTTP_ERROR'
            message = payload.get('message') or payload.get('error_message') or '云服务器请求失败'
            extra = payload.get('data') if isinstance(payload.get('data'), dict) else {}
            raise AccountApiError(error_code, message, response.status_code, extra)
        data = payload.get('data')
        return data if isinstance(data, dict) else payload

    def _raw(self, method, path, body=None, bearer='', headers=None):
        merged = {'Accept': 'application/json'}
        if body is not None:
            merged['Content-Type'] = 'application/json'
        if bearer:
            merged['Authorization'] = 'Bearer ' + bearer
        if headers:
            merged.update(headers)
        response = self._session.request(
            method, self._url(path), headers=merged, json=body,
            timeout=self.timeout)
        return self._decode(response)

    def _client_headers(self):
        headers = {'X-EasyPrinter-Client-Token': cloud_identity.client_token}
        if cloud_identity.client_session_id:
            headers['X-EasyPrinter-Client-Session'] = cloud_identity.client_session_id
        return headers

    def _accept_login(self, data):
        access = str(data.get('access_token') or '')
        refresh = str(data.get('refresh_token') or '')
        if not access:
            raise AccountApiError('AUTH_SESSION_INVALID', '云服务器未返回登录凭据')
        with self._lock:
            previous_user = self.user_id
            next_user = str(data.get('user_id') or self.user_id or '')
            self.access_token = access
            if refresh:
                self.refresh_token = refresh
            self.user_id = next_user
            expires_in = int(data.get('expires_in') or 3600)
            self.access_valid_until = time.time() + max(60, expires_in - 30)
            # A new account login is an explicit request to make this physical
            # appliance available to that account.  Reset the one-time marker
            # even if the same user logs in again after signing out.
            if next_user and next_user != previous_user:
                self.binding_schema_version = 0
            self._binding_status = 'pending'
            self._binding_id = ''
            self._binding_error = ''
            self._binding_last_checked = 0.0
            self._save()

    def refresh(self, force=False, failed_access_token=''):
        # Refresh tokens are single-use and rotated by the cloud server. Keep
        # the complete exchange serialized so concurrent account/catalog reads
        # can never submit the same refresh token twice.
        with self._refresh_lock:
            with self._lock:
                # A request that waited for another refresh should reuse the
                # newly issued access token instead of rotating again.
                if failed_access_token and self.access_token and self.access_token != failed_access_token:
                    return True
                if not force and self.access_token and time.time() < self.access_valid_until:
                    return True
                refresh_token = self.refresh_token
                old_binding_version = self.binding_schema_version
                old_user = self.user_id
            if not refresh_token:
                return False
            try:
                data = self._raw('POST', '/api/v1/auth/refresh', {'refresh_token': refresh_token})
                # An explicit QR/SMS login may have replaced the local session
                # while the network request was in flight. Never overwrite a
                # newer login with the response from the older refresh token.
                with self._lock:
                    if self.refresh_token != refresh_token:
                        return bool(self.access_token or self.refresh_token)
                    # Keep the compare-and-accept atomic. _accept_login uses the
                    # same RLock, so an explicit QR/SMS login that arrives now
                    # waits and then wins after this refresh completes.
                    self._accept_login(data)
                    # Refreshing an existing session must not turn a remote
                    # explicit unbind into a new ownership grant.
                    if self.user_id == old_user:
                        self.binding_schema_version = old_binding_version
                        self._save()
                return True
            except AccountApiError as exc:
                logger.warning('fnOS account refresh rejected: %s', exc)
                # Only an authoritative authentication rejection destroys the
                # saved session. Timeouts/5xx errors keep the refresh token so
                # the user can retry without being randomly signed out.
                if exc.status == 401 or exc.code == 'REFRESH_TOKEN_INVALID':
                    with self._lock:
                        if self.refresh_token == refresh_token:
                            self._clear()
                return False
            except Exception as exc:
                logger.warning('fnOS account refresh temporarily unavailable: %s', exc)
                return False

    def _authorized(self, method, path, body=None, headers=None):
        with self._lock:
            token = self.access_token
            should_refresh = bool(self.refresh_token) and (not token or time.time() >= self.access_valid_until)
        if should_refresh and not self.refresh():
            with self._lock:
                token = self.access_token
                refresh_token = self.refresh_token
                still_expired = not token or time.time() >= self.access_valid_until
            if refresh_token and still_expired:
                raise AccountApiError('AUTH_REFRESH_UNAVAILABLE', '账号会话刷新暂时失败，请稍后重试', 503)
        with self._lock:
            token = self.access_token
        if not token:
            raise AccountApiError('AUTH_REQUIRED', '请先登录 EasyPrinter 账号', 401)
        try:
            return self._raw(method, path, body, bearer=token, headers=headers)
        except AccountApiError as exc:
            if exc.status == 401:
                if self.refresh(force=True, failed_access_token=token):
                    with self._lock:
                        token = self.access_token
                    return self._raw(method, path, body, bearer=token, headers=headers)
                with self._lock:
                    if self.refresh_token:
                        raise AccountApiError('AUTH_REFRESH_UNAVAILABLE', '账号会话刷新暂时失败，请稍后重试', 503)
            raise

    def _device_name(self):
        configured = os.environ.get('EASYPRINTER_DEVICE_NAME', '').strip()
        if configured:
            return configured[:100]
        return ('飞牛NAS-' + os.uname().nodename)[:100] if hasattr(os, 'uname') else '飞牛NAS'

    def _ensure_client_registered(self):
        try:
            base_app.cloud_client.ensure_registered()
        except Exception as exc:
            code = getattr(exc, 'code', 'CLIENT_REGISTER_FAILED')
            raise AccountApiError(code, '飞牛设备尚未注册云服务器：' + str(exc), getattr(exc, 'status', 503) or 503)
        return base_app.cloud_client.status()

    def _binding_from_device_list(self):
        data = self._authorized('GET', '/api/v1/me/devices')
        current_id = cloud_identity.device_id
        for device in data.get('devices') or []:
            if (str(device.get('id') or '') == current_id
                    and str(device.get('status') or 'active').lower() == 'active'):
                return {
                    'status': 'active',
                    'binding_id': str(device.get('binding_id') or ''),
                    'device_id': current_id,
                    'device_name': str(device.get('name') or self._device_name()),
                    'online': bool(device.get('online')),
                    'device_type': str(device.get('device_type') or 'FNOS_NAS'),
                    'platform': str(device.get('platform') or 'fnOS'),
                    'is_default': bool(device.get('is_default')),
                }
        return {'status': 'not_bound', 'binding_id': '', 'device_id': current_id, 'online': False}

    def ensure_current_device_bound(self, force=False):
        """Bind this registered fnOS client to the authenticated account.

        The cloud endpoint validates both the account bearer token and the
        persistent client token, so knowing a device_id alone can never claim a
        NAS.  This method is intentionally called only after an explicit login
        or for the one-time migration from the older buggy fnOS build.
        """
        with self._lock:
            if not (self.access_token or self.refresh_token):
                raise AccountApiError('AUTH_REQUIRED', '请先登录 EasyPrinter 账号', 401)
            if (not force and self.binding_schema_version >= self.BINDING_SCHEMA_VERSION
                    and self._binding_status == 'active'):
                return {
                    'status': 'active', 'binding_id': self._binding_id,
                    'device_id': cloud_identity.device_id, 'synced': True
                }
            self._binding_status = 'syncing'
            self._binding_error = ''
        self._ensure_client_registered()
        try:
            data = self._authorized(
                'POST', '/api/v1/me/devices/bind-current',
                {'device_id': cloud_identity.device_id, 'device_name': self._device_name()},
                headers=self._client_headers())
            try:
                base_app.cloud_client.heartbeat()
            except Exception as heartbeat_exc:
                logger.info('Binding succeeded; immediate heartbeat deferred: %s', heartbeat_exc)
            with self._lock:
                self.binding_schema_version = self.BINDING_SCHEMA_VERSION
                self._binding_status = 'active'
                self._binding_id = str(data.get('binding_id') or '')
                self._binding_error = ''
                self._binding_last_checked = time.time()
                self._save()
            result = dict(data)
            result['status'] = 'active'
            result['synced'] = True
            logger.info('fnOS account device binding active device=%s user=%s',
                        cloud_identity.device_id, self.user_id)
            return result
        except AccountApiError as exc:
            with self._lock:
                self._binding_status = 'failed'
                self._binding_error = f'{exc.code}: {str(exc)}'[:500]
                self._binding_last_checked = time.time()
            raise

    def binding_status(self, allow_migration=True):
        with self._lock:
            has_session = bool(self.access_token or self.refresh_token)
            migration_needed = self.binding_schema_version < self.BINDING_SCHEMA_VERSION
        if not has_session:
            return {'status': 'logged_out', 'device_id': cloud_identity.device_id}
        # Existing installations upgraded from the buggy login-only build get
        # exactly one automatic migration. Once the marker is written, an
        # explicit unbind performed elsewhere is respected and is NOT silently
        # recreated by polling this status endpoint.
        if allow_migration and migration_needed:
            try:
                return self.ensure_current_device_bound(force=True)
            except AccountApiError as exc:
                return {
                    'status': 'failed', 'device_id': cloud_identity.device_id,
                    'error_code': exc.code, 'message': str(exc), 'data': exc.data
                }
        try:
            result = self._binding_from_device_list()
            with self._lock:
                self._binding_status = result.get('status', 'unknown')
                self._binding_id = result.get('binding_id', '')
                self._binding_error = ''
                self._binding_last_checked = time.time()
            return result
        except AccountApiError as exc:
            with self._lock:
                self._binding_status = 'failed'
                self._binding_error = f'{exc.code}: {str(exc)}'[:500]
                self._binding_last_checked = time.time()
            return {
                'status': 'failed', 'device_id': cloud_identity.device_id,
                'error_code': exc.code, 'message': str(exc), 'data': exc.data
            }

    def startup_reconcile(self):
        """One-time repair for sessions created before account/device sync existed."""
        with self._lock:
            if not (self.access_token or self.refresh_token):
                return
            if self.binding_schema_version >= self.BINDING_SCHEMA_VERSION:
                return
        # initialize() starts the cloud client asynchronously; give its first
        # registration a short opportunity and then use register() if needed.
        for _ in range(5):
            if base_app.cloud_client.status().get('online'):
                break
            time.sleep(1)
        try:
            self.ensure_current_device_bound(force=True)
        except Exception as exc:
            logger.warning('fnOS startup account/device binding reconciliation deferred: %s', exc)

    def create_qr_login(self):
        return self._raw('POST', '/api/v1/auth/qr/create', {})

    def poll_qr_login(self, ticket):
        data = self._raw('GET', '/api/v1/auth/qr/poll?ticket=' + requests.utils.quote(ticket, safe=''))
        if str(data.get('status') or '').upper() == 'AUTHORIZED':
            self._accept_login(data)
            try:
                data['device_binding'] = self.ensure_current_device_bound(force=True)
            except AccountApiError as exc:
                # Preserve the authenticated account session so the UI can show
                # a precise device-limit/network error and let the user retry.
                data['device_binding'] = {
                    'status': 'failed', 'device_id': cloud_identity.device_id,
                    'error_code': exc.code, 'message': str(exc), 'data': exc.data
                }
        return data

    def send_sms(self, phone):
        return self._raw('POST', '/api/v1/auth/sms/send', {'phone': phone, 'purpose': 'LOGIN'})

    def verify_sms(self, phone, code):
        data = self._raw('POST', '/api/v1/auth/sms/verify', {'phone': phone, 'code': code})
        self._accept_login(data)
        try:
            data['device_binding'] = self.ensure_current_device_bound(force=True)
        except AccountApiError as exc:
            data['device_binding'] = {
                'status': 'failed', 'device_id': cloud_identity.device_id,
                'error_code': exc.code, 'message': str(exc), 'data': exc.data
            }
        return data

    def logout(self):
        with self._refresh_lock:
            with self._lock:
                access = self.access_token
                refresh = self.refresh_token
            try:
                if access or refresh:
                    self._raw('POST', '/api/v1/auth/logout', {
                        'refresh_token': refresh,
                        'device_id': cloud_identity.device_id
                    }, bearer=access, headers=self._client_headers())
            except Exception as exc:
                logger.warning('Cloud account logout server-side suspend failed; local session will still be cleared: %s', exc)
            self._clear()

    def profile(self):
        return self._authorized('GET', '/api/v1/me')

    def entitlements(self):
        return self._authorized('GET', '/api/v1/me/entitlements')

    def document_entitlement(self):
        data = self._authorized('GET', '/api/v1/document-enhance/entitlement')
        return data.get('entitlement') if isinstance(data.get('entitlement'), dict) else {}

    def status(self):
        with self._lock:
            has_session = bool(self.access_token or self.refresh_token)
            user_id = self.user_id
        if not has_session:
            return {
                'logged_in': False, 'user_id': '',
                'device_binding': {'status': 'logged_out', 'device_id': cloud_identity.device_id}
            }
        try:
            profile = self.profile()
            binding = self.binding_status(allow_migration=True)
            entitlements = []
            document_entitlement = {}
            document_entitlement_error = {}
            try:
                entitlements = self.entitlements().get('entitlements') or []
            except AccountApiError as exc:
                if exc.status == 401:
                    raise
                logger.warning('fnOS legacy entitlement snapshot unavailable: %s', exc)
            except Exception as exc:
                logger.warning('fnOS legacy entitlement snapshot temporarily unavailable: %s', exc)
            try:
                document_entitlement = self.document_entitlement()
            except AccountApiError as exc:
                if exc.status == 401:
                    raise
                logger.warning('fnOS DOCUMENT_ENHANCE entitlement unavailable: %s', exc)
                document_entitlement_error = {'code': exc.code, 'message': str(exc)}
            except Exception as exc:
                logger.warning('fnOS DOCUMENT_ENHANCE entitlement temporarily unavailable: %s', exc)
                document_entitlement_error = {
                    'code': 'DOCUMENT_ENTITLEMENT_UNAVAILABLE',
                    'message': '智能文档权益暂时无法读取'
                }
            return {
                'logged_in': True,
                'user_id': str(profile.get('user_id') or user_id),
                'profile': profile,
                'entitlements': entitlements,
                'document_entitlement': document_entitlement,
                'document_entitlement_error': document_entitlement_error,
                'device_binding': binding,
            }
        except AccountApiError as exc:
            if exc.status == 401:
                self._clear()
                return {
                    'logged_in': False, 'user_id': '',
                    'device_binding': {'status': 'logged_out', 'device_id': cloud_identity.device_id}
                }
            raise

    def catalog(self):
        with self._lock:
            has_session = bool(self.access_token or self.refresh_token)
        loader = self._authorized if has_session else self._raw
        plans = loader('GET', '/api/v1/plans').get('plans') or []
        products = loader('GET', '/api/v1/products').get('products') or []
        visible_products = []
        for product in products:
            if not isinstance(product, dict):
                continue
            sku = str(product.get('sku') or '').strip().upper()
            feature = str(product.get('quota_feature_code') or '').strip().upper()
            if sku.startswith('REMOTE_PRINT_') or feature == 'REMOTE_PRINT':
                continue
            visible_products.append(product)
        return {'plans': plans, 'products': visible_products}

    def orders(self):
        return self._authorized('GET', '/api/v1/orders').get('orders') or []

    def create_order(self, product_id=None, sku=''):
        body = {'idempotency_key': 'FNOS-' + uuid.uuid4().hex}
        if product_id not in (None, ''):
            body['product_id'] = int(product_id)
        elif sku:
            body['sku'] = str(sku)
        else:
            raise AccountApiError('PRODUCT_REQUIRED', '请选择要购买的会员或次数包', 400)
        return self._authorized('POST', '/api/v1/orders', body)

    def order(self, order_no):
        return self._authorized('GET', '/api/v1/orders/' + requests.utils.quote(order_no, safe='')).get('order') or {}

    def cancel_order(self, order_no):
        return self._authorized('POST', '/api/v1/orders/' + requests.utils.quote(order_no, safe='') + '/cancel', {})

    def create_native_payment(self, order_no):
        data = self._authorized('POST', '/api/v1/payments/create', {
            'order_no': order_no,
            'provider': 'WECHAT'
        })
        payment = data.get('payment') if isinstance(data.get('payment'), dict) else {}
        code_url = str(payment.get('code_url') or '')
        if code_url:
            png = qr_service.generate_qr_image(code_url, size=8)
            payment['qrcode_png_base64'] = base64.b64encode(png).decode('ascii')
        return data

    @staticmethod
    def _feedback_image_type(data):
        if data.startswith(b'\xff\xd8'):
            return 'image/jpeg', '.jpg'
        if data.startswith(b'\x89PNG\r\n\x1a\n'):
            return 'image/png', '.png'
        if data.startswith((b'GIF87a', b'GIF89a')):
            return 'image/gif', '.gif'
        return '', ''

    def submit_feedback(self, category, content, contact='', images=None):
        categories = {
            'PRINT': '打印问题',
            'CLOUD': '云打印/小程序',
            'ACCOUNT': '账号与会员',
            'UPDATE': '更新问题',
            'SUGGESTION': '功能建议',
            'OTHER': '其他',
        }
        category = str(category or 'OTHER').strip().upper()
        label = categories.get(category, categories['OTHER'])
        content = str(content or '').strip()
        contact = str(contact or '').strip()
        if not content:
            raise AccountApiError('FEEDBACK_CONTENT_REQUIRED', '请填写问题描述', 400)
        if len(content) > 1900:
            raise AccountApiError('FEEDBACK_CONTENT_TOO_LONG', '问题描述不能超过 1900 字', 400)
        if len(contact) > 255:
            raise AccountApiError('FEEDBACK_CONTACT_TOO_LONG', '联系方式不能超过 255 个字符', 400)

        images = list(images or [])
        if len(images) > 3:
            raise AccountApiError('FEEDBACK_TOO_MANY_IMAGES', '最多只能上传 3 张截图', 400)
        total = 0
        files = []
        for index, item in enumerate(images):
            data = item.get('data') if isinstance(item, dict) else None
            if not isinstance(data, (bytes, bytearray)) or not data:
                continue
            data = bytes(data)
            if len(data) > 6 * 1024 * 1024:
                raise AccountApiError('FEEDBACK_IMAGE_TOO_LARGE', '单张截图不能超过 6MB', 413)
            total += len(data)
            if total > 15 * 1024 * 1024:
                raise AccountApiError('FEEDBACK_IMAGES_TOO_LARGE', '截图总大小不能超过 15MB', 413)
            mime, extension = self._feedback_image_type(data)
            if not mime:
                raise AccountApiError('FEEDBACK_IMAGE_INVALID', '截图仅支持 JPG、PNG 或 GIF', 400)
            files.append((
                'image{}'.format(index),
                ('fnos-feedback-{}{}'.format(index + 1, extension), data, mime)
            ))

        version = str(os.environ.get('EASYPRINTER_VERSION', '') or '1.6.9').strip()
        active_hotfix = str(os.environ.get('EASYPRINTER_ACTIVE_HOTFIX', '') or '').strip()
        if active_hotfix:
            version = '{} / hotfix {}'.format(version, active_hotfix)[:64]
        payload = {
            'content': '[{}] {}'.format(label, content),
            'contact': contact,
            'device_id': str(cloud_identity.device_id or '')[:128],
            'device_name': self._device_name(),
            'version': version[:64],
        }
        try:
            response = self._session.post(
                self._url('/api/v1/feedback'),
                headers={'Accept': 'application/json'},
                data=payload,
                files=files,
                timeout=max(self.timeout, 60))
        except requests.RequestException as exc:
            raise AccountApiError('FEEDBACK_NETWORK_ERROR', '问题反馈暂时无法连接服务器，请稍后重试', 503) from exc
        return self._decode(response)


account_session = CloudAccountSession()


def _ok(data=None):
    return jsonify({'success': True, 'data': data or {}})


def _error(exc):
    if isinstance(exc, AccountApiError):
        status = exc.status if 400 <= exc.status <= 599 else 500
        return jsonify({'success': False, 'error_code': exc.code, 'message': str(exc), 'data': exc.data}), status
    logger.exception('fnOS cloud account API failed')
    return jsonify({'success': False, 'error_code': 'CLOUD_ACCOUNT_ERROR', 'message': str(exc)}), 500


@app.route('/api/cloud/account/status')
@base_app.login_required
def fnos_account_status():
    try:
        return _ok(account_session.status())
    except Exception as exc:
        return _error(exc)


@app.route('/api/cloud/account/bind-current', methods=['POST'])
@base_app.login_required
def fnos_account_bind_current():
    try:
        return _ok(account_session.ensure_current_device_bound(force=True))
    except Exception as exc:
        return _error(exc)


@app.route('/api/cloud/account/qr/create', methods=['POST'])
@base_app.login_required
def fnos_account_qr_create():
    try:
        return _ok(account_session.create_qr_login())
    except Exception as exc:
        return _error(exc)


@app.route('/api/cloud/account/qr/poll')
@base_app.login_required
def fnos_account_qr_poll():
    ticket = request.args.get('ticket', '').strip()
    if not ticket:
        return _error(AccountApiError('INVALID_REQUEST', '缺少扫码登录票据', 400))
    try:
        return _ok(account_session.poll_qr_login(ticket))
    except Exception as exc:
        return _error(exc)


@app.route('/api/cloud/account/sms/send', methods=['POST'])
@base_app.login_required
def fnos_account_sms_send():
    body = request.get_json(silent=True) or {}
    phone = str(body.get('phone') or '').strip()
    try:
        return _ok(account_session.send_sms(phone))
    except Exception as exc:
        return _error(exc)


@app.route('/api/cloud/account/sms/verify', methods=['POST'])
@base_app.login_required
def fnos_account_sms_verify():
    body = request.get_json(silent=True) or {}
    try:
        return _ok(account_session.verify_sms(
            str(body.get('phone') or '').strip(),
            str(body.get('code') or '').strip()))
    except Exception as exc:
        return _error(exc)


@app.route('/api/cloud/account/logout', methods=['POST'])
@base_app.login_required
def fnos_account_logout():
    account_session.logout()
    return _ok({'logged_out': True})


@app.route('/api/cloud/catalog')
@base_app.login_required
def fnos_cloud_catalog():
    try:
        return _ok(account_session.catalog())
    except Exception as exc:
        return _error(exc)


@app.route('/api/cloud/orders', methods=['GET', 'POST'])
@base_app.login_required
def fnos_cloud_orders():
    try:
        if request.method == 'GET':
            return _ok({'orders': account_session.orders()})
        body = request.get_json(silent=True) or {}
        return _ok(account_session.create_order(body.get('product_id'), str(body.get('sku') or '').strip()))
    except Exception as exc:
        return _error(exc)


@app.route('/api/cloud/orders/<order_no>')
@base_app.login_required
def fnos_cloud_order(order_no):
    try:
        return _ok({'order': account_session.order(order_no)})
    except Exception as exc:
        return _error(exc)


@app.route('/api/cloud/orders/<order_no>/pay', methods=['POST'])
@base_app.login_required
def fnos_cloud_order_pay(order_no):
    try:
        return _ok(account_session.create_native_payment(order_no))
    except Exception as exc:
        return _error(exc)


@app.route('/api/cloud/orders/<order_no>/cancel', methods=['POST'])
@base_app.login_required
def fnos_cloud_order_cancel(order_no):
    try:
        return _ok(account_session.cancel_order(order_no))
    except Exception as exc:
        return _error(exc)


@app.route('/api/cloud/feedback', methods=['POST'])
@base_app.login_required
def fnos_cloud_feedback():
    try:
        if request.content_length and request.content_length > 18 * 1024 * 1024:
            raise AccountApiError('FEEDBACK_TOO_LARGE', '反馈内容和截图总大小不能超过 18MB', 413)
        images = []
        for storage in request.files.getlist('images'):
            if not storage or not storage.filename:
                continue
            data = storage.stream.read(6 * 1024 * 1024 + 1)
            if len(data) > 6 * 1024 * 1024:
                raise AccountApiError('FEEDBACK_IMAGE_TOO_LARGE', '单张截图不能超过 6MB', 413)
            images.append({'data': data})
        return _ok(account_session.submit_feedback(
            request.form.get('category', 'OTHER'),
            request.form.get('content', ''),
            request.form.get('contact', ''),
            images))
    except Exception as exc:
        return _error(exc)


if __name__ == '__main__':
    base_app.initialize()
    threading.Thread(target=account_session.startup_reconcile,
                     name='fnos-account-binding-reconcile', daemon=True).start()
    from waitress import serve
    serve(app, host=base_app.config.HOST, port=base_app.config.WEB_PORT, threads=8)

import json
import os
import threading
import time
from urllib.parse import urlsplit

from flask import flash, redirect, request, session

import config


_LOGIN_RESULT_PATHS = {
    '/api/cloud/account/qr/poll',
    '/api/cloud/account/sms/verify',
}
_PUBLIC_PREFIXES = ('/static/', '/mobile/', '/dl/', '/preview/')
_PUBLIC_EXACT = {
    '/login', '/upload', '/api/health', '/api/devices', '/api/print',
    '/api/drivers', '/api/qr.png', '/api/preview',
}
_login_attempt_lock = threading.Lock()
_login_attempts = {}


def _same_origin(origin, host):
    try:
        parsed = urlsplit(str(origin or ''))
        return bool(parsed.scheme in ('http', 'https') and parsed.netloc
                    and parsed.netloc.lower() == str(host or '').lower())
    except Exception:
        return False


def _client_key():
    # Do not trust X-Forwarded-For here: the appliance may be exposed directly
    # and a forged forwarding header would make the brute-force limiter useless.
    return str(request.remote_addr or 'unknown')[:128]


def _login_blocked(key):
    now = time.time()
    with _login_attempt_lock:
        recent = [ts for ts in _login_attempts.get(key, []) if now - ts < 300]
        if recent:
            _login_attempts[key] = recent
        else:
            _login_attempts.pop(key, None)
        return len(recent) >= 10


def _record_login_failure(key):
    now = time.time()
    with _login_attempt_lock:
        recent = [ts for ts in _login_attempts.get(key, []) if now - ts < 300]
        recent.append(now)
        _login_attempts[key] = recent[-20:]


def _clear_login_failures(key):
    with _login_attempt_lock:
        _login_attempts.pop(key, None)


def _strip_login_credentials(response):
    """Never let cloud bearer/refresh credentials cross into browser JS."""
    try:
        payload = response.get_json(silent=True)
    except Exception:
        payload = None
    if not isinstance(payload, dict):
        return response
    data = payload.get('data')
    if not isinstance(data, dict):
        return response
    changed = False
    for key in ('access_token', 'refresh_token', 'token', 'bearer_token'):
        if key in data:
            data.pop(key, None)
            changed = True
    if changed:
        response.set_data(json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode('utf-8'))
        response.content_type = 'application/json; charset=utf-8'
        response.content_length = len(response.get_data())
    return response


def _harden_login_redirect(response):
    location = str(response.headers.get('Location', '') or '').strip()
    if not location:
        return response
    try:
        parsed = urlsplit(location)
        unsafe = bool(parsed.scheme or parsed.netloc or location.startswith('//') or not location.startswith('/'))
    except Exception:
        unsafe = True
    if unsafe:
        response.headers['Location'] = '/'
    return response


def _is_initial_admin_password(username, password):
    return str(username or '').strip() == 'admin' and str(password or '') == 'admin123'


def _upgrade_legacy_admin_password(password):
    if not password:
        return
    try:
        cfg = config.load_config()
        if config.password_hash_needs_upgrade(cfg.get('password_hash', '')):
            cfg['password_hash'] = config.hash_password(password)
            config.save_config(cfg)
    except Exception:
        # Login has already been authenticated by the existing verifier. A
        # failed storage upgrade must not break that successful login.
        pass


def _settings_ui_hardening(response):
    if request.method != 'GET' or request.path != '/settings':
        return response
    ctype = str(response.headers.get('Content-Type', '') or '').lower()
    if 'text/html' not in ctype:
        return response
    try:
        html = response.get_data(as_text=True)
    except Exception:
        return response
    marker = '</body>'
    if marker not in html:
        return response
    first_run = bool(session.get('must_change_admin_password'))
    banner = ''
    if first_run:
        banner = """
<div id="ep-first-security" style="position:relative;margin:0 0 16px;padding:14px 16px;border:1px solid #ffd591;border-radius:10px;background:#fff7e6;color:#7a4b00;line-height:1.6">
  <strong>首次使用必须修改默认管理员密码</strong><br>
  为避免局域网内其他设备使用 admin/admin123 登录，请设置至少 10 位的新密码后再使用管理功能。
</div>"""
    script = f"""
<script id="ep-launch-security-ui">
(function(){{
  var form=document.querySelector('form[action$="/settings"]')||document.querySelector('form');
  var auth=document.getElementById('authen');
  if(auth){{
    auth.checked=true;auth.disabled=true;
    if(auth.parentNode && !auth.parentNode.querySelector('input[data-ep-auth]')){{
      var hidden=document.createElement('input');hidden.type='hidden';hidden.name='auth_enabled';hidden.value='on';hidden.setAttribute('data-ep-auth','1');auth.parentNode.appendChild(hidden);
    }}
    var label=document.querySelector('label[for="authen"]');
    if(label)label.textContent='后台管理员登录认证（正式版强制启用；匿名打印不受影响）';
  }}
  var pwd=document.querySelector('input[name="new_password"]');
  var confirmPwd=document.querySelector('input[name="confirm_password"]');
  if(pwd){{pwd.minLength=10;pwd.placeholder='留空则不修改；新密码至少 10 位';}}
  if(confirmPwd)confirmPwd.minLength=10;
  var settingsGrid=form&&form.querySelector('div[style*="grid-template-columns"]');
  if(settingsGrid && {str(first_run).lower()}) settingsGrid.insertAdjacentHTML('beforebegin',{json.dumps(banner, ensure_ascii=False)});
}})();
</script>
"""
    response.set_data(html.replace(marker, script + marker, 1).encode('utf-8'))
    response.content_length = len(response.get_data())
    return response


def apply_security_hardening(app):
    """Production-safe browser/session defaults for the fnOS Web console.

    Local upload/preview/print endpoints remain available on the trusted LAN.
    Administration is always authenticated; it is deliberately independent of
    whether anonymous LAN printing is enabled.
    """
    app.config['SESSION_COOKIE_HTTPONLY'] = True
    app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
    app.config['SESSION_COOKIE_SECURE'] = str(
        os.environ.get('EASYPRINTER_HTTPS', '')).lower() in ('1', 'true', 'yes', 'on')
    app.config['SESSION_COOKIE_NAME'] = 'easyprinter_fnos_session'
    app.config['PERMANENT_SESSION_LIFETIME'] = 12 * 60 * 60

    # Preview builds allowed administrators to disable all Web authentication.
    # Production keeps anonymous *printing* separate, but never exposes printer,
    # driver, font, log or cloud-account administration without a login.
    try:
        cfg = config.load_config()
        if not cfg.get('auth_enabled', True):
            cfg['auth_enabled'] = True
            config.save_config(cfg)
    except Exception:
        pass

    @app.before_request
    def _fnos_security_request_guard():
        path = request.path or '/'
        if path == '/login' and request.method == 'POST':
            if _login_blocked(_client_key()):
                return ('登录失败次数过多，请稍后再试', 429,
                        {'Content-Type': 'text/plain; charset=utf-8', 'Retry-After': '300'})

        # Defense in depth: even if an old config file says auth_enabled=false,
        # the production runtime does not permit unauthenticated admin access.
        public = path in _PUBLIC_EXACT or any(path.startswith(p) for p in _PUBLIC_PREFIXES)
        if not public and request.method != 'OPTIONS' and not session.get('authenticated'):
            if path.startswith('/api/'):
                return {'success': False, 'error_code': 'AUTH_REQUIRED', 'message': '需要管理员登录'}, 401
            return redirect('/login?next=' + request.path)

        if session.get('must_change_admin_password') and path not in ('/settings', '/logout') \
                and not path.startswith('/static/'):
            if path.startswith('/api/'):
                return {'success': False, 'error_code': 'PASSWORD_CHANGE_REQUIRED',
                        'message': '首次使用请先修改默认管理员密码'}, 403
            return redirect('/settings?first_setup=1')

        if path == '/settings' and request.method == 'POST' and session.get('authenticated'):
            if request.form.get('auth_enabled') != 'on':
                flash('正式版后台管理员登录认证不能关闭；匿名局域网打印仍可独立使用。', 'error')
                return redirect('/settings')
            new_password = str(request.form.get('new_password', '') or '')
            confirm = str(request.form.get('confirm_password', '') or '')
            if session.get('must_change_admin_password') and not new_password:
                flash('首次使用必须修改默认管理员密码。', 'error')
                return redirect('/settings?first_setup=1')
            if new_password:
                weak = (len(new_password) < 10 or new_password == str(request.form.get('new_username', '') or '')
                        or new_password.lower() in {'admin123', '1234567890', 'password123', 'easyprinter'})
                if weak:
                    flash('新密码至少 10 位，且不能使用默认密码、用户名或常见弱密码。', 'error')
                    return redirect('/settings')
                if new_password != confirm:
                    flash('两次输入的新密码不一致。', 'error')
                    return redirect('/settings')

        if request.method not in ('POST', 'PUT', 'PATCH', 'DELETE'):
            return None
        # Cookie-authenticated administration is protected from cross-site
        # state changes. Public LAN printing uses separate unauthenticated paths.
        if not session.get('authenticated'):
            return None
        fetch_site = str(request.headers.get('Sec-Fetch-Site', '') or '').lower()
        if fetch_site in ('cross-site', 'none'):
            return {'success': False, 'error_code': 'CROSS_SITE_REQUEST_BLOCKED',
                    'message': '跨站请求已被拒绝'}, 403
        origin = str(request.headers.get('Origin', '') or '').strip()
        if origin and not _same_origin(origin, request.host):
            return {'success': False, 'error_code': 'ORIGIN_MISMATCH',
                    'message': '请求来源与当前飞牛设备不一致'}, 403
        return None

    @app.after_request
    def _fnos_security_response(response):
        response.headers.setdefault('X-Content-Type-Options', 'nosniff')
        response.headers.setdefault('X-Frame-Options', 'SAMEORIGIN')
        response.headers.setdefault('Referrer-Policy', 'same-origin')
        response.headers.setdefault('Permissions-Policy', 'camera=(), microphone=(), geolocation=()')
        response.headers.setdefault(
            'Content-Security-Policy',
            "default-src 'self'; img-src 'self' data: blob:; style-src 'self' 'unsafe-inline'; "
            "script-src 'self' 'unsafe-inline'; connect-src 'self'; frame-src 'self' blob:; "
            "object-src 'none'; base-uri 'self'; frame-ancestors 'self'; form-action 'self'")
        if request.path.startswith('/api/cloud/account/') or request.path == '/login':
            response.headers['Cache-Control'] = 'no-store, max-age=0'
            response.headers['Pragma'] = 'no-cache'
        if request.path in _LOGIN_RESULT_PATHS:
            response = _strip_login_credentials(response)
        if request.path == '/login' and request.method == 'POST':
            key = _client_key()
            if session.get('authenticated'):
                session.permanent = True
                _clear_login_failures(key)
                supplied_password = str(request.form.get('password', '') or '')
                supplied_user = str(request.form.get('username', '') or '').strip()
                _upgrade_legacy_admin_password(supplied_password)
                if _is_initial_admin_password(supplied_user, supplied_password):
                    session['must_change_admin_password'] = True
                    response.headers['Location'] = '/settings?first_setup=1'
                response = _harden_login_redirect(response)
            elif response.status_code < 500:
                _record_login_failure(key)
        if request.path == '/settings' and request.method == 'POST' \
                and session.get('authenticated') and 300 <= response.status_code < 400:
            new_password = str(request.form.get('new_password', '') or '')
            if new_password and len(new_password) >= 10:
                session.pop('must_change_admin_password', None)
        response = _settings_ui_hardening(response)
        return response

    return app

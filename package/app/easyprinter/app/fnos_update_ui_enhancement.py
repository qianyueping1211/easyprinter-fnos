"""Authenticated update overview + interactive fnOS update UI injection."""

import json
import os
import re
from urllib.parse import quote

from flask import jsonify, request, session

_APPLIED_ATTR = '_easyprinter_update_ui_enhancement_applied'
_STATIC_ATTR_RE = re.compile(r'(\b(?:href|src)=["\'])(/static/[^"\']+)(["\'])', re.IGNORECASE)
_STATIC_VERSION_RE = re.compile(r'([?&])v=[^&#]*', re.IGNORECASE)


def _overview(manager):
    status = manager.status()
    try:
        latest = manager.check(force=False)
        error = ''
    except Exception as exc:
        latest = {}
        error = str(exc)[:400]
    return {
        'latest': latest if isinstance(latest, dict) else {},
        'status': status if isinstance(status, dict) else {},
        'error': error,
    }


def _asset_revision():
    """Return a cache key that changes with the active persistent hotfix.

    Prefer the durable hotfix manifest instead of EASYPRINTER_ACTIVE_HOTFIX so
    rollback-to-base cannot inherit a stale environment value across execv().
    """
    base_version = str(os.environ.get('EASYPRINTER_VERSION', '') or '1.6.9').strip()
    data_dir = str(os.environ.get('DATA_DIR', '/data') or '/data')
    manifest_path = os.path.join(data_dir, 'update', 'hotfix', 'current', 'manifest.json')
    try:
        with open(manifest_path, 'r', encoding='utf-8') as handle:
            manifest = json.load(handle)
        if isinstance(manifest, dict):
            hotfix_version = str(manifest.get('hotfix_version') or manifest.get('version') or '').strip()
            if hotfix_version:
                return hotfix_version
    except Exception:
        pass
    return base_version


def _version_static_url(url, revision):
    token = quote(str(revision or ''), safe='._-')
    if _STATIC_VERSION_RE.search(url):
        return _STATIC_VERSION_RE.sub(lambda match: match.group(1) + 'v=' + token, url, count=1)
    return url + ('&' if '?' in url else '?') + 'v=' + token


def _rewrite_static_asset_urls(html, revision):
    """Attach the active release/hotfix revision to local static assets."""
    return _STATIC_ATTR_RE.sub(
        lambda match: match.group(1) + _version_static_url(match.group(2), revision) + match.group(3),
        html,
    )


def apply_update_ui_enhancement(app, update_module):
    """Add update UI helpers without changing the updater or print pipeline."""
    if getattr(app, _APPLIED_ATTR, False):
        return
    setattr(app, _APPLIED_ATTR, True)

    # The runtime process is reloaded after every hotfix/rollback. Reading the
    # persistent manifest here gives every new process a deterministic static
    # asset cache key while keeping the Docker base version unchanged.
    asset_revision = _asset_revision()
    app.jinja_env.globals['ASSET_VERSION'] = asset_revision

    @app.get('/api/system/update/overview')
    def fnos_update_overview():
        manager = getattr(update_module, 'update_manager', None)
        if manager is None:
            return jsonify({
                'success': False,
                'error_code': 'UPDATE_MANAGER_NOT_READY',
                'message': '更新管理器尚未初始化',
            }), 503
        return jsonify({'success': True, 'data': _overview(manager)})

    @app.after_request
    def inject_update_controller(response):
        if request.method != 'GET':
            return response
        content_type = str(response.headers.get('Content-Type', '') or '').lower()
        if 'text/html' not in content_type or response.direct_passthrough:
            return response
        try:
            original_html = response.get_data(as_text=True)
        except Exception:
            return response

        # Cache-bust every local CSS/JS/image reference, including standalone
        # login and local-print pages that do not extend base.html. Existing
        # ?v= values are replaced rather than duplicated.
        html = _rewrite_static_asset_urls(original_html, asset_revision)

        marker = '</body>'
        if session.get('authenticated') and marker in html and 'fnos_update_progress.js' not in html:
            script = '<script src="/static/js/fnos_update_progress.js?v={}"></script>'.format(
                quote(asset_revision, safe='._-'))
            html = html.replace(marker, script + marker, 1)

        if html != original_html:
            response.set_data(html.encode('utf-8'))
            response.content_length = len(response.get_data())
        return response

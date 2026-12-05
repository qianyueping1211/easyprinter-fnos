import compileall
import hashlib
import json
import os
import re
import shutil
import sys
import threading
import time
import uuid
import zipfile
from pathlib import PurePosixPath
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import requests
from flask import jsonify

from hotfix_bootstrap import APP_DIR, CURRENT_DIR, CURRENT_FILES, CURRENT_MANIFEST, HOTFIX_ROOT, apply_persistent_hotfix, safe_hotfix_path
from hotfix_bootstrap import BUNDLED_HOTFIX_VERSION, hotfix_is_bundled

DATA_DIR = os.environ.get('DATA_DIR', '/data')
UPDATE_ROOT = os.path.join(DATA_DIR, 'update')
DOWNLOAD_DIR = os.path.join(UPDATE_ROOT, 'downloads')
BACKUP_DIR = os.path.join(HOTFIX_ROOT, 'backups')
STAGING_DIR = os.path.join(HOTFIX_ROOT, 'staging')
STATE_PATH = os.path.join(UPDATE_ROOT, 'state.json')
DOCKER_REQUEST_PATH = os.path.join(UPDATE_ROOT, 'docker-update.request')
DOCKER_RESULT_PATH = os.path.join(UPDATE_ROOT, 'docker-update-result.json')
OFFICIAL_IMAGE_PREFIX = 'crpi-w8490stl5bb8lx5u.cn-beijing.personal.cr.aliyuncs.com/easyprinter/easyprinter:'
MAX_HOTFIX_DOWNLOAD = 50 * 1024 * 1024
MAX_HOTFIX_UNPACKED = 120 * 1024 * 1024

IDENTITY_PATH = os.path.join(DATA_DIR, 'cloud', 'identity.json')


def _read_device_id():
    """Return the persistent device_id from CloudIdentity, or '' if absent.

    Reads the existing /data/cloud/identity.json directly so we never trigger
    CloudIdentity's create-on-miss behaviour. Only device_id is exposed; the
    client_token, device_uuid and account fields are never sent on the update
    channel.
    """
    data = _read_json(IDENTITY_PATH, {})
    if isinstance(data, dict):
        value = str(data.get('device_id') or '').strip()
        if value:
            return value
    return ''


def _append_device_id_to_url(url, device_id):
    """Append device_id as a query parameter, preserving existing params.

    - Existing query parameters are kept intact.
    - A pre-existing device_id entry is replaced (no duplication).
    - An empty device_id returns the URL unchanged, keeping legacy behaviour.
    """
    device_id = str(device_id or '').strip()
    if not device_id:
        return str(url)
    parsed = urlsplit(str(url))
    pairs = parse_qsl(parsed.query, keep_blank_values=True)
    pairs = [(k, v) for k, v in pairs if k != 'device_id']
    pairs.append(('device_id', device_id))
    query = urlencode(pairs)
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, query, parsed.fragment))


def _sha256(path):
    digest = hashlib.sha256()
    with open(path, 'rb') as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def _atomic_json(path, payload, mode=0o600):
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    tmp = path + '.tmp-' + uuid.uuid4().hex[:8]
    with open(tmp, 'w', encoding='utf-8') as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
        handle.flush()
        os.fsync(handle.fileno())
    os.chmod(tmp, mode)
    os.replace(tmp, path)


def _read_json(path, default=None):
    try:
        with open(path, 'r', encoding='utf-8') as handle:
            data = json.load(handle)
        return data
    except Exception:
        return {} if default is None else default


def _version_tuple(value):
    nums = re.findall(r'\d+', str(value or ''))
    return tuple(int(part) for part in nums[:4]) or (0,)


def _version_gt(left, right):
    a, b = list(_version_tuple(left)), list(_version_tuple(right))
    length = max(len(a), len(b))
    a += [0] * (length - len(a))
    b += [0] * (length - len(b))
    return tuple(a) > tuple(b)


class FnosUpdateError(RuntimeError):
    def __init__(self, code, message, status=400):
        super().__init__(message)
        self.code = code
        self.status = status


class FnosUpdateManager:
    def __init__(self, base_app):
        self.base_app = base_app
        self.base_version = str(os.environ.get('EASYPRINTER_VERSION', '') or '1.6.9').strip()
        self.channel = str(os.environ.get('EASYPRINTER_UPDATE_CHANNEL', 'stable') or 'stable').strip()
        self.api_base = str(os.environ.get('EASYPRINTER_CLOUD_API_URL', 'https://api.ccwl.net.cn')).rstrip('/')
        self.manifest_url = str(os.environ.get('EASYPRINTER_FNOS_UPDATE_URL', '') or '').strip() or (self.api_base + '/api/v1/fnos/updates/latest?channel=' + self.channel)
        base_host = (urlsplit(self.api_base).hostname or '').lower()
        allowed = {base_host} if base_host else set()
        for item in str(os.environ.get('EASYPRINTER_UPDATE_ALLOWED_HOSTS', '') or '').split(','):
            if item.strip():
                allowed.add(item.strip().lower())
        self.allowed_hosts = allowed
        self.timeout = max(5, int(os.environ.get('EASYPRINTER_CLOUD_TIMEOUT_SECONDS', '20') or 20))
        self.check_interval = max(900, int(os.environ.get('EASYPRINTER_UPDATE_CHECK_SECONDS', '21600') or 21600))
        self.auto_hotfix = str(os.environ.get('EASYPRINTER_AUTO_HOTFIX', '')).lower() in ('1', 'true', 'yes', 'on')
        self.auto_docker = str(os.environ.get('EASYPRINTER_AUTO_DOCKER_UPDATE', '')).lower() in ('1', 'true', 'yes', 'on')
        self._lock = threading.RLock()
        self._latest = None
        self._last_check = 0.0
        self._last_error = ''
        self._monitor_started = False
        for directory in (UPDATE_ROOT, DOWNLOAD_DIR, BACKUP_DIR, STAGING_DIR):
            os.makedirs(directory, mode=0o700, exist_ok=True)
            try:
                os.chmod(directory, 0o700)
            except OSError:
                pass

    def _device_id(self):
        return _read_device_id()

    def _manifest_request_url(self):
        return _append_device_id_to_url(self.manifest_url, self._device_id())

    def _state(self):
        data = _read_json(STATE_PATH, {})
        return data if isinstance(data, dict) else {}

    def _save_state(self, **updates):
        state = self._state()
        state.update(updates)
        state['base_version'] = self.base_version
        state['updated_at'] = time.strftime('%Y-%m-%d %H:%M:%S')
        _atomic_json(STATE_PATH, state)
        return state

    def _validate_https_url(self, url):
        parsed = urlsplit(str(url or ''))
        host = (parsed.hostname or '').lower()
        if parsed.scheme != 'https' or not host or host not in self.allowed_hosts:
            raise FnosUpdateError('UPDATE_URL_UNTRUSTED', '更新包必须来自已允许的 HTTPS 官方域名', 409)
        return str(url)

    def _request_json(self, url):
        self._validate_https_url(url)
        response = requests.get(url, timeout=self.timeout, allow_redirects=False,
                                headers={'User-Agent': 'EasyPrinter-fnOS-Updater/' + self.base_version,
                                         'Accept': 'application/json'})
        if response.status_code >= 400:
            raise FnosUpdateError('UPDATE_CHECK_FAILED', '更新服务器返回 HTTP {}'.format(response.status_code), 502)
        try:
            payload = response.json()
        except Exception:
            raise FnosUpdateError('UPDATE_RESPONSE_INVALID', '更新服务器返回的数据不是有效 JSON', 502)
        if not isinstance(payload, dict):
            raise FnosUpdateError('UPDATE_RESPONSE_INVALID', '更新服务器返回格式错误', 502)
        if payload.get('code') not in (None, 0, '0'):
            raise FnosUpdateError(str(payload.get('error_code') or payload.get('code')),
                                  str(payload.get('message') or '检查更新失败'), 502)
        data = payload.get('data') if isinstance(payload.get('data'), dict) else payload
        return data

    def check(self, force=False):
        with self._lock:
            if not force and self._latest is not None and time.time() - self._last_check < 60:
                return self._decorate_latest(dict(self._latest))
            try:
                data = self._request_json(self._manifest_request_url())
                if not isinstance(data, dict):
                    data = {'available': False}
                self._latest = data
                self._last_check = time.time()
                self._last_error = ''
                self._save_state(last_check=time.strftime('%Y-%m-%d %H:%M:%S'), last_check_error='')
                return self._decorate_latest(dict(data))
            except Exception as exc:
                self._last_check = time.time()
                self._last_error = str(exc)
                self._save_state(last_check=time.strftime('%Y-%m-%d %H:%M:%S'), last_check_error=str(exc)[:500])
                raise

    def _decorate_latest(self, data):
        state = self._state()
        remote_version = str(data.get('version') or '')
        docker = data.get('docker') if isinstance(data.get('docker'), dict) else {}
        hotfix = data.get('hotfix') if isinstance(data.get('hotfix'), dict) else {}
        active_hotfix = str(state.get('active_hotfix') or os.environ.get('EASYPRINTER_ACTIVE_HOTFIX', '') or '')
        data['local'] = {
            'base_version': self.base_version,
            'bundled_hotfix': BUNDLED_HOTFIX_VERSION,
            'active_hotfix': active_hotfix,
            'channel': self.channel,
        }
        data['docker_update_available'] = bool(docker.get('available')) and bool(remote_version) and _version_gt(remote_version, self.base_version)
        hotfix_version = str(hotfix.get('version') or '')
        data['hotfix_update_available'] = bool(hotfix.get('available')) and bool(hotfix_version) and hotfix_version != active_hotfix and not hotfix_is_bundled(hotfix_version)
        return data

    def _busy_reason(self):
        try:
            processing = str(self.base_app.cloud_client.status().get('processing_job') or '')
            if processing:
                return '云打印任务 {} 正在处理中'.format(processing)
        except Exception:
            pass
        try:
            jobs = self.base_app.cups_mgr.get_jobs(which='not-completed')
            if jobs:
                return 'CUPS 仍有 {} 个未完成打印任务'.format(len(jobs))
        except Exception:
            pass
        return ''

    def status(self):
        state = self._state()
        docker_result = _read_json(DOCKER_RESULT_PATH, {})
        current_manifest = _read_json(CURRENT_MANIFEST, {})
        return {
            'base_version': self.base_version,
            'bundled_hotfix': BUNDLED_HOTFIX_VERSION,
            'active_hotfix': str(current_manifest.get('hotfix_version') or state.get('active_hotfix') or ''),
            'channel': self.channel,
            'last_check': state.get('last_check', ''),
            'last_check_error': state.get('last_check_error', ''),
            'rollback_available': self._backup_matches_image(str(state.get('rollback_backup') or '')),
            'docker_request_pending': os.path.exists(DOCKER_REQUEST_PATH),
            'docker_result': docker_result if isinstance(docker_result, dict) else {},
            'busy_reason': self._busy_reason(),
            'auto_hotfix': self.auto_hotfix,
            'auto_docker': self.auto_docker,
        }

    def _download_hotfix(self, hotfix):
        url = self._validate_https_url(hotfix.get('url'))
        expected_sha = str(hotfix.get('sha256') or '').lower()
        expected_size = int(hotfix.get('size') or 0)
        if not re.fullmatch(r'[0-9a-f]{64}', expected_sha):
            raise FnosUpdateError('HOTFIX_HASH_REQUIRED', '热更新包缺少有效 SHA-256，拒绝安装', 409)
        if expected_size < 1 or expected_size > MAX_HOTFIX_DOWNLOAD:
            raise FnosUpdateError('HOTFIX_SIZE_INVALID', '热更新包大小无效或超过 50MB', 409)
        target = os.path.join(DOWNLOAD_DIR, 'hotfix-' + uuid.uuid4().hex + '.zip')
        response = requests.get(url, timeout=max(self.timeout, 60), stream=True, allow_redirects=False,
                                headers={'User-Agent': 'EasyPrinter-fnOS-Updater/' + self.base_version})
        if response.status_code >= 400:
            response.close()
            raise FnosUpdateError('HOTFIX_DOWNLOAD_FAILED', '热更新包下载失败 HTTP {}'.format(response.status_code), 502)
        digest = hashlib.sha256()
        size = 0
        try:
            with open(target, 'wb') as handle:
                for chunk in response.iter_content(256 * 1024):
                    if not chunk:
                        continue
                    size += len(chunk)
                    if size > MAX_HOTFIX_DOWNLOAD:
                        raise FnosUpdateError('HOTFIX_TOO_LARGE', '热更新包超过 50MB 限制', 409)
                    handle.write(chunk)
                    digest.update(chunk)
        finally:
            response.close()
        if size != expected_size or digest.hexdigest() != expected_sha:
            try:
                os.remove(target)
            except OSError:
                pass
            raise FnosUpdateError('HOTFIX_VERIFY_FAILED', '热更新包大小或 SHA-256 校验失败', 409)
        return target

    def _verify_and_stage(self, package, remote_hotfix):
        stage = os.path.join(STAGING_DIR, uuid.uuid4().hex)
        files_dir = os.path.join(stage, 'files')
        os.makedirs(files_dir, mode=0o700)
        with zipfile.ZipFile(package, 'r') as archive:
            try:
                manifest = json.loads(archive.read('manifest.json').decode('utf-8'))
            except Exception:
                raise FnosUpdateError('HOTFIX_MANIFEST_INVALID', '热更新 ZIP 缺少有效 manifest.json', 409)
            if not isinstance(manifest, dict) or not isinstance(manifest.get('files'), list):
                raise FnosUpdateError('HOTFIX_MANIFEST_INVALID', '热更新 manifest 格式错误', 409)
            remote_version = str(remote_hotfix.get('version') or '')
            package_version = str(manifest.get('hotfix_version') or manifest.get('version') or '')
            if not remote_version or package_version != remote_version:
                raise FnosUpdateError('HOTFIX_VERSION_MISMATCH', '热更新包版本与云端发布清单不一致', 409)
            min_base = str(manifest.get('minimum_base_version') or remote_hotfix.get('minimum_base_version') or '')
            max_base = str(manifest.get('maximum_base_version') or remote_hotfix.get('maximum_base_version') or '')
            if min_base and _version_gt(min_base, self.base_version):
                raise FnosUpdateError('HOTFIX_BASE_TOO_OLD', '当前 Docker 基础版本过旧，请先更新 Docker 镜像', 409)
            if max_base and _version_gt(self.base_version, max_base):
                raise FnosUpdateError('HOTFIX_BASE_TOO_NEW', '该热更新不适用于当前 Docker 基础版本', 409)

            total_unpacked = 0
            info_map = {info.filename.replace('\\', '/'): info for info in archive.infolist()}
            verified_entries = []
            seen = set()
            for entry in manifest['files']:
                if not isinstance(entry, dict):
                    raise FnosUpdateError('HOTFIX_MANIFEST_INVALID', '热更新文件项格式错误', 409)
                relative = safe_hotfix_path(entry.get('path'))
                expected = str(entry.get('sha256') or '').lower()
                if not relative or not re.fullmatch(r'[0-9a-f]{64}', expected) or relative in seen:
                    raise FnosUpdateError('HOTFIX_PATH_UNSAFE', '热更新包含不允许的文件路径或哈希', 409)
                seen.add(relative)
                info = info_map.get(relative)
                if info is None or info.is_dir():
                    raise FnosUpdateError('HOTFIX_FILE_MISSING', '热更新包缺少文件：' + relative, 409)
                mode = (info.external_attr >> 16) & 0o170000
                if mode == 0o120000:
                    raise FnosUpdateError('HOTFIX_SYMLINK_BLOCKED', '热更新包不能包含符号链接', 409)
                total_unpacked += int(info.file_size or 0)
                if total_unpacked > MAX_HOTFIX_UNPACKED:
                    raise FnosUpdateError('HOTFIX_UNPACKED_TOO_LARGE', '热更新解压后超过 120MB 限制', 409)
                destination = os.path.join(files_dir, *PurePosixPath(relative).parts)
                os.makedirs(os.path.dirname(destination), exist_ok=True)
                digest = hashlib.sha256()
                with archive.open(info, 'r') as src, open(destination, 'wb') as dst:
                    while True:
                        chunk = src.read(256 * 1024)
                        if not chunk:
                            break
                        dst.write(chunk)
                        digest.update(chunk)
                if digest.hexdigest() != expected:
                    raise FnosUpdateError('HOTFIX_FILE_HASH_FAILED', '热更新文件校验失败：' + relative, 409)
                verified_entries.append({'path': relative, 'sha256': expected})

        manifest['files'] = verified_entries
        _atomic_json(os.path.join(stage, 'manifest.json'), manifest)
        return stage, manifest

    def _backup_current_targets(self, entries):
        backup = os.path.join(BACKUP_DIR, time.strftime('%Y%m%d-%H%M%S') + '-' + uuid.uuid4().hex[:8])
        files_dir = os.path.join(backup, 'files')
        os.makedirs(files_dir, mode=0o700)
        records = []
        for entry in entries:
            relative = entry['path']
            source = os.path.join(APP_DIR, *PurePosixPath(relative).parts)
            existed = os.path.isfile(source)
            if existed:
                destination = os.path.join(files_dir, *PurePosixPath(relative).parts)
                os.makedirs(os.path.dirname(destination), exist_ok=True)
                shutil.copy2(source, destination)
            records.append({'path': relative, 'existed': existed})
        if os.path.isdir(CURRENT_DIR):
            shutil.copytree(CURRENT_DIR, os.path.join(backup, 'previous_overlay'))
        _atomic_json(os.path.join(backup, 'backup_manifest.json'),
                     {'files': records, 'bundled_hotfix': BUNDLED_HOTFIX_VERSION})
        return backup

    def _backup_matches_image(self, backup):
        if not backup or not os.path.isdir(backup):
            return False
        manifest = _read_json(os.path.join(backup, 'backup_manifest.json'), {})
        return isinstance(manifest, dict) and manifest.get('bundled_hotfix', '') == BUNDLED_HOTFIX_VERSION

    def _install_current_overlay(self, stage):
        incoming = CURRENT_DIR + '.incoming-' + uuid.uuid4().hex[:8]
        if os.path.exists(incoming):
            shutil.rmtree(incoming, ignore_errors=True)
        shutil.copytree(stage, incoming)
        old = CURRENT_DIR + '.old-' + uuid.uuid4().hex[:8]
        if os.path.isdir(CURRENT_DIR):
            os.replace(CURRENT_DIR, old)
        try:
            os.replace(incoming, CURRENT_DIR)
        except Exception:
            if os.path.isdir(old):
                os.replace(old, CURRENT_DIR)
            raise
        shutil.rmtree(old, ignore_errors=True)

    def _restore_backup(self, backup):
        if not self._backup_matches_image(backup):
            raise FnosUpdateError('ROLLBACK_IMAGE_MISMATCH', '回滚点来自旧镜像，请通过 Docker 镜像回滚；旧备份已保留', 409)
        manifest = _read_json(os.path.join(backup, 'backup_manifest.json'), {})
        for item in manifest.get('files') or []:
            relative = safe_hotfix_path(item.get('path'))
            if not relative:
                continue
            target = os.path.join(APP_DIR, *PurePosixPath(relative).parts)
            if item.get('existed'):
                source = os.path.join(backup, 'files', *PurePosixPath(relative).parts)
                if os.path.isfile(source):
                    os.makedirs(os.path.dirname(target), exist_ok=True)
                    shutil.copy2(source, target)
            else:
                try:
                    os.remove(target)
                except OSError:
                    pass
        shutil.rmtree(CURRENT_DIR, ignore_errors=True)
        previous = os.path.join(backup, 'previous_overlay')
        if os.path.isdir(previous):
            shutil.copytree(previous, CURRENT_DIR)
        try:
            apply_persistent_hotfix()
        except Exception:
            pass

    def apply_hotfix(self):
        with self._lock:
            busy = self._busy_reason()
            if busy:
                raise FnosUpdateError('UPDATE_BUSY', '当前有打印任务，完成后再更新：' + busy, 409)
            latest = self.check(force=True)
            hotfix = latest.get('hotfix') if isinstance(latest.get('hotfix'), dict) else {}
            if not hotfix.get('available'):
                raise FnosUpdateError('HOTFIX_NOT_AVAILABLE', '云端当前没有可安装的热更新', 409)
            remote_version = str(hotfix.get('version') or '')
            if hotfix_is_bundled(remote_version):
                return {'updated': False, 'message': '当前镜像已内置此修复，无需安装热更新',
                        'version': BUNDLED_HOTFIX_VERSION}
            active = str(self.status().get('active_hotfix') or '')
            if remote_version and remote_version == active:
                return {'updated': False, 'message': '当前已是最新热更新', 'version': active}
            package = self._download_hotfix(hotfix)
            stage = backup = None
            try:
                stage, manifest = self._verify_and_stage(package, hotfix)
                backup = self._backup_current_targets(manifest['files'])
                self._install_current_overlay(stage)
                apply_persistent_hotfix()
                if not compileall.compile_dir(APP_DIR, quiet=1, force=True):
                    raise FnosUpdateError('HOTFIX_PYTHON_INVALID', '热更新后的 Python 语法检查失败，已准备回滚', 409)
                self._save_state(active_hotfix=remote_version, rollback_backup=backup,
                                 last_hotfix_result='success', last_hotfix_error='')
                self.schedule_reload()
                return {'updated': True, 'version': remote_version, 'reload_scheduled': True,
                        'message': '热更新已安装，服务正在重新加载；CUPS 打印服务不会重启'}
            except Exception as exc:
                if backup:
                    self._restore_backup(backup)
                self._save_state(last_hotfix_result='failed', last_hotfix_error=str(exc)[:500])
                raise
            finally:
                if stage:
                    shutil.rmtree(stage, ignore_errors=True)
                try:
                    os.remove(package)
                except OSError:
                    pass

    def rollback_hotfix(self):
        with self._lock:
            busy = self._busy_reason()
            if busy:
                raise FnosUpdateError('UPDATE_BUSY', '当前有打印任务，完成后再回滚：' + busy, 409)
            state = self._state()
            backup = str(state.get('rollback_backup') or '')
            if not backup or not os.path.isdir(backup):
                raise FnosUpdateError('ROLLBACK_NOT_AVAILABLE', '没有可用的热更新回滚点', 409)
            self._restore_backup(backup)
            previous_manifest = _read_json(CURRENT_MANIFEST, {})
            previous_version = str(previous_manifest.get('hotfix_version') or previous_manifest.get('version') or '')
            if not compileall.compile_dir(APP_DIR, quiet=1, force=True):
                raise FnosUpdateError('ROLLBACK_VERIFY_FAILED', '回滚后 Python 语法检查失败，请使用 Docker 整包更新恢复', 500)
            self._save_state(active_hotfix=previous_version, rollback_backup='',
                             last_hotfix_result='rolled_back', last_hotfix_error='')
            self.schedule_reload()
            return {'rolled_back': True, 'version': previous_version, 'reload_scheduled': True}

    def request_docker_update(self):
        with self._lock:
            busy = self._busy_reason()
            if busy:
                raise FnosUpdateError('UPDATE_BUSY', '当前有打印任务，完成后再更新 Docker：' + busy, 409)
            latest = self.check(force=True)
            docker = latest.get('docker') if isinstance(latest.get('docker'), dict) else {}
            version = str(latest.get('version') or '')
            image = str(docker.get('image') or '')
            digest = str(docker.get('digest') or '').lower()
            if not docker.get('available') or not version or not _version_gt(version, self.base_version):
                raise FnosUpdateError('DOCKER_UPDATE_NOT_AVAILABLE', '当前没有更高版本的 Docker 镜像', 409)
            if not image.startswith(OFFICIAL_IMAGE_PREFIX) or not re.fullmatch(r'[A-Za-z0-9._:/-]+', image):
                raise FnosUpdateError('DOCKER_IMAGE_UNTRUSTED', '云端返回的 Docker 镜像地址不在官方仓库', 409)
            if not re.fullmatch(r'sha256:[0-9a-f]{64}', digest):
                raise FnosUpdateError('DOCKER_DIGEST_REQUIRED', 'Docker 在线更新必须发布不可变镜像 digest', 409)
            tmp = DOCKER_REQUEST_PATH + '.tmp'
            with open(tmp, 'w', encoding='utf-8') as handle:
                # Host updater parses, validates and never `source`s this file.
                handle.write('VERSION={}\n'.format(version))
                handle.write('IMAGE={}\n'.format(image))
                handle.write('DIGEST={}\n'.format(digest))
                handle.write('REQUESTED_AT={}\n'.format(int(time.time())))
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(tmp, 0o600)
            os.replace(tmp, DOCKER_REQUEST_PATH)
            self._save_state(last_docker_request=version)
            return {'requested': True, 'version': version, 'image': image,
                    'message': 'Docker 更新请求已提交给 fnOS 宿主机更新器；成功后容器会自动重建，/data 数据保持不变'}

    def schedule_reload(self, delay=1.2):
        def _reload():
            time.sleep(delay)
            try:
                os.chdir(APP_DIR)
                os.execv(sys.executable, [sys.executable, '-u', os.path.join(APP_DIR, 'runtime_entry.py')])
            except Exception:
                os._exit(75)
        threading.Thread(target=_reload, name='fnos-hotfix-reload', daemon=True).start()

    def start_monitor(self):
        if self._monitor_started:
            return
        self._monitor_started = True
        def _loop():
            while True:
                try:
                    latest = self.check(force=True)
                    if self.auto_hotfix and latest.get('hotfix_update_available') and not self._busy_reason():
                        self.apply_hotfix()
                    elif self.auto_docker and latest.get('docker_update_available') and not self._busy_reason():
                        self.request_docker_update()
                except Exception as exc:
                    self._last_error = str(exc)
                time.sleep(self.check_interval)
        threading.Thread(target=_loop, name='fnos-update-monitor', daemon=True).start()


update_manager = None


def register_fnos_update_routes(app, base_app):
    global update_manager
    if update_manager is None:
        update_manager = FnosUpdateManager(base_app)

    def _ok(data):
        return jsonify({'success': True, 'data': data})

    def _run(action):
        try:
            return _ok(action())
        except FnosUpdateError as exc:
            return jsonify({'success': False, 'error_code': exc.code, 'message': str(exc)}), exc.status
        except Exception as exc:
            return jsonify({'success': False, 'error_code': 'UPDATE_INTERNAL_ERROR', 'message': str(exc)}), 500

    @app.route('/api/system/update/status')
    def fnos_update_status():
        return _ok(update_manager.status())

    @app.route('/api/system/update/check', methods=['POST'])
    def fnos_update_check():
        return _run(lambda: update_manager.check(force=True))

    @app.route('/api/system/update/hotfix/apply', methods=['POST'])
    def fnos_update_hotfix_apply():
        return _run(update_manager.apply_hotfix)

    @app.route('/api/system/update/hotfix/rollback', methods=['POST'])
    def fnos_update_hotfix_rollback():
        return _run(update_manager.rollback_hotfix)

    @app.route('/api/system/update/docker/request', methods=['POST'])
    def fnos_update_docker_request():
        return _run(update_manager.request_docker_update)

    update_manager.start_monitor()
    return update_manager

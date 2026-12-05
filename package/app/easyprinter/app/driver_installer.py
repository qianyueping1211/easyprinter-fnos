"""Reliable vendor-driver installation for fnOS / Debian Bookworm amd64.

The installer deliberately supports a narrow set of auditable inputs. A file is
never called usable merely because it was copied or a package command was
started: every accepted bundle is persisted, installed, and CUPS-validated.
"""
import gzip
import logging
import os
import shutil
import stat
import subprocess
import tarfile
import tempfile
import time
import zipfile

from driver_bundle import (
    bundle_dir,
    bundle_id_for,
    copy_into_bundle,
    ensure_bundle_dirs,
    list_manifests,
    load_manifest,
    safe_name,
    write_manifest,
)
from driver_install_lock import DriverInstallBusy, driver_install_lock
from driver_validation import (
    DriverValidationError,
    cups_program_dir,
    discover_model_for_ppd,
    parse_ppd,
    require_cups_ready,
    validate_backend,
    validate_binary,
    validate_ppd_dependencies,
    validate_ppd_syntax,
)

logger = logging.getLogger(__name__)

CUPS_MODEL_DIR = '/usr/share/cups/model'
CUPS_PPD_DIR = '/usr/share/ppd'
CUSTOM_DRIVER_STORAGE = '/data/drivers'
LEGACY_PPDS_DIR = '/data/drivers/ppd'
LEGACY_FILTERS_DIR = '/data/drivers/filter'
LEGACY_BACKENDS_DIR = '/data/drivers/backend'

SUPPORTED_ARCHIVES = ('.tar', '.tar.gz', '.tgz', '.tar.bz2', '.tbz2', '.tar.xz', '.txz', '.zip')
SUPPORTED_UPLOADS = ('.ppd', '.ppd.gz', '.deb') + SUPPORTED_ARCHIVES
MAX_ARCHIVE_FILES = 1500
MAX_ARCHIVE_TOTAL = 256 * 1024 * 1024
MAX_ARCHIVE_SINGLE = 64 * 1024 * 1024
MAX_ARCHIVE_PATH = 320

STATES = ('UPLOADED', 'PRECHECKED', 'INSTALLED', 'CUPS_VALIDATED', 'BOUND', 'PRINT_VERIFIED')


def _now():
    return time.time()


def _result(success, message, *, state='', error_code='', log=None, manifest=None, **extra):
    payload = {
        'success': bool(success),
        'message': str(message or ''),
        'state': state or (manifest or {}).get('validation_state', ''),
        'error_code': error_code or '',
        'log': list(log or []),
    }
    if manifest:
        payload['bundle_id'] = manifest.get('bundle_id', '')
        payload['manifest'] = manifest
        payload['ppd_files'] = [item.get('model_name') or item.get('name') for item in manifest.get('ppd_files', [])]
        payload['ppd_installed_count'] = len(manifest.get('ppd_files', []))
        payload['filter_count'] = len(manifest.get('required_filters', [])) + len(manifest.get('backends', []))
    payload.update(extra)
    return payload


def _failure(exc, log=None, manifest=None):
    if isinstance(exc, DriverValidationError):
        code = exc.code
        message = str(exc)
        details = exc.details
    elif isinstance(exc, DriverInstallBusy):
        code = 'DRIVER_INSTALL_BUSY'
        message = str(exc)
        details = {}
    else:
        code = 'DRIVER_INSTALL_FAILED'
        message = str(exc)
        details = {}
    if manifest:
        manifest['last_error_code'] = code
        manifest['last_error'] = message[:1000]
        manifest['last_error_at'] = _now()
        try:
            write_manifest(manifest)
        except Exception:
            logger.exception('Unable to persist failed driver manifest')
    return _result(False, message, state=(manifest or {}).get('validation_state', ''),
                   error_code=code, log=log, manifest=manifest, details=details)


def _format_for_name(name):
    low = str(name or '').lower()
    if low.endswith('.ppd.gz'):
        return 'ppd.gz'
    if low.endswith('.ppd'):
        return 'ppd'
    if low.endswith('.deb'):
        return 'deb'
    for ext in SUPPORTED_ARCHIVES:
        if low.endswith(ext):
            return 'archive'
    if low.endswith('.rpm') or low.endswith('.sh'):
        return 'unsupported'
    return ''


def _initial_manifest(file_path, original_filename):
    bundle_id, digest = bundle_id_for(file_path, original_filename)
    fmt = _format_for_name(original_filename)
    root = ensure_bundle_dirs(bundle_id)
    source = copy_into_bundle(bundle_id, 'source', file_path, name=original_filename)
    manifest = {
        'bundle_id': bundle_id,
        'original_filename': os.path.basename(str(original_filename or os.path.basename(file_path))),
        'sha256': digest,
        'format': fmt,
        'vendor': '',
        'package_names': [],
        'package_versions': {},
        'architecture': '',
        'depends': {},
        'installed_at': 0,
        'ppd_files': [],
        'required_filters': [],
        'backends': [],
        'dependency_status': 'unchecked',
        'validation_state': 'UPLOADED',
        'print_verification': 'not_run',
        'source_files': [os.path.relpath(source, root)],
        'bound_printers': [],
    }
    write_manifest(manifest)
    return manifest


def _save_state(manifest, state, **values):
    if state not in STATES:
        raise ValueError('invalid driver state: ' + str(state))
    manifest['validation_state'] = state
    manifest.update(values)
    write_manifest(manifest)


def _run(cmd, timeout=180, cwd=None):
    logger.info('Driver install command: %s', ' '.join(str(x) for x in cmd))
    try:
        p = subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout, cwd=cwd,
            env={**os.environ, 'LC_ALL': 'C', 'LANG': 'C', 'LANGUAGE': 'C'})
        return p.returncode, p.stdout or '', p.stderr or ''
    except subprocess.TimeoutExpired:
        return -1, '', 'timeout'
    except Exception as exc:
        return -1, '', str(exc)


def _append_output(log, output, limit=30):
    for line in str(output or '').splitlines()[-limit:]:
        if line.strip():
            log.append('  | ' + line.strip()[:260])


def _ppd_system_path(bundle_id, name):
    return os.path.join(CUPS_MODEL_DIR, 'vendor-custom', safe_name(bundle_id), safe_name(name, 'driver.ppd'))


def _install_ppd_copy(src, bundle_id, *, persistent=True):
    validate_ppd_syntax(src)
    name = safe_name(os.path.basename(src), 'driver.ppd')
    if not name.lower().endswith(('.ppd', '.ppd.gz')):
        name += '.ppd'
    persistent_path = ''
    if persistent:
        persistent_path = copy_into_bundle(bundle_id, 'ppd', src, name=name)
    dest = _ppd_system_path(bundle_id, name)
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    shutil.copy2(src, dest)
    os.chmod(dest, 0o644)
    return dest, persistent_path


def _deb_field(path, field):
    rc, out, err = _run(['dpkg-deb', '--field', path, field], timeout=30)
    if rc != 0:
        raise DriverValidationError(
            'DRIVER_PACKAGE_INVALID',
            f'DEB 元数据读取失败（{field}）：{(err or out).strip()[:300]}')
    return out.strip()


def _precheck_deb(path):
    rc, _out, err = _run(['dpkg-deb', '--info', path], timeout=30)
    if rc != 0:
        raise DriverValidationError('DRIVER_PACKAGE_INVALID', 'DEB 包结构无效：' + (err or '').strip()[:300])
    package = _deb_field(path, 'Package')
    version = _deb_field(path, 'Version')
    arch = _deb_field(path, 'Architecture').lower()
    depends = _deb_field(path, 'Depends')
    if not package or not version or arch not in ('amd64', 'all'):
        if arch and arch not in ('amd64', 'all'):
            raise DriverValidationError(
                'DRIVER_ARCH_MISMATCH',
                f'DEB 架构为 {arch}，当前 EasyPrinter fnOS 容器仅支持 amd64/all',
                {'architecture': arch})
        raise DriverValidationError('DRIVER_PACKAGE_INVALID', 'DEB 缺少 Package/Version/Architecture 元数据')
    return {'package': package, 'version': version, 'architecture': arch, 'depends': depends}


def _package_status(package):
    rc, out, err = _run(
        ['dpkg-query', '-W', '-f=${Status}\t${Version}\t${Architecture}', package], timeout=30)
    if rc != 0:
        raise DriverValidationError(
            'DRIVER_INSTALL_FAILED', f'{package} 未出现在 dpkg 已安装数据库：{(err or out).strip()[:300]}')
    parts = out.strip().split('\t')
    status = parts[0] if parts else ''
    if status != 'install ok installed':
        raise DriverValidationError(
            'DRIVER_INSTALL_FAILED', f'{package} 状态不是 install ok installed：{status}')
    return {'version': parts[1] if len(parts) > 1 else '', 'architecture': parts[2] if len(parts) > 2 else ''}


def _package_files(package):
    rc, out, err = _run(['dpkg', '-L', package], timeout=30)
    if rc != 0:
        raise DriverValidationError('DRIVER_INSTALL_FAILED', f'无法读取 {package} 安装文件列表：{err[:300]}')
    return [line.strip() for line in out.splitlines() if line.startswith('/')]


def _repair_dpkg(log):
    rc, out, err = _run(['dpkg', '--configure', '-a'], timeout=180)
    log.append(f'dpkg --configure -a rc={rc}')
    _append_output(log, (out or '') + '\n' + (err or ''), 12)
    return rc == 0


def _apt_install_debs(paths, log):
    if not paths:
        raise DriverValidationError('DRIVER_PACKAGE_INVALID', 'DEB bundle 为空')
    cmd = [
        'apt-get', 'install', '-y', '--no-install-recommends',
        '-o', 'Acquire::Retries=3',
        '-o', 'Acquire::http::Timeout=120',
        '-o', 'Dpkg::Options::=--force-confdef',
        '-o', 'Dpkg::Options::=--force-confold',
    ] + [os.path.abspath(path) for path in paths]
    rc, out, err = _run(cmd, timeout=600)
    log.append(f'apt-get local DEB install rc={rc}')
    _append_output(log, out + '\n' + err)
    if rc != 0:
        _repair_dpkg(log)
        text = (err or out or 'apt-get failed').strip()
        code = 'DRIVER_DEPENDENCY_FAILED' if any(
            token in text.lower() for token in ('depend', 'unmet', 'held broken', 'not installable')
        ) else 'DRIVER_INSTALL_FAILED'
        raise DriverValidationError(code, 'DEB 安装失败：' + text[-700:])


def _validate_installed_package_files(package_infos):
    ppds = []
    backends = []
    files_by_package = {}
    for info in package_infos:
        files = _package_files(info['package'])
        files_by_package[info['package']] = files
        for path in files:
            low = path.lower()
            if os.path.isfile(path) and low.endswith(('.ppd', '.ppd.gz')):
                ppds.append(path)
            if os.path.isfile(path) and '/cups/backend/' in low:
                backends.append(path)
    ppds = list(dict.fromkeys(ppds))
    backends = list(dict.fromkeys(backends))
    if not ppds:
        raise DriverValidationError(
            'DRIVER_NOT_DISCOVERABLE',
            'DEB 已进入 dpkg，但未找到它安装的 PPD；不能证明该包提供了可绑定的 CUPS 驱动')
    ppd_records = []
    required_filters = []
    vendor = ''
    for path in ppds:
        meta = validate_ppd_dependencies(path)
        model_name = discover_model_for_ppd(path)
        if not model_name:
            raise DriverValidationError(
                'DRIVER_NOT_DISCOVERABLE',
                f'CUPS lpinfo -m 未发现安装后的 PPD：{os.path.basename(path)}')
        vendor = vendor or meta.get('manufacturer', '')
        required_filters.extend(meta.get('required_filters') or [])
        ppd_records.append({
            'name': os.path.basename(path),
            'system_path': path,
            'persistent_path': '',
            'model_name': model_name,
            'manufacturer': meta.get('manufacturer', ''),
            'model': meta.get('model_name', ''),
            'nickname': meta.get('nickname', ''),
        })
    backend_records = []
    for path in backends:
        info = validate_backend(path)
        backend_records.append({'name': os.path.basename(path), 'system_path': path, **info})
    return {
        'ppd_files': ppd_records,
        'required_filters': sorted(set(required_filters)),
        'backends': backend_records,
        'vendor': vendor,
        'package_files': files_by_package,
    }


def _install_deb_bundle(deb_paths, manifest, log, *, persist_embedded=True):
    infos = []
    root = bundle_dir(manifest['bundle_id'])
    persisted = []
    for path in deb_paths:
        info = _precheck_deb(path)
        infos.append(info)
        if persist_embedded:
            saved = copy_into_bundle(manifest['bundle_id'], 'source', path, name=os.path.basename(path))
            persisted.append(os.path.relpath(saved, root))
    manifest['package_names'] = [x['package'] for x in infos]
    manifest['package_versions'] = {x['package']: x['version'] for x in infos}
    manifest['architecture'] = ','.join(sorted(set(x['architecture'] for x in infos)))
    manifest['depends'] = {x['package']: x.get('depends', '') for x in infos}
    if persisted:
        manifest['source_files'] = sorted(set((manifest.get('source_files') or []) + persisted))
    manifest['dependency_status'] = 'prechecked'
    _save_state(manifest, 'PRECHECKED')
    _apt_install_debs(deb_paths, log)
    verified_versions = {}
    for info in infos:
        status = _package_status(info['package'])
        installed_version = status.get('version') or ''
        installed_arch = (status.get('architecture') or '').lower()
        if installed_version and installed_version != info['version']:
            raise DriverValidationError(
                'DRIVER_INSTALL_FAILED',
                f'{info["package"]} 安装版本 {installed_version} 与上传 DEB 版本 {info["version"]} 不一致')
        if installed_arch and installed_arch not in ('amd64', 'all'):
            raise DriverValidationError(
                'DRIVER_ARCH_MISMATCH',
                f'{info["package"]} 安装后架构为 {installed_arch}')
        verified_versions[info['package']] = installed_version or info['version']
    manifest['package_versions'] = verified_versions
    manifest['dependency_status'] = 'installed'
    _save_state(manifest, 'INSTALLED', installed_at=_now())
    require_cups_ready()
    installed = _validate_installed_package_files(infos)
    manifest.update(installed)
    manifest['dependency_status'] = 'validated'
    _save_state(manifest, 'CUPS_VALIDATED')
    return manifest


def _archive_member_name(name):
    value = str(name or '').replace('\\', '/')
    if not value or value.startswith('/') or value.startswith('\\'):
        raise DriverValidationError('DRIVER_PACKAGE_INVALID', f'压缩包包含绝对路径：{value[:160]}')
    parts = [part for part in value.split('/') if part not in ('', '.')]
    if any(part == '..' for part in parts):
        raise DriverValidationError('DRIVER_PACKAGE_INVALID', f'压缩包包含路径穿越：{value[:160]}')
    if len(value) > MAX_ARCHIVE_PATH:
        raise DriverValidationError('DRIVER_PACKAGE_INVALID', '压缩包成员路径过长')
    return '/'.join(parts)


def _safe_extract_zip(path, dest):
    total = 0
    with zipfile.ZipFile(path, 'r') as zf:
        infos = zf.infolist()
        if len(infos) > MAX_ARCHIVE_FILES:
            raise DriverValidationError('DRIVER_PACKAGE_INVALID', '压缩包文件数量超过安全上限')
        for info in infos:
            rel = _archive_member_name(info.filename)
            if not rel:
                continue
            mode = (info.external_attr >> 16) & 0xFFFF
            kind = stat.S_IFMT(mode) if mode else 0
            if kind == stat.S_IFLNK:
                raise DriverValidationError('DRIVER_PACKAGE_INVALID', f'ZIP 不允许符号链接：{rel}')
            if kind and kind not in (stat.S_IFREG, stat.S_IFDIR):
                raise DriverValidationError('DRIVER_PACKAGE_INVALID', f'ZIP 不允许特殊文件：{rel}')
            if info.file_size > MAX_ARCHIVE_SINGLE:
                raise DriverValidationError('DRIVER_PACKAGE_INVALID', f'压缩包单文件超过安全上限：{rel}')
            total += int(info.file_size or 0)
            if total > MAX_ARCHIVE_TOTAL:
                raise DriverValidationError('DRIVER_PACKAGE_INVALID', '压缩包解压总大小超过安全上限')
            target = os.path.join(dest, rel)
            if info.is_dir() or rel.endswith('/'):
                os.makedirs(target, exist_ok=True)
                continue
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with zf.open(info, 'r') as src, open(target, 'wb') as out:
                shutil.copyfileobj(src, out, length=1024 * 1024)
            perm = stat.S_IMODE(mode) if mode else 0o644
            os.chmod(target, perm & 0o777)


def _safe_extract_tar(path, dest):
    total = 0
    with tarfile.open(path, 'r:*') as tf:
        members = tf.getmembers()
        if len(members) > MAX_ARCHIVE_FILES:
            raise DriverValidationError('DRIVER_PACKAGE_INVALID', '压缩包文件数量超过安全上限')
        for member in members:
            rel = _archive_member_name(member.name)
            if not rel:
                continue
            if member.issym() or member.islnk():
                raise DriverValidationError('DRIVER_PACKAGE_INVALID', f'TAR 不允许符号/硬链接：{rel}')
            if member.isdev() or member.isfifo() or not (member.isfile() or member.isdir()):
                raise DriverValidationError('DRIVER_PACKAGE_INVALID', f'TAR 不允许特殊文件：{rel}')
            if member.size > MAX_ARCHIVE_SINGLE:
                raise DriverValidationError('DRIVER_PACKAGE_INVALID', f'压缩包单文件超过安全上限：{rel}')
            total += int(member.size or 0)
            if total > MAX_ARCHIVE_TOTAL:
                raise DriverValidationError('DRIVER_PACKAGE_INVALID', '压缩包解压总大小超过安全上限')
            target = os.path.join(dest, rel)
            if member.isdir():
                os.makedirs(target, exist_ok=True)
                continue
            os.makedirs(os.path.dirname(target), exist_ok=True)
            src = tf.extractfile(member)
            if src is None:
                raise DriverValidationError('DRIVER_PACKAGE_INVALID', f'无法读取 TAR 成员：{rel}')
            with src, open(target, 'wb') as out:
                shutil.copyfileobj(src, out, length=1024 * 1024)
            os.chmod(target, stat.S_IMODE(member.mode) & 0o777)


def _safe_extract_archive(path, dest):
    if path.lower().endswith('.zip'):
        _safe_extract_zip(path, dest)
    else:
        _safe_extract_tar(path, dest)


def _walk_files(root):
    result = []
    for base, dirs, files in os.walk(root):
        dirs.sort()
        for name in sorted(files):
            result.append(os.path.join(base, name))
    return result


def _archive_candidates(root):
    files = _walk_files(root)
    debs = [p for p in files if p.lower().endswith('.deb')]
    ppds = [p for p in files if p.lower().endswith(('.ppd', '.ppd.gz'))]
    filters = {}
    backends = {}
    for path in files:
        rel = os.path.relpath(path, root).replace('\\', '/').lower()
        name = os.path.basename(path)
        if any(token in ('/' + rel) for token in ('/cups/filter/', '/lib/cups/filter/', '/filter/', '/filters/')):
            filters.setdefault(name, path)
        if any(token in ('/' + rel) for token in ('/cups/backend/', '/lib/cups/backend/', '/backend/', '/backends/')):
            backends.setdefault(name, path)
    return debs, ppds, filters, backends


def _install_archive_bundle(archive_path, manifest, log):
    work = tempfile.mkdtemp(prefix='easyprinter-driver-')
    try:
        _safe_extract_archive(archive_path, work)
        debs, ppds, filters, backends = _archive_candidates(work)
        log.append(f'安全解压完成：DEB={len(debs)} PPD={len(ppds)} filter候选={len(filters)} backend候选={len(backends)}')
        if debs:
            return _install_deb_bundle(debs, manifest, log, persist_embedded=True)
        if not ppds:
            raise DriverValidationError(
                'DRIVER_PACKAGE_INVALID',
                '压缩包中未找到受支持的 DEB/PPD 驱动内容；install.sh/setup.sh 不会执行')
        return _install_ppd_bundle(ppds, manifest, log, candidate_filters=filters, candidate_backends=backends)
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _install_ppd_bundle(ppd_paths, manifest, log, candidate_filters=None, candidate_backends=None):
    candidate_filters = dict(candidate_filters or {})
    candidate_backends = dict(candidate_backends or {})
    metadata = []
    required_names = []
    vendor = ''
    for path in ppd_paths:
        validate_ppd_syntax(path)
        meta = parse_ppd(path)
        metadata.append((path, meta))
        vendor = vendor or meta.get('manufacturer', '')
        required_names.extend(meta.get('required_filters') or [])
    for name in sorted(set(required_names)):
        candidate = candidate_filters.get(name)
        if candidate:
            validate_binary(candidate, f'打印过滤器 {name}')
        else:
            from driver_validation import find_cups_program
            target = find_cups_program('filter', name)
            if not target:
                raise DriverValidationError('DRIVER_FILTER_MISSING', f'缺少打印过滤器：{name}', {'filter': name})
            validate_binary(target, f'打印过滤器 {name}')
    for path in candidate_backends.values():
        validate_backend(path)
    manifest['vendor'] = vendor
    manifest['architecture'] = 'x86_64'
    manifest['dependency_status'] = 'prechecked'
    _save_state(manifest, 'PRECHECKED')

    for name in sorted(set(required_names)):
        source = candidate_filters.get(name)
        if not source:
            continue
        persisted = copy_into_bundle(manifest['bundle_id'], 'filter', source, name=name, executable=True)
        dest_dir = cups_program_dir('filter')
        os.makedirs(dest_dir, exist_ok=True)
        dest = os.path.join(dest_dir, safe_name(name))
        shutil.copy2(persisted, dest)
        os.chmod(dest, 0o755)

    backend_records = []
    for name, source in sorted(candidate_backends.items()):
        persisted = copy_into_bundle(manifest['bundle_id'], 'backend', source, name=name, executable=True)
        dest_dir = cups_program_dir('backend')
        os.makedirs(dest_dir, exist_ok=True)
        dest = os.path.join(dest_dir, safe_name(name))
        shutil.copy2(persisted, dest)
        os.chmod(dest, 0o755)
        info = validate_backend(dest)
        backend_records.append({'name': name, 'system_path': dest, 'persistent_path': persisted, **info})

    ppd_records = []
    root = bundle_dir(manifest['bundle_id'])
    for path, _meta in metadata:
        system_path, persistent_path = _install_ppd_copy(path, manifest['bundle_id'], persistent=True)
        ppd_records.append({
            'name': os.path.basename(system_path),
            'system_path': system_path,
            'persistent_path': persistent_path,
            'persistent_relpath': os.path.relpath(persistent_path, root) if persistent_path else '',
            'model_name': '',
        })
    manifest['ppd_files'] = ppd_records
    manifest['required_filters'] = sorted(set(required_names))
    manifest['backends'] = backend_records
    manifest['dependency_status'] = 'installed'
    _save_state(manifest, 'INSTALLED', installed_at=_now())
    require_cups_ready()

    validated_records = []
    for record in ppd_records:
        meta = validate_ppd_dependencies(record['system_path'])
        model_name = discover_model_for_ppd(record['system_path'])
        if not model_name:
            raise DriverValidationError(
                'DRIVER_NOT_DISCOVERABLE',
                f'CUPS lpinfo -m 未发现厂商 PPD：{record["name"]}')
        record.update({
            'model_name': model_name,
            'manufacturer': meta.get('manufacturer', ''),
            'model': meta.get('model_name', ''),
            'nickname': meta.get('nickname', ''),
        })
        validated_records.append(record)
    manifest['ppd_files'] = validated_records
    manifest['dependency_status'] = 'validated'
    _save_state(manifest, 'CUPS_VALIDATED')
    return manifest


def install_driver_file(file_path, original_filename=None):
    """Install a user-supplied driver and return an explicit validation stage."""
    if not os.path.isfile(file_path):
        return _result(False, '文件不存在', error_code='DRIVER_PACKAGE_INVALID')
    original_filename = original_filename or os.path.basename(file_path)
    fmt = _format_for_name(original_filename)
    if fmt == 'unsupported' or not fmt:
        return _result(
            False,
            '当前 fnOS Docker 基于 Debian Bookworm amd64；请上传厂商 DEB、PPD/PPD.GZ 或受支持 ZIP/TAR 驱动容器包。RPM 和普通 SH 不执行。',
            error_code='DRIVER_FORMAT_UNSUPPORTED')
    log = [f'接收驱动：{os.path.basename(str(original_filename))}', '状态：UPLOADED']
    manifest = None
    try:
        manifest = _initial_manifest(file_path, original_filename)
        source_root = bundle_dir(manifest['bundle_id'])
        persisted_source = os.path.join(source_root, manifest['source_files'][0])
        with driver_install_lock(timeout=300):
            if fmt in ('ppd', 'ppd.gz'):
                manifest = _install_ppd_bundle([persisted_source], manifest, log)
            elif fmt == 'deb':
                manifest = _install_deb_bundle([persisted_source], manifest, log, persist_embedded=False)
            elif fmt == 'archive':
                manifest = _install_archive_bundle(persisted_source, manifest, log)
            else:
                raise DriverValidationError('DRIVER_FORMAT_UNSUPPORTED')
        log.extend(['状态：PRECHECKED', '状态：INSTALLED', '状态：CUPS_VALIDATED'])
        return _result(
            True,
            '驱动已安装并通过 CUPS 验证，等待绑定打印机后进行 EasyPrinter 真实打印验证。',
            state='CUPS_VALIDATED', log=log, manifest=manifest)
    except Exception as exc:
        logger.exception('Vendor driver installation failed')
        log.append('失败：' + str(exc))
        return _failure(exc, log=log, manifest=manifest)


def _restore_file_bundle(manifest, log):
    bundle_id = manifest['bundle_id']
    root = bundle_dir(bundle_id)
    for item in manifest.get('required_filters', []):
        name = item if isinstance(item, str) else item.get('name', '')
        source = os.path.join(root, 'filter', safe_name(name))
        if not os.path.isfile(source):
            from driver_validation import find_cups_program
            if not find_cups_program('filter', name):
                raise DriverValidationError('DRIVER_BUNDLE_RESTORE_FAILED', f'恢复缺少 filter：{name}')
            continue
        validate_binary(source, f'恢复过滤器 {name}')
        target_dir = cups_program_dir('filter')
        os.makedirs(target_dir, exist_ok=True)
        target = os.path.join(target_dir, safe_name(name))
        shutil.copy2(source, target)
        os.chmod(target, 0o755)
        validate_binary(target, f'恢复过滤器 {name}')
    for item in manifest.get('backends', []):
        name = item.get('name', '') if isinstance(item, dict) else str(item)
        source = os.path.join(root, 'backend', safe_name(name))
        if not os.path.isfile(source):
            raise DriverValidationError('DRIVER_BUNDLE_RESTORE_FAILED', f'恢复缺少 backend：{name}')
        validate_backend(source)
        target_dir = cups_program_dir('backend')
        os.makedirs(target_dir, exist_ok=True)
        target = os.path.join(target_dir, safe_name(name))
        shutil.copy2(source, target)
        os.chmod(target, 0o755)
        validate_backend(target)
    new_ppds = []
    for item in manifest.get('ppd_files', []):
        name = item.get('name') or os.path.basename(item.get('persistent_path', '') or '')
        source = item.get('persistent_path') or os.path.join(root, 'ppd', safe_name(name, 'driver.ppd'))
        if not os.path.isfile(source):
            source = os.path.join(root, 'ppd', safe_name(name, 'driver.ppd'))
        if not os.path.isfile(source):
            raise DriverValidationError('DRIVER_BUNDLE_RESTORE_FAILED', f'恢复缺少 PPD：{name}')
        system_path, _ = _install_ppd_copy(source, bundle_id, persistent=False)
        meta = validate_ppd_dependencies(system_path)
        model_name = discover_model_for_ppd(system_path)
        if not model_name:
            raise DriverValidationError('DRIVER_NOT_DISCOVERABLE', f'恢复后 CUPS 未发现 PPD：{name}')
        new_item = dict(item)
        new_item.update({
            'system_path': system_path,
            'persistent_path': source,
            'model_name': model_name,
            'manufacturer': meta.get('manufacturer', ''),
            'model': meta.get('model_name', ''),
            'nickname': meta.get('nickname', ''),
        })
        new_ppds.append(new_item)
    manifest['ppd_files'] = new_ppds
    manifest['dependency_status'] = 'validated'
    manifest['validation_state'] = 'BOUND' if manifest.get('bound_printers') else 'CUPS_VALIDATED'
    manifest['print_verification'] = 'not_run_after_restore'
    write_manifest(manifest)
    log.append(f'{bundle_id}: PPD/filter/backend 恢复并重新验证通过')
    return manifest


def _restore_deb_bundle(manifest, log):
    root = bundle_dir(manifest['bundle_id'])
    sources = []
    for rel in manifest.get('source_files') or []:
        path = os.path.join(root, rel)
        if os.path.isfile(path) and path.lower().endswith('.deb'):
            sources.append(path)
    if not sources:
        source_dir = os.path.join(root, 'source')
        if os.path.isdir(source_dir):
            sources = [os.path.join(source_dir, name) for name in sorted(os.listdir(source_dir))
                       if name.lower().endswith('.deb') and os.path.isfile(os.path.join(source_dir, name))]
    if not sources:
        raise DriverValidationError(
            'DRIVER_BUNDLE_RESTORE_FAILED',
            'DEB bundle 缺少持久化原始 DEB，不能用旧 PPD 文件冒充完整恢复')
    infos = [_precheck_deb(path) for path in sources]
    _apt_install_debs(sources, log)
    for info in infos:
        status = _package_status(info['package'])
        installed_version = status.get('version') or ''
        if installed_version and installed_version != info['version']:
            raise DriverValidationError(
                'DRIVER_BUNDLE_RESTORE_FAILED',
                f'{info["package"]} 恢复后版本 {installed_version} 与持久化 DEB {info["version"]} 不一致')
    require_cups_ready()
    installed = _validate_installed_package_files(infos)
    manifest.update(installed)
    manifest['dependency_status'] = 'validated'
    manifest['installed_at'] = _now()
    manifest['validation_state'] = 'BOUND' if manifest.get('bound_printers') else 'CUPS_VALIDATED'
    manifest['print_verification'] = 'not_run_after_restore'
    write_manifest(manifest)
    log.append(f'{manifest["bundle_id"]}: 原始 DEB 重新安装并验证通过')
    return manifest


def _migrate_legacy_flat_ppds(log):
    """Safely adopt legacy flat PPDs only when they can pass today's validation."""
    if not os.path.isdir(LEGACY_PPDS_DIR):
        return 0
    migrated = 0
    for name in sorted(os.listdir(LEGACY_PPDS_DIR)):
        source = os.path.join(LEGACY_PPDS_DIR, name)
        if not os.path.isfile(source) or not name.lower().endswith(('.ppd', '.ppd.gz')):
            continue
        try:
            bid, _digest = bundle_id_for(source, name)
            if os.path.isfile(os.path.join(bundle_dir(bid), 'manifest.json')):
                continue
            manifest = _initial_manifest(source, name)
            manifest['format'] = 'legacy-ppd'
            filters = {}
            if os.path.isdir(LEGACY_FILTERS_DIR):
                for fname in os.listdir(LEGACY_FILTERS_DIR):
                    fpath = os.path.join(LEGACY_FILTERS_DIR, fname)
                    if os.path.isfile(fpath):
                        filters[fname] = fpath
            _install_ppd_bundle([source], manifest, log, candidate_filters=filters, candidate_backends={})
            migrated += 1
            log.append(f'legacy PPD 已验证迁移：{name}')
        except Exception as exc:
            log.append(f'legacy PPD 未恢复（需重新上传官方驱动）：{name}: {exc}')
    return migrated


def restore_persistent_drivers():
    """Restore validated bundles after a container/image rebuild."""
    log = []
    restored_ppds = 0
    restored_filters = 0
    restored_backends = 0
    degraded = 0
    try:
        os.makedirs(CUSTOM_DRIVER_STORAGE, exist_ok=True)
        require_cups_ready()
        try:
            with driver_install_lock(timeout=300):
                _migrate_legacy_flat_ppds(log)
                for manifest in list_manifests():
                    state = str(manifest.get('validation_state') or '')
                    if state not in ('CUPS_VALIDATED', 'BOUND', 'PRINT_VERIFIED', 'DEGRADED'):
                        continue
                    try:
                        if manifest.get('package_names'):
                            manifest = _restore_deb_bundle(manifest, log)
                        else:
                            manifest = _restore_file_bundle(manifest, log)
                        restored_ppds += len(manifest.get('ppd_files') or [])
                        restored_filters += len(manifest.get('required_filters') or [])
                        restored_backends += len(manifest.get('backends') or [])
                    except Exception as exc:
                        degraded += 1
                        manifest['validation_state'] = 'DEGRADED'
                        manifest['last_error_code'] = getattr(exc, 'code', 'DRIVER_BUNDLE_RESTORE_FAILED')
                        manifest['last_error'] = str(exc)[:1000]
                        manifest['last_error_at'] = _now()
                        write_manifest(manifest)
                        log.append(f'{manifest.get("bundle_id")}: degraded: {exc}')
        except DriverInstallBusy as exc:
            log.append('驱动恢复等待全局安装锁失败：' + str(exc))
            degraded += 1
    except Exception as exc:
        logger.exception('restore_persistent_drivers failed')
        log.append(str(exc))
        degraded += 1
    if restored_ppds or degraded:
        logger.info('Persistent driver restore: ppd=%s filter=%s backend=%s degraded=%s',
                    restored_ppds, restored_filters, restored_backends, degraded)
    return {
        'ppd': restored_ppds,
        'filter': restored_filters,
        'backend': restored_backends,
        'degraded': degraded,
        'log': log,
    }


def validated_custom_drivers():
    """Return only manifests that are safe for explicit CUPS binding."""
    result = {}
    for manifest in list_manifests():
        if manifest.get('validation_state') not in ('CUPS_VALIDATED', 'BOUND', 'PRINT_VERIFIED'):
            continue
        for ppd in manifest.get('ppd_files') or []:
            model_name = str(ppd.get('model_name') or '')
            path = str(ppd.get('system_path') or ppd.get('persistent_path') or '')
            if model_name and path and os.path.isfile(path):
                result[model_name] = {
                    'path': path,
                    'bundle_id': manifest.get('bundle_id', ''),
                    'state': manifest.get('validation_state', ''),
                    'ppd': ppd,
                    'manifest': manifest,
                }
    return result


def mark_bundle_bound(bundle_id, printer_name, driver_name=''):
    try:
        manifest = load_manifest(bundle_id)
        bindings = [item for item in manifest.get('bound_printers') or []
                    if isinstance(item, dict) and item.get('printer_name') != printer_name]
        bindings.append({
            'printer_name': printer_name,
            'driver_name': driver_name,
            'bound_at': _now(),
        })
        manifest['bound_printers'] = bindings
        manifest['validation_state'] = 'BOUND'
        manifest['print_verification'] = 'not_run'
        write_manifest(manifest)
        return True
    except Exception:
        logger.exception('Unable to mark driver bundle bound')
        return False


def bundle_for_printer(printer_name):
    for manifest in list_manifests():
        for item in manifest.get('bound_printers') or []:
            if isinstance(item, dict) and item.get('printer_name') == printer_name:
                return manifest
    return None


def print_result_is_verified(result):
    return bool((result or {}).get('success')) and (result or {}).get('cups_state') == 'completed'


def mark_print_verification(printer_name, success, details=None):
    manifest = bundle_for_printer(printer_name)
    if not manifest:
        return None
    details = dict(details or {})
    manifest['last_verified_at'] = _now()
    manifest['print_verification'] = 'passed' if success else 'failed'
    manifest['last_print_verification'] = details
    if success:
        manifest['validation_state'] = 'PRINT_VERIFIED'
        manifest.pop('last_error_code', None)
        manifest.pop('last_error', None)
    else:
        manifest['validation_state'] = 'BOUND'
        manifest['last_error_code'] = 'DRIVER_PRINT_VERIFY_FAILED'
        manifest['last_error'] = str(details.get('message') or details.get('cups_state') or 'print verification failed')[:1000]
    write_manifest(manifest)
    return manifest


def list_installed_drivers():
    drivers = []
    seen = set()
    for manifest in list_manifests():
        for ppd in manifest.get('ppd_files') or []:
            path = ppd.get('system_path') or ppd.get('persistent_path') or ''
            name = ppd.get('model_name') or ppd.get('name') or os.path.basename(path)
            drivers.append({
                'name': name,
                'path': path,
                'rel_path': ppd.get('model_name') or '',
                'size': os.path.getsize(path) if path and os.path.isfile(path) else 0,
                'source': 'custom',
                'bundle_id': manifest.get('bundle_id', ''),
                'original_filename': manifest.get('original_filename', ''),
                'vendor': manifest.get('vendor', ''),
                'validation_state': manifest.get('validation_state', ''),
                'print_verification': manifest.get('print_verification', ''),
                'verified': manifest.get('validation_state') in ('CUPS_VALIDATED', 'BOUND', 'PRINT_VERIFIED'),
            })
            if path:
                seen.add(os.path.realpath(path))
    for root_dir in (CUPS_MODEL_DIR, CUPS_PPD_DIR):
        if not os.path.isdir(root_dir):
            continue
        for root, _dirs, files in os.walk(root_dir):
            for name in files:
                if not name.lower().endswith(('.ppd', '.ppd.gz')):
                    continue
                path = os.path.realpath(os.path.join(root, name))
                if path in seen or '/vendor-custom/' in path:
                    continue
                seen.add(path)
                drivers.append({
                    'name': name,
                    'path': path,
                    'rel_path': os.path.relpath(path, root_dir),
                    'size': os.path.getsize(path),
                    'source': 'system',
                    'validation_state': 'SYSTEM',
                    'verified': True,
                })
    return drivers

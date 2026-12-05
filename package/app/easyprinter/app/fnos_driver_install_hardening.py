"""Final safety hardening for vendor driver installation and restore.

Loaded before ``base_app.initialize()`` by the fnOS runtime compatibility layer.
It closes three production-sensitive gaps without changing CUPS/PrintEngine:

* never overwrite an existing same-named CUPS filter/backend with different bytes;
* retry a local DEB install once after ``apt-get update`` only for dependency/
  repository-resolution failures (Docker images intentionally clean apt lists);
* do not reinstall persisted DEBs on every container restart when the exact
  package version/architecture is already installed.
"""

import os
import shutil
import tempfile

import driver_bundle
import driver_installer
from driver_validation import DriverValidationError

_PATCHED = False


def _same_file(left, right):
    try:
        return driver_bundle.sha256_file(left) == driver_bundle.sha256_file(right)
    except OSError:
        return False


def _install_no_overwrite(source, destination, mode, label):
    """Install one file atomically; an existing different file is a hard conflict."""
    if not source or not os.path.isfile(source) or os.path.islink(source):
        raise DriverValidationError('DRIVER_INSTALL_CONFLICT', f'{label} 源文件无效：{source or "unknown"}')
    parent = os.path.dirname(destination)
    os.makedirs(parent, exist_ok=True)

    if os.path.lexists(destination):
        if os.path.islink(destination) or not os.path.isfile(destination):
            raise DriverValidationError('DRIVER_INSTALL_CONFLICT', f'{label} 目标路径已被非普通文件占用：{destination}')
        if not _same_file(source, destination):
            raise DriverValidationError(
                'DRIVER_INSTALL_CONFLICT',
                f'{label} 与现有 CUPS 文件同名但内容不同，已拒绝覆盖：{os.path.basename(destination)}')
        return destination, False

    fd, temp_path = tempfile.mkstemp(prefix='.easyprinter-driver-', dir=parent)
    try:
        with os.fdopen(fd, 'wb') as output, open(source, 'rb') as input_handle:
            shutil.copyfileobj(input_handle, output, length=1024 * 1024)
            output.flush()
            os.fsync(output.fileno())
        os.chmod(temp_path, mode)
        try:
            # link() is an atomic create-if-absent operation. Unlike os.replace,
            # it cannot overwrite a file created concurrently by another owner.
            os.link(temp_path, destination)
            created = True
        except FileExistsError:
            if (os.path.islink(destination) or not os.path.isfile(destination)
                    or not _same_file(source, destination)):
                raise DriverValidationError(
                    'DRIVER_INSTALL_CONFLICT',
                    f'{label} 安装时检测到同名并发冲突：{os.path.basename(destination)}')
            created = False
        return destination, created
    finally:
        try:
            os.unlink(temp_path)
        except OSError:
            pass


def _cleanup_created(records):
    """Remove only files this transaction created and only if their bytes still match."""
    for path, digest in reversed(records):
        try:
            if os.path.isfile(path) and not os.path.islink(path):
                if driver_bundle.sha256_file(path) == digest:
                    os.unlink(path)
        except OSError:
            pass


def _retryable_apt_failure(text):
    value = str(text or '').lower()
    markers = (
        'unable to locate package', 'unmet dependencies', 'unmet dependency',
        'but it is not installable', 'is not installable', 'depends:',
        'dependency problems', 'temporary failure resolving', 'could not resolve',
        'failed to fetch', 'some index files failed', 'no installation candidate',
    )
    return any(marker in value for marker in markers)


def _apt_install_debs_hardened(paths, log):
    if not paths:
        raise DriverValidationError('DRIVER_PACKAGE_INVALID', 'DEB bundle 为空')

    command = [
        'apt-get', 'install', '-y', '--no-install-recommends',
        '-o', 'Acquire::Retries=3',
        '-o', 'Acquire::http::Timeout=120',
        '-o', 'Dpkg::Options::=--force-confdef',
        '-o', 'Dpkg::Options::=--force-confold',
    ] + [os.path.abspath(path) for path in paths]

    def run_install(label):
        rc, out, err = driver_installer._run(command, timeout=600)
        log.append(f'{label}: apt-get local DEB install rc={rc}')
        driver_installer._append_output(log, out + '\n' + err)
        return rc, out, err

    rc, out, err = run_install('首次')
    combined = (err or out or '').strip()
    if rc != 0 and _retryable_apt_failure(combined):
        log.append('检测到依赖/软件源解析失败；在同一 EasyPrinter 全局安装锁内更新 apt 索引后仅重试一次')
        update_cmd = [
            'apt-get', 'update',
            '-o', 'Acquire::Retries=3',
            '-o', 'Acquire::http::Timeout=60',
        ]
        update_rc, update_out, update_err = driver_installer._run(update_cmd, timeout=240)
        log.append(f'apt-get update rc={update_rc}')
        driver_installer._append_output(log, update_out + '\n' + update_err, 20)
        if update_rc == 0:
            rc, out, err = run_install('重试')
            combined = (err or out or '').strip()

    if rc != 0:
        driver_installer._repair_dpkg(log)
        code = 'DRIVER_DEPENDENCY_FAILED' if _retryable_apt_failure(combined) else 'DRIVER_INSTALL_FAILED'
        raise DriverValidationError(code, 'DEB 安装失败：' + (combined or 'apt-get failed')[-700:])


def _install_ppd_bundle_hardened(ppd_paths, manifest, log,
                                 candidate_filters=None, candidate_backends=None):
    candidate_filters = dict(candidate_filters or {})
    candidate_backends = dict(candidate_backends or {})
    metadata = []
    required_names = []
    vendor = ''

    for path in ppd_paths:
        driver_installer.validate_ppd_syntax(path)
        meta = driver_installer.parse_ppd(path)
        metadata.append((path, meta))
        vendor = vendor or meta.get('manufacturer', '')
        required_names.extend(meta.get('required_filters') or [])

    for name in sorted(set(required_names)):
        candidate = candidate_filters.get(name)
        if candidate:
            driver_installer.validate_binary(candidate, f'打印过滤器 {name}')
        else:
            from driver_validation import find_cups_program
            target = find_cups_program('filter', name)
            if not target:
                raise DriverValidationError('DRIVER_FILTER_MISSING', f'缺少打印过滤器：{name}', {'filter': name})
            driver_installer.validate_binary(target, f'打印过滤器 {name}')

    for path in candidate_backends.values():
        driver_installer.validate_backend(path)

    manifest['vendor'] = vendor
    manifest['architecture'] = 'x86_64'
    manifest['dependency_status'] = 'prechecked'
    driver_installer._save_state(manifest, 'PRECHECKED')

    created = []
    try:
        for name in sorted(set(required_names)):
            source = candidate_filters.get(name)
            if not source:
                continue
            persistent = driver_bundle.copy_into_bundle(
                manifest['bundle_id'], 'filter', source, name=name, executable=True)
            destination = os.path.join(driver_installer.cups_program_dir('filter'), driver_bundle.safe_name(name))
            destination, was_created = _install_no_overwrite(
                persistent, destination, 0o755, f'CUPS filter {name}')
            driver_installer.validate_binary(destination, f'打印过滤器 {name}')
            if was_created:
                created.append((destination, driver_bundle.sha256_file(destination)))

        backend_records = []
        for name, source in sorted(candidate_backends.items()):
            persistent = driver_bundle.copy_into_bundle(
                manifest['bundle_id'], 'backend', source, name=name, executable=True)
            destination = os.path.join(driver_installer.cups_program_dir('backend'), driver_bundle.safe_name(name))
            destination, was_created = _install_no_overwrite(
                persistent, destination, 0o755, f'CUPS backend {name}')
            info = driver_installer.validate_backend(destination)
            if was_created:
                created.append((destination, driver_bundle.sha256_file(destination)))
            backend_records.append({
                'name': name, 'system_path': destination,
                'persistent_path': persistent, **info,
            })

        ppd_records = []
        root = driver_bundle.bundle_dir(manifest['bundle_id'])
        for path, _meta in metadata:
            driver_installer.validate_ppd_syntax(path)
            name = driver_bundle.safe_name(os.path.basename(path), 'driver.ppd')
            if not name.lower().endswith(('.ppd', '.ppd.gz')):
                name += '.ppd'
            persistent = driver_bundle.copy_into_bundle(
                manifest['bundle_id'], 'ppd', path, name=name)
            destination = driver_installer._ppd_system_path(manifest['bundle_id'], name)
            destination, was_created = _install_no_overwrite(
                persistent, destination, 0o644, f'PPD {name}')
            if was_created:
                created.append((destination, driver_bundle.sha256_file(destination)))
            ppd_records.append({
                'name': os.path.basename(destination),
                'system_path': destination,
                'persistent_path': persistent,
                'persistent_relpath': os.path.relpath(persistent, root),
                'model_name': '',
            })

        manifest['ppd_files'] = ppd_records
        manifest['required_filters'] = sorted(set(required_names))
        manifest['backends'] = backend_records
        manifest['dependency_status'] = 'installed'
        driver_installer._save_state(manifest, 'INSTALLED', installed_at=driver_installer._now())
        driver_installer.require_cups_ready()

        for record in ppd_records:
            meta = driver_installer.validate_ppd_dependencies(record['system_path'])
            model_name = driver_installer.discover_model_for_ppd(record['system_path'])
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

        manifest['dependency_status'] = 'validated'
        driver_installer._save_state(manifest, 'CUPS_VALIDATED')
        return manifest
    except Exception:
        _cleanup_created(created)
        raise


def _restore_deb_bundle_hardened(manifest, log):
    root = driver_bundle.bundle_dir(manifest['bundle_id'])
    sources = []
    for rel in manifest.get('source_files') or []:
        path = os.path.join(root, rel)
        if os.path.isfile(path) and path.lower().endswith('.deb'):
            sources.append(path)
    if not sources:
        source_dir = os.path.join(root, 'source')
        if os.path.isdir(source_dir):
            sources = [
                os.path.join(source_dir, name) for name in sorted(os.listdir(source_dir))
                if name.lower().endswith('.deb') and os.path.isfile(os.path.join(source_dir, name))
            ]
    if not sources:
        raise DriverValidationError(
            'DRIVER_BUNDLE_RESTORE_FAILED',
            'DEB bundle 缺少持久化原始 DEB，不能用旧 PPD 文件冒充完整恢复')

    infos = [driver_installer._precheck_deb(path) for path in sources]
    needs_install = False
    for info in infos:
        try:
            status = driver_installer._package_status(info['package'])
            installed_version = status.get('version') or ''
            installed_arch = (status.get('architecture') or '').lower()
            if installed_version != info['version'] or installed_arch not in ('amd64', 'all'):
                needs_install = True
                break
        except DriverValidationError:
            needs_install = True
            break

    if needs_install:
        driver_installer._apt_install_debs(sources, log)
    else:
        log.append('持久化 DEB 的精确 package/version/architecture 已安装；跳过重复 apt 安装，仅重新验证 CUPS 链')

    for info in infos:
        status = driver_installer._package_status(info['package'])
        installed_version = status.get('version') or ''
        installed_arch = (status.get('architecture') or '').lower()
        if installed_version != info['version']:
            raise DriverValidationError(
                'DRIVER_BUNDLE_RESTORE_FAILED',
                f'{info["package"]} 恢复后版本 {installed_version} 与持久化 DEB {info["version"]} 不一致')
        if installed_arch not in ('amd64', 'all'):
            raise DriverValidationError(
                'DRIVER_ARCH_MISMATCH',
                f'{info["package"]} 恢复后架构为 {installed_arch or "unknown"}')

    driver_installer.require_cups_ready()
    installed = driver_installer._validate_installed_package_files(infos)
    manifest.update(installed)
    manifest['dependency_status'] = 'validated'
    manifest['installed_at'] = driver_installer._now()
    manifest['validation_state'] = 'BOUND' if manifest.get('bound_printers') else 'CUPS_VALIDATED'
    manifest['print_verification'] = 'not_run_after_restore'
    driver_bundle.write_manifest(manifest)
    log.append(f'{manifest["bundle_id"]}: DEB/CUPS 链恢复验证通过')
    return manifest


def apply_driver_install_hardening():
    global _PATCHED
    if _PATCHED:
        return
    # Register a stable message for the new collision code even though callers
    # also receive the detailed per-file conflict text.
    try:
        import driver_validation
        driver_validation.ERROR_MESSAGES.setdefault(
            'DRIVER_INSTALL_CONFLICT',
            '驱动文件与现有 CUPS filter/backend 同名但内容不同，已拒绝覆盖。')
    except Exception:
        pass

    driver_installer._apt_install_debs = _apt_install_debs_hardened
    driver_installer._install_ppd_bundle = _install_ppd_bundle_hardened
    driver_installer._restore_deb_bundle = _restore_deb_bundle_hardened
    _PATCHED = True

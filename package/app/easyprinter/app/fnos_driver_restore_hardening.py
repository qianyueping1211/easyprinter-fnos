"""Collision-safe restore for persisted PPD/filter/backend driver bundles."""

import os

import driver_bundle
import driver_installer
from driver_validation import DriverValidationError
from fnos_driver_install_hardening import _cleanup_created, _install_no_overwrite

_PATCHED = False


def _restore_file_bundle_hardened(manifest, log):
    bundle_id = manifest['bundle_id']
    root = driver_bundle.bundle_dir(bundle_id)
    created = []

    try:
        # Required filters can be either bundle-owned (persisted under filter/)
        # or pre-existing system filters. Bundle-owned files are restored only
        # through the no-overwrite installer; system-owned files are validated
        # in place and never replaced.
        for item in manifest.get('required_filters', []):
            name = item if isinstance(item, str) else item.get('name', '')
            if not name:
                continue
            persistent = os.path.join(root, 'filter', driver_bundle.safe_name(name))
            if os.path.isfile(persistent):
                driver_installer.validate_binary(persistent, f'恢复过滤器 {name}')
                destination = os.path.join(
                    driver_installer.cups_program_dir('filter'),
                    driver_bundle.safe_name(name))
                destination, was_created = _install_no_overwrite(
                    persistent, destination, 0o755, f'CUPS filter {name}')
                driver_installer.validate_binary(destination, f'恢复过滤器 {name}')
                if was_created:
                    created.append((destination, driver_bundle.sha256_file(destination)))
            else:
                from driver_validation import find_cups_program
                target = find_cups_program('filter', name)
                if not target:
                    raise DriverValidationError(
                        'DRIVER_BUNDLE_RESTORE_FAILED', f'恢复缺少 filter：{name}')
                driver_installer.validate_binary(target, f'系统过滤器 {name}')

        backend_records = []
        for item in manifest.get('backends', []):
            name = item.get('name', '') if isinstance(item, dict) else str(item or '')
            if not name:
                continue
            recorded_path = item.get('persistent_path', '') if isinstance(item, dict) else ''
            persistent = recorded_path if recorded_path and os.path.isfile(recorded_path) else os.path.join(
                root, 'backend', driver_bundle.safe_name(name))
            if not os.path.isfile(persistent):
                raise DriverValidationError(
                    'DRIVER_BUNDLE_RESTORE_FAILED', f'恢复缺少 backend：{name}')
            driver_installer.validate_backend(persistent)
            destination = os.path.join(
                driver_installer.cups_program_dir('backend'),
                driver_bundle.safe_name(name))
            destination, was_created = _install_no_overwrite(
                persistent, destination, 0o755, f'CUPS backend {name}')
            info = driver_installer.validate_backend(destination)
            if was_created:
                created.append((destination, driver_bundle.sha256_file(destination)))
            backend_records.append({
                'name': name,
                'system_path': destination,
                'persistent_path': persistent,
                **info,
            })

        new_ppds = []
        for item in manifest.get('ppd_files', []):
            name = item.get('name') or os.path.basename(item.get('persistent_path', '') or '')
            if not name:
                raise DriverValidationError('DRIVER_BUNDLE_RESTORE_FAILED', '恢复记录缺少 PPD 文件名')
            recorded_path = item.get('persistent_path', '') or ''
            persistent = recorded_path if recorded_path and os.path.isfile(recorded_path) else os.path.join(
                root, 'ppd', driver_bundle.safe_name(name, 'driver.ppd'))
            if not os.path.isfile(persistent):
                raise DriverValidationError(
                    'DRIVER_BUNDLE_RESTORE_FAILED', f'恢复缺少 PPD：{name}')

            driver_installer.validate_ppd_syntax(persistent)
            destination = driver_installer._ppd_system_path(bundle_id, name)
            destination, was_created = _install_no_overwrite(
                persistent, destination, 0o644, f'PPD {name}')
            if was_created:
                created.append((destination, driver_bundle.sha256_file(destination)))

            meta = driver_installer.validate_ppd_dependencies(destination)
            model_name = driver_installer.discover_model_for_ppd(destination)
            if not model_name:
                raise DriverValidationError(
                    'DRIVER_NOT_DISCOVERABLE', f'恢复后 CUPS 未发现 PPD：{name}')
            new_item = dict(item)
            new_item.update({
                'system_path': destination,
                'persistent_path': persistent,
                'model_name': model_name,
                'manufacturer': meta.get('manufacturer', ''),
                'model': meta.get('model_name', ''),
                'nickname': meta.get('nickname', ''),
            })
            new_ppds.append(new_item)

        manifest['ppd_files'] = new_ppds
        manifest['backends'] = backend_records
        manifest['dependency_status'] = 'validated'
        manifest['validation_state'] = 'BOUND' if manifest.get('bound_printers') else 'CUPS_VALIDATED'
        # A container/image recreation invalidates the previous real-print proof.
        # Revalidation of files is not equivalent to physical output verification.
        manifest['print_verification'] = 'not_run_after_restore'
        driver_bundle.write_manifest(manifest)
        log.append(f'{bundle_id}: PPD/filter/backend collision-safe 恢复并重新验证通过')
        return manifest
    except Exception:
        _cleanup_created(created)
        raise


def apply_driver_restore_hardening():
    global _PATCHED
    if _PATCHED:
        return
    driver_installer._restore_file_bundle = _restore_file_bundle_hardened
    _PATCHED = True

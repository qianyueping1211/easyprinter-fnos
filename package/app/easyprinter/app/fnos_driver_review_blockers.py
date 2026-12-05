"""PR #381 formal-review blockers: binding, physical proof, archive DEB persistence and quarantine."""
import logging
import os
import time

import driver_bundle
import driver_installer
from driver_validation import DriverValidationError, available_models

logger = logging.getLogger(__name__)
_PATCHED = False
_ORIGINAL_INITIAL_MANIFEST = None


def _load_all():
    return list(driver_bundle.list_manifests())


def _write(manifest):
    driver_bundle.write_manifest(manifest)
    return manifest


def _binding_entry(manifest, printer_name):
    for item in manifest.get('bound_printers') or []:
        if isinstance(item, dict) and item.get('printer_name') == printer_name:
            return item
    return None


def _recompute_state(manifest):
    state = str(manifest.get('validation_state') or '')
    if state not in ('CUPS_VALIDATED', 'BOUND', 'PRINT_VERIFIED'):
        return manifest
    bindings = [x for x in manifest.get('bound_printers') or [] if isinstance(x, dict) and x.get('printer_name')]
    proofs = manifest.get('print_verifications') or {}
    any_passed = any(
        isinstance(proofs.get(item['printer_name']), dict)
        and proofs[item['printer_name']].get('status') == 'passed'
        for item in bindings
    )
    any_pending = any(
        isinstance(proofs.get(item['printer_name']), dict)
        and proofs[item['printer_name']].get('status') == 'pending_physical_confirmation'
        for item in bindings
    )
    any_failed = any(
        isinstance(proofs.get(item['printer_name']), dict)
        and proofs[item['printer_name']].get('status') == 'failed'
        for item in bindings
    )
    if any_passed:
        manifest['validation_state'] = 'PRINT_VERIFIED'
        manifest['print_verification'] = 'passed'
    elif bindings:
        manifest['validation_state'] = 'BOUND'
        manifest['print_verification'] = (
            'pending_physical_confirmation' if any_pending else 'failed' if any_failed else 'not_run')
    else:
        manifest['validation_state'] = 'CUPS_VALIDATED'
        manifest['print_verification'] = 'not_run'
    return manifest


def _remove_printer_from_manifest(manifest, printer_name):
    changed = False
    bindings = []
    for item in manifest.get('bound_printers') or []:
        if isinstance(item, dict) and item.get('printer_name') == printer_name:
            changed = True
            continue
        bindings.append(item)
    manifest['bound_printers'] = bindings
    proofs = dict(manifest.get('print_verifications') or {})
    if printer_name in proofs:
        proofs.pop(printer_name, None)
        manifest['print_verifications'] = proofs
        changed = True
    pending = manifest.get('pending_physical_confirmation')
    if isinstance(pending, dict) and pending.get('printer_name') == printer_name:
        manifest.pop('pending_physical_confirmation', None)
        changed = True
    if changed:
        _recompute_state(manifest)
    return changed


def unbind_printer(printer_name):
    printer_name = str(printer_name or '').strip()
    if not printer_name:
        return 0
    changed = 0
    for manifest in _load_all():
        if _remove_printer_from_manifest(manifest, printer_name):
            _write(manifest)
            changed += 1
    return changed


def mark_bundle_bound_unique(bundle_id, printer_name, driver_name=''):
    printer_name = str(printer_name or '').strip()
    if not bundle_id or not printer_name:
        return False
    manifests = _load_all()
    target = next((m for m in manifests if m.get('bundle_id') == bundle_id), None)
    if not target or target.get('validation_state') not in ('CUPS_VALIDATED', 'BOUND', 'PRINT_VERIFIED'):
        return False
    now = time.time()
    for manifest in manifests:
        was_target = manifest.get('bundle_id') == bundle_id
        changed = _remove_printer_from_manifest(manifest, printer_name)
        if was_target:
            bindings = list(manifest.get('bound_printers') or [])
            bindings.append({
                'printer_name': printer_name,
                'driver_name': str(driver_name or ''),
                'bound_at': now,
            })
            manifest['bound_printers'] = bindings
            proofs = dict(manifest.get('print_verifications') or {})
            proofs.pop(printer_name, None)
            manifest['print_verifications'] = proofs
            manifest.pop('pending_physical_confirmation', None)
            _recompute_state(manifest)
            if manifest.get('validation_state') == 'CUPS_VALIDATED':
                manifest['validation_state'] = 'BOUND'
            changed = True
        if changed:
            _write(manifest)
    return True


def normalize_unique_bindings():
    manifests = _load_all()
    winners = {}
    for manifest in manifests:
        for item in manifest.get('bound_printers') or []:
            if not isinstance(item, dict) or not item.get('printer_name'):
                continue
            key = item['printer_name']
            score = (float(item.get('bound_at') or 0), float(manifest.get('updated_at') or 0))
            current = winners.get(key)
            if current is None or score > current[0]:
                winners[key] = (score, manifest.get('bundle_id'))
    changed_count = 0
    for manifest in manifests:
        keep = []
        changed = False
        for item in manifest.get('bound_printers') or []:
            if not isinstance(item, dict) or not item.get('printer_name'):
                keep.append(item)
                continue
            winner = winners.get(item['printer_name'])
            if winner and winner[1] != manifest.get('bundle_id'):
                proofs = dict(manifest.get('print_verifications') or {})
                proofs.pop(item['printer_name'], None)
                manifest['print_verifications'] = proofs
                pending = manifest.get('pending_physical_confirmation')
                if isinstance(pending, dict) and pending.get('printer_name') == item['printer_name']:
                    manifest.pop('pending_physical_confirmation', None)
                changed = True
                continue
            keep.append(item)
        if changed:
            manifest['bound_printers'] = keep
            _recompute_state(manifest)
            _write(manifest)
            changed_count += 1
    return changed_count


def bundle_for_printer_unique(printer_name):
    matches = [m for m in _load_all() if _binding_entry(m, printer_name)]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        logger.error('Ambiguous driver bundle binding for queue %s: %s', printer_name,
                     [m.get('bundle_id') for m in matches])
    return None


def _verification_record(manifest, printer_name):
    proofs = dict(manifest.get('print_verifications') or {})
    record = dict(proofs.get(printer_name) or {})
    return proofs, record


def start_physical_confirmation(printer_name, bundle_id, cups_job_id, details=None):
    manifest = bundle_for_printer_unique(printer_name)
    if not manifest or manifest.get('bundle_id') != bundle_id:
        raise DriverValidationError('DRIVER_BUNDLE_BINDING_MISMATCH', '打印队列当前绑定的驱动 bundle 已变化，请重新执行验证')
    try:
        cups_job_id = int(cups_job_id)
    except Exception:
        cups_job_id = 0
    if cups_job_id <= 0:
        raise DriverValidationError('DRIVER_PHYSICAL_CONFIRMATION_STALE', '缺少有效 CUPS job id，不能进入物理确认阶段')
    details = dict(details or {})
    pending = {
        'printer_name': printer_name,
        'bundle_id': bundle_id,
        'cups_job_id': cups_job_id,
        'cups_state': 'completed',
        'created_at': time.time(),
        'details': details,
    }
    proofs, record = _verification_record(manifest, printer_name)
    record.update(pending)
    record['status'] = 'pending_physical_confirmation'
    proofs[printer_name] = record
    manifest['print_verifications'] = proofs
    manifest['pending_physical_confirmation'] = pending
    manifest['validation_state'] = 'BOUND'
    manifest['print_verification'] = 'pending_physical_confirmation'
    manifest['last_print_verification'] = details
    return _write(manifest)


def confirm_physical_verification(printer_name, bundle_id, cups_job_id, correct, details=None):
    manifest = bundle_for_printer_unique(printer_name)
    if not manifest or manifest.get('bundle_id') != bundle_id:
        raise DriverValidationError('DRIVER_BUNDLE_BINDING_MISMATCH', '打印队列当前绑定的驱动 bundle 已变化，请重新执行验证')
    pending = manifest.get('pending_physical_confirmation')
    try:
        cups_job_id = int(cups_job_id)
    except Exception:
        cups_job_id = 0
    if (not isinstance(pending, dict)
            or pending.get('printer_name') != printer_name
            or pending.get('bundle_id') != bundle_id
            or int(pending.get('cups_job_id') or 0) != cups_job_id):
        raise DriverValidationError('DRIVER_PHYSICAL_CONFIRMATION_STALE', '验证记录已过期或不匹配当前 bundle/printer/job，请重新打印验证页')
    proofs, record = _verification_record(manifest, printer_name)
    record.update(dict(details or {}))
    record['cups_job_id'] = cups_job_id
    record['bundle_id'] = bundle_id
    record['printer_name'] = printer_name
    record['physical_confirmed_at'] = time.time()
    manifest.pop('pending_physical_confirmation', None)
    if bool(correct):
        record['status'] = 'passed'
        record['physical_output_correct'] = True
        proofs[printer_name] = record
        manifest['print_verifications'] = proofs
        manifest['validation_state'] = 'PRINT_VERIFIED'
        manifest['print_verification'] = 'passed'
        manifest['last_verified_at'] = time.time()
        manifest.pop('last_error_code', None)
        manifest.pop('last_error', None)
    else:
        record['status'] = 'failed'
        record['physical_output_correct'] = False
        proofs[printer_name] = record
        manifest['print_verifications'] = proofs
        manifest['validation_state'] = 'BOUND'
        manifest['print_verification'] = 'failed'
        manifest['last_error_code'] = 'DRIVER_PHYSICAL_OUTPUT_FAILED'
        manifest['last_error'] = '用户确认验证页存在空白、乱码、缺失或其他物理输出问题'
    manifest['last_print_verification'] = record
    return _write(manifest)


def mark_print_verification_guarded(printer_name, success, details=None):
    """Compatibility wrapper: success means CUPS-completed only, never physical PRINT_VERIFIED."""
    manifest = bundle_for_printer_unique(printer_name)
    if not manifest:
        return None
    details = dict(details or {})
    if success:
        return start_physical_confirmation(
            printer_name, manifest.get('bundle_id', ''), details.get('cups_job_id', 0), details)
    proofs, record = _verification_record(manifest, printer_name)
    record.update(details)
    record['status'] = 'failed'
    record['failed_at'] = time.time()
    proofs[printer_name] = record
    manifest['print_verifications'] = proofs
    manifest.pop('pending_physical_confirmation', None)
    manifest['validation_state'] = 'BOUND'
    manifest['print_verification'] = 'failed'
    manifest['last_error_code'] = 'DRIVER_PRINT_VERIFY_FAILED'
    manifest['last_error'] = str(details.get('message') or details.get('cups_state') or 'print verification failed')[:1000]
    manifest['last_print_verification'] = record
    return _write(manifest)


def _unique_deb_asset_name(path, ordinal):
    digest = driver_bundle.sha256_file(path)
    base = driver_bundle.safe_name(os.path.basename(path), 'driver.deb')
    return f'{int(ordinal):03d}-{digest[:16]}-{base}'


def _candidate_model_names_from_package_files(infos):
    models = set()
    paths = set()
    for info in infos:
        try:
            files = driver_installer._package_files(info['package'])
        except Exception:
            continue
        for path in files:
            low = path.lower()
            if not low.endswith(('.ppd', '.ppd.gz')) or not os.path.isfile(path):
                continue
            real = os.path.realpath(path)
            paths.add(real)
            try:
                model = driver_installer.discover_model_for_ppd(path)
                if model:
                    models.add(model)
            except Exception:
                pass
            for root in (driver_installer.CUPS_MODEL_DIR, driver_installer.CUPS_PPD_DIR):
                try:
                    rel = os.path.relpath(real, os.path.realpath(root))
                    if not rel.startswith('..'):
                        models.add(rel)
                except Exception:
                    pass
    return models, paths


def quarantined_driver_models():
    models = set()
    for manifest in _load_all():
        for model in manifest.get('quarantined_models') or []:
            if model:
                models.add(str(model))
    return models


def quarantined_driver_paths():
    paths = set()
    for manifest in _load_all():
        for path in manifest.get('quarantined_ppd_paths') or []:
            if path:
                paths.add(os.path.realpath(str(path)))
    return paths


def is_driver_model_quarantined(model):
    return str(model or '') in quarantined_driver_models()


def is_driver_path_quarantined(path):
    try:
        return os.path.realpath(str(path or '')) in quarantined_driver_paths()
    except Exception:
        return False


def install_deb_bundle_quarantined(deb_paths, manifest, log, *, persist_embedded=True):
    infos = []
    root = driver_bundle.bundle_dir(manifest['bundle_id'])
    persisted = []
    for ordinal, path in enumerate(deb_paths, 1):
        info = driver_installer._precheck_deb(path)
        infos.append(info)
        if persist_embedded:
            saved = driver_bundle.copy_into_bundle(
                manifest['bundle_id'], 'source', path,
                name=_unique_deb_asset_name(path, ordinal))
            persisted.append(os.path.relpath(saved, root))
    manifest['package_names'] = [x['package'] for x in infos]
    manifest['package_versions'] = {x['package']: x['version'] for x in infos}
    manifest['architecture'] = ','.join(sorted(set(x['architecture'] for x in infos)))
    manifest['depends'] = {x['package']: x.get('depends', '') for x in infos}
    if persisted:
        manifest['source_files'] = list(dict.fromkeys((manifest.get('source_files') or []) + persisted))
    manifest['dependency_status'] = 'prechecked'
    driver_installer._save_state(manifest, 'PRECHECKED')

    before = set(available_models())
    driver_installer._apt_install_debs(deb_paths, log)
    after = set(available_models())
    owned_models, owned_paths = _candidate_model_names_from_package_files(infos)
    quarantine = set(manifest.get('quarantined_models') or [])
    quarantine.update(after - before)
    quarantine.update(owned_models)
    qpaths = set(manifest.get('quarantined_ppd_paths') or [])
    qpaths.update(owned_paths)
    manifest['quarantined_models'] = sorted(quarantine)
    manifest['quarantined_ppd_paths'] = sorted(qpaths)
    manifest['quarantine_reason'] = 'installed_pending_cups_validation'
    _write(manifest)

    verified_versions = {}
    for info in infos:
        status = driver_installer._package_status(info['package'])
        installed_version = status.get('version') or ''
        installed_arch = (status.get('architecture') or '').lower()
        if installed_version and installed_version != info['version']:
            raise DriverValidationError(
                'DRIVER_INSTALL_FAILED',
                f'{info["package"]} 安装版本 {installed_version} 与上传 DEB 版本 {info["version"]} 不一致')
        if installed_arch and installed_arch not in ('amd64', 'all'):
            raise DriverValidationError('DRIVER_ARCH_MISMATCH', f'{info["package"]} 安装后架构为 {installed_arch}')
        verified_versions[info['package']] = installed_version or info['version']
    manifest['package_versions'] = verified_versions
    manifest['dependency_status'] = 'installed'
    driver_installer._save_state(manifest, 'INSTALLED', installed_at=time.time())

    driver_installer.require_cups_ready()
    installed = driver_installer._validate_installed_package_files(infos)
    manifest.update(installed)
    manifest['dependency_status'] = 'validated'
    manifest['quarantined_models'] = []
    manifest['quarantined_ppd_paths'] = []
    manifest['quarantine_reason'] = ''
    driver_installer._save_state(manifest, 'CUPS_VALIDATED')
    return manifest


def initial_manifest_preserve_quarantine(file_path, original_filename):
    bundle_id, _ = driver_bundle.bundle_id_for(file_path, original_filename)
    previous = None
    try:
        previous = driver_bundle.load_manifest(bundle_id)
    except Exception:
        previous = None
    manifest = _ORIGINAL_INITIAL_MANIFEST(file_path, original_filename)
    if previous:
        for key in ('quarantined_models', 'quarantined_ppd_paths', 'quarantine_reason'):
            if previous.get(key):
                manifest[key] = previous.get(key)
        _write(manifest)
    return manifest


def _patch_cups_manager(cups_manager_module):
    cls = cups_manager_module.CupsManager
    original_available = cls._get_available_ppds
    original_delete = cls.delete_printer

    def available_filtered(self, *args, **kwargs):
        items = original_available(self, *args, **kwargs)
        denied = quarantined_driver_models()
        if isinstance(items, dict):
            return {k: v for k, v in items.items() if k not in denied}
        return [item for item in list(items or []) if item not in denied]

    def delete_and_unbind(self, name):
        ok = original_delete(self, name)
        if ok:
            unbind_printer(name)
        return ok

    cls._get_available_ppds = available_filtered
    cls.delete_printer = delete_and_unbind


def apply_driver_review_blockers(cups_manager_module=None):
    global _PATCHED, _ORIGINAL_INITIAL_MANIFEST
    if _PATCHED:
        return
    if cups_manager_module is None:
        import cups_manager as cups_manager_module
    _ORIGINAL_INITIAL_MANIFEST = driver_installer._initial_manifest
    driver_installer._initial_manifest = initial_manifest_preserve_quarantine
    driver_installer._install_deb_bundle = install_deb_bundle_quarantined
    driver_installer.mark_bundle_bound = mark_bundle_bound_unique
    driver_installer.unbind_printer = unbind_printer
    driver_installer.bundle_for_printer = bundle_for_printer_unique
    driver_installer.mark_print_verification = mark_print_verification_guarded
    driver_installer.start_physical_confirmation = start_physical_confirmation
    driver_installer.confirm_physical_verification = confirm_physical_verification
    driver_installer.quarantined_driver_models = quarantined_driver_models
    driver_installer.quarantined_driver_paths = quarantined_driver_paths
    driver_installer.is_driver_model_quarantined = is_driver_model_quarantined
    driver_installer.is_driver_path_quarantined = is_driver_path_quarantined
    _patch_cups_manager(cups_manager_module)
    normalize_unique_bindings()
    _PATCHED = True

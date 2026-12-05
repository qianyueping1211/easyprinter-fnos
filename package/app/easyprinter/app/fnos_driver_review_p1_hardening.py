"""PR #381 review P1 lifecycle hardening.

This layer keeps the already-reviewed driver contract and closes lifecycle gaps:

* every container/image restore attempt invalidates old per-queue physical-print
  proofs before any restore validation can succeed or fail;
* failed quarantine remains immutable audit history;
* a failed DEB quarantine is effective until a validated successor proves that
  it is the current installed owner of the relevant package set and is newer
  than the failed package version(s);
* historical validated manifests that no longer match dpkg cannot clear a newer
  failed installation;
* package-less/file ownership is fail-safe: it may supersede only with an
  explicit directional relation plus current on-disk asset identity.
"""
import os
import time
import uuid

import driver_bundle
import driver_installer
import fnos_driver_review_blockers as review

_PATCHED = False
_ORIGINAL_FILE_RESTORE = None
_ORIGINAL_DEB_RESTORE = None
_VALIDATED_STATES = {'CUPS_VALIDATED', 'BOUND', 'PRINT_VERIFIED'}
_VALID_ARCHES = {'amd64', 'all'}
_RUNTIME_TOKEN_PATH = os.environ.get(
    'EASYPRINTER_DRIVER_RUNTIME_TOKEN_PATH',
    '/run/easyprinter-driver-runtime-id')
_FALLBACK_RUNTIME_TOKEN = uuid.uuid4().hex


def _read_runtime_token(path):
    try:
        with open(path, 'r', encoding='ascii') as handle:
            value = handle.read(128).strip()
        if value and re_safe_token(value):
            return value
    except OSError:
        pass
    return ''


def re_safe_token(value):
    return bool(value) and all(ch.isalnum() or ch in '-_.' for ch in str(value))


def _restore_runtime_token():
    """Return a token stable for this container writable-layer lifetime.

    ``/run`` survives application-process restarts in the same container but is
    recreated with the container.  Persisting the token there gives one logical
    restore generation per container runtime instead of incrementing once for
    every helper invocation/retry.
    """
    path = _RUNTIME_TOKEN_PATH
    current = _read_runtime_token(path)
    if current:
        return current

    token = uuid.uuid4().hex
    try:
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            os.write(fd, token.encode('ascii'))
            os.fsync(fd)
        finally:
            os.close(fd)
        return token
    except FileExistsError:
        current = _read_runtime_token(path)
        return current or _FALLBACK_RUNTIME_TOKEN
    except OSError:
        # Fail safe if /run is unexpectedly unavailable.  The process-local
        # token is stable across retries, though a process restart will create a
        # fresh generation and therefore invalidate proofs again rather than
        # reusing an old proof.
        return _FALLBACK_RUNTIME_TOKEN


def invalidate_physical_proofs_before_restore(manifest, runtime_token=None):
    """Invalidate old physical proof before any restore validation is attempted."""
    token = str(runtime_token or _restore_runtime_token())
    previous_token = str(manifest.get('restore_runtime_token') or '')

    if previous_token != token:
        try:
            generation = int(manifest.get('restore_generation') or 0) + 1
        except Exception:
            generation = 1
        manifest['restore_generation'] = generation
        manifest['restore_runtime_token'] = token
        manifest['physical_proofs_invalidated_at'] = time.time()

    # Always clear proof-derived fields, including repeat attempts in the same
    # runtime generation.  Generation increments only when the runtime token
    # changes, so failed->successful retry does not double-count a rebuild.
    manifest['print_verifications'] = {}
    manifest.pop('pending_physical_confirmation', None)
    manifest.pop('last_verified_at', None)
    manifest.pop('last_print_verification', None)
    manifest['validation_state'] = (
        'BOUND' if manifest.get('bound_printers') else 'CUPS_VALIDATED')
    manifest['print_verification'] = 'not_run_after_restore'
    driver_bundle.write_manifest(manifest)
    return manifest


def _restore_with_proof_invalidation(restore_func, manifest, log):
    manifest = invalidate_physical_proofs_before_restore(manifest)
    if isinstance(log, list):
        log.append(
            f"{manifest.get('bundle_id', '')}: restore 尝试前旧 physical proofs 已失效")
    restored = restore_func(manifest, log)
    if isinstance(log, list):
        log.append(
            f"{restored.get('bundle_id', '')}: 驱动恢复验证通过，必须逐队列重新真实打印确认")
    return restored


def _restore_file_bundle_p1(manifest, log):
    return _restore_with_proof_invalidation(_ORIGINAL_FILE_RESTORE, manifest, log)


def _restore_deb_bundle_p1(manifest, log):
    return _restore_with_proof_invalidation(_ORIGINAL_DEB_RESTORE, manifest, log)


def _packages(manifest):
    return {str(x) for x in (manifest.get('package_names') or []) if x}


def _package_versions(manifest):
    raw = manifest.get('package_versions') or {}
    if not isinstance(raw, dict):
        return {}
    return {str(k): str(v) for k, v in raw.items() if k and v is not None}


def _models(manifest):
    result = set()
    for item in manifest.get('ppd_files') or []:
        if not isinstance(item, dict):
            continue
        model = str(item.get('model_name') or '').strip()
        if model:
            result.add(model)
    return result


def _paths(manifest):
    result = set()
    for item in manifest.get('ppd_files') or []:
        if not isinstance(item, dict):
            continue
        for key in ('system_path', 'persistent_path'):
            value = str(item.get(key) or '').strip()
            if value:
                result.add(os.path.realpath(value))
    return result


def _explicitly_supersedes(owner_manifest, failed_manifest):
    failed_id = str(failed_manifest.get('bundle_id') or '')
    if not failed_id:
        return False
    return failed_id in {
        str(x) for x in (owner_manifest.get('supersedes_bundle_ids') or []) if x
    }


def _package_status(package, cache=None):
    if cache is not None and package in cache:
        return cache[package]
    try:
        status = driver_installer._package_status(package)
    except Exception:
        status = None
    if cache is not None:
        cache[package] = status
    return status


def _is_current_package_owner(manifest, status_cache=None):
    """True only when every uploaded DEB package still owns its recorded version."""
    packages = sorted(_packages(manifest))
    versions = _package_versions(manifest)
    if not packages:
        return False

    for package in packages:
        expected = str(versions.get(package) or '').strip()
        if not expected:
            return False
        status = _package_status(package, status_cache)
        if not isinstance(status, dict):
            return False
        installed_version = str(status.get('version') or '').strip()
        installed_arch = str(status.get('architecture') or '').strip().lower()
        if installed_version != expected or installed_arch not in _VALID_ARCHES:
            return False
    return True


def _version_is_newer(candidate, previous, cache=None):
    """Use Debian's own version semantics; failure to prove ordering is fail-safe."""
    candidate = str(candidate or '').strip()
    previous = str(previous or '').strip()
    if not candidate or not previous or candidate == previous:
        return False
    key = (candidate, previous)
    if cache is not None and key in cache:
        return cache[key]
    try:
        rc, _out, _err = driver_installer._run(
            ['dpkg', '--compare-versions', candidate, 'gt', previous], timeout=10)
        result = rc == 0
    except Exception:
        result = False
    if cache is not None:
        cache[key] = result
    return result


def _is_directional_package_successor(failed, owner, version_cache=None):
    """Require current owner to cover the failed DEB package set and move forward."""
    failed_packages = _packages(failed)
    owner_packages = set(owner.get('packages') or set())
    if not failed_packages or not failed_packages.issubset(owner_packages):
        return False

    failed_versions = _package_versions(failed)
    owner_versions = owner.get('versions') or {}
    newer_seen = False
    for package in sorted(failed_packages):
        old_version = str(failed_versions.get(package) or '').strip()
        new_version = str(owner_versions.get(package) or '').strip()
        if not old_version or not new_version:
            return False
        if new_version == old_version:
            continue
        if not _version_is_newer(new_version, old_version, version_cache):
            return False
        newer_seen = True

    return newer_seen or _explicitly_supersedes(owner['manifest'], failed)


def _current_file_ppd_records(manifest):
    """Return package-less PPD records whose current system bytes equal persistence."""
    current = []
    for item in manifest.get('ppd_files') or []:
        if not isinstance(item, dict):
            continue
        system_path = str(item.get('system_path') or '').strip()
        persistent_path = str(item.get('persistent_path') or '').strip()
        if not system_path or not persistent_path:
            continue
        if (not os.path.isfile(system_path) or os.path.islink(system_path)
                or not os.path.isfile(persistent_path) or os.path.islink(persistent_path)):
            continue
        try:
            if driver_bundle.sha256_file(system_path) != driver_bundle.sha256_file(persistent_path):
                continue
        except OSError:
            continue
        current.append(item)
    return current


def _validated_owners(manifests):
    """Return only validated manifests that can prove current ownership now."""
    owners = []
    status_cache = {}
    for manifest in manifests:
        if str(manifest.get('validation_state') or '') not in _VALIDATED_STATES:
            continue
        packages = _packages(manifest)
        if packages:
            if not _is_current_package_owner(manifest, status_cache):
                continue
            owners.append({
                'bundle_id': str(manifest.get('bundle_id') or ''),
                'packages': packages,
                'versions': _package_versions(manifest),
                'models': _models(manifest),
                'paths': _paths(manifest),
                'kind': 'deb',
                'manifest': manifest,
            })
            continue

        current_ppds = _current_file_ppd_records(manifest)
        if not current_ppds:
            continue
        models = {
            str(item.get('model_name') or '').strip()
            for item in current_ppds if str(item.get('model_name') or '').strip()
        }
        paths = set()
        for item in current_ppds:
            for key in ('system_path', 'persistent_path'):
                value = str(item.get(key) or '').strip()
                if value:
                    paths.add(os.path.realpath(value))
        owners.append({
            'bundle_id': str(manifest.get('bundle_id') or ''),
            'packages': set(),
            'versions': {},
            'models': models,
            'paths': paths,
            'kind': 'file',
            'manifest': manifest,
        })
    return owners


def _owner_can_supersede(failed, owner, *, model='', path='', version_cache=None):
    if owner['bundle_id'] == str(failed.get('bundle_id') or ''):
        return False
    if model and model not in owner['models']:
        return False
    if path and os.path.realpath(str(path)) not in owner['paths']:
        return False

    if owner.get('kind') == 'deb':
        return _is_directional_package_successor(failed, owner, version_cache)

    return _explicitly_supersedes(owner['manifest'], failed)


def _is_model_superseded(failed, model, owners, version_cache=None):
    return any(
        _owner_can_supersede(
            failed, owner, model=model, version_cache=version_cache)
        for owner in owners
    )


def _is_path_superseded(failed, path, owners, version_cache=None):
    return any(
        _owner_can_supersede(
            failed, owner, path=path, version_cache=version_cache)
        for owner in owners
    )


def effective_quarantined_driver_models():
    manifests = list(driver_bundle.list_manifests())
    owners = _validated_owners(manifests)
    version_cache = {}
    active = set()
    for manifest in manifests:
        for model in manifest.get('quarantined_models') or []:
            model = str(model or '').strip()
            if model and not _is_model_superseded(
                    manifest, model, owners, version_cache=version_cache):
                active.add(model)
    return active


def effective_quarantined_driver_paths():
    manifests = list(driver_bundle.list_manifests())
    owners = _validated_owners(manifests)
    version_cache = {}
    active = set()
    for manifest in manifests:
        for path in manifest.get('quarantined_ppd_paths') or []:
            path = str(path or '').strip()
            if path and not _is_path_superseded(
                    manifest, path, owners, version_cache=version_cache):
                active.add(os.path.realpath(path))
    return active


def is_driver_model_quarantined_effective(model):
    return str(model or '') in effective_quarantined_driver_models()


def is_driver_path_quarantined_effective(path):
    try:
        return os.path.realpath(str(path or '')) in effective_quarantined_driver_paths()
    except Exception:
        return False


def current_validated_custom_drivers():
    """Expose only validated custom PPDs whose bundle still owns current bytes/packages."""
    manifests = list(driver_bundle.list_manifests())
    owners = {owner['bundle_id']: owner for owner in _validated_owners(manifests)}
    denied_models = effective_quarantined_driver_models()
    denied_paths = effective_quarantined_driver_paths()
    result = {}

    for manifest in manifests:
        bundle_id = str(manifest.get('bundle_id') or '')
        owner = owners.get(bundle_id)
        if not owner:
            continue
        current_file_records = None
        if owner.get('kind') == 'file':
            current_file_records = {id(item) for item in _current_file_ppd_records(manifest)}
        for ppd in manifest.get('ppd_files') or []:
            if not isinstance(ppd, dict):
                continue
            if current_file_records is not None and id(ppd) not in current_file_records:
                continue
            model_name = str(ppd.get('model_name') or '').strip()
            path = str(ppd.get('system_path') or ppd.get('persistent_path') or '').strip()
            if not model_name or not path or not os.path.isfile(path):
                continue
            real = os.path.realpath(path)
            if model_name in denied_models or real in denied_paths:
                continue
            result[model_name] = {
                'path': path,
                'bundle_id': bundle_id,
                'state': manifest.get('validation_state', ''),
                'ppd': ppd,
                'manifest': manifest,
            }
    return result


def apply_driver_review_p1_hardening():
    global _PATCHED, _ORIGINAL_FILE_RESTORE, _ORIGINAL_DEB_RESTORE
    if _PATCHED:
        return

    _ORIGINAL_FILE_RESTORE = driver_installer._restore_file_bundle
    _ORIGINAL_DEB_RESTORE = driver_installer._restore_deb_bundle
    driver_installer._restore_file_bundle = _restore_file_bundle_p1
    driver_installer._restore_deb_bundle = _restore_deb_bundle_p1

    review.quarantined_driver_models = effective_quarantined_driver_models
    review.quarantined_driver_paths = effective_quarantined_driver_paths
    review.is_driver_model_quarantined = is_driver_model_quarantined_effective
    review.is_driver_path_quarantined = is_driver_path_quarantined_effective
    driver_installer.quarantined_driver_models = effective_quarantined_driver_models
    driver_installer.quarantined_driver_paths = effective_quarantined_driver_paths
    driver_installer.is_driver_model_quarantined = is_driver_model_quarantined_effective
    driver_installer.is_driver_path_quarantined = is_driver_path_quarantined_effective
    driver_installer.validated_custom_drivers = current_validated_custom_drivers
    _PATCHED = True

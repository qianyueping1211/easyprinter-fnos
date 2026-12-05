import hashlib
import json
import os
import re
import shutil
import sys
from pathlib import PurePosixPath

APP_DIR = '/app'
DATA_DIR = os.environ.get('DATA_DIR', '/data')
HOTFIX_ROOT = os.path.join(DATA_DIR, 'update', 'hotfix')
CURRENT_DIR = os.path.join(HOTFIX_ROOT, 'current')
CURRENT_MANIFEST = os.path.join(CURRENT_DIR, 'manifest.json')
CURRENT_FILES = os.path.join(CURRENT_DIR, 'files')

# Image-owned floor, not persisted under /data or overridden by old Compose ENV.
# This image already contains the complete hf1/hf2 application changes.
BUNDLED_HOTFIX_VERSION = '1.7.8-hf2'


def hotfix_is_bundled(version):
    """Only compare recognized release versions; unknown formats are not skipped."""
    def parts(value):
        match = re.fullmatch(r'(\d+)\.(\d+)\.(\d+)-hf(\d+)', str(value or ''))
        return tuple(map(int, match.groups())) if match else None
    candidate, floor = parts(version), parts(BUNDLED_HOTFIX_VERSION)
    return candidate is not None and floor is not None and candidate <= floor

# The updater/bootstrap/security spine must only change through a full Docker
# image release. A hotfix may change application logic/templates/static assets,
# but it cannot replace the code that validates or applies future hotfixes.
PROTECTED_ROOT_FILES = {
    'config.py',
    'runtime_entry.py',
    'hotfix_bootstrap.py',
    'fnos_update_manager.py',
    'fnos_launch_security.py',
    'fnos_account_lifecycle.py',
    'fnos_version_runtime.py',
}
_ALLOWED_STATIC_SUFFIXES = {
    '.html', '.css', '.js', '.json', '.svg', '.png', '.jpg', '.jpeg', '.webp',
}


def safe_hotfix_path(value):
    text = str(value or '').replace('\\', '/').strip('/')
    if not text or '\x00' in text:
        return None
    path = PurePosixPath(text)
    if path.is_absolute() or any(part in ('', '.', '..') for part in path.parts):
        return None
    if len(path.parts) == 1:
        if path.name in PROTECTED_ROOT_FILES or path.suffix.lower() != '.py':
            return None
        return path.as_posix()
    if path.parts[0] not in ('templates', 'static'):
        return None
    if path.suffix.lower() not in _ALLOWED_STATIC_SUFFIXES:
        return None
    return path.as_posix()


def _sha256(path):
    digest = hashlib.sha256()
    with open(path, 'rb') as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def _atomic_copy(source, destination):
    os.makedirs(os.path.dirname(destination), exist_ok=True)
    temporary = destination + '.hotfix-tmp'
    with open(source, 'rb') as src, open(temporary, 'wb') as dst:
        shutil.copyfileobj(src, dst, 1024 * 1024)
        dst.flush()
        os.fsync(dst.fileno())
    os.replace(temporary, destination)


def load_current_manifest():
    try:
        with open(CURRENT_MANIFEST, 'r', encoding='utf-8') as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def apply_persistent_hotfix():
    """Re-apply the verified persistent overlay before importing application code.

    `/app` belongs to the Docker image and is recreated on a container restart.
    The verified hotfix overlay lives under `/data`, so this bootstrap restores
    it before `cloud_account_app`/Flask are imported. Corrupt overlays are
    ignored rather than partially copied into the running application.
    """
    manifest = load_current_manifest()
    version = str(manifest.get('hotfix_version') or manifest.get('version') or '')
    if hotfix_is_bundled(version):
        # Preserve the overlay for rollback to the original Docker image.
        os.environ.pop('EASYPRINTER_ACTIVE_HOTFIX', None)
        return {'active': False, 'applied': 0, 'bundled': BUNDLED_HOTFIX_VERSION}
    files = manifest.get('files') if isinstance(manifest, dict) else None
    if not isinstance(files, list) or not files:
        return {'active': False, 'applied': 0}

    verified = []
    for item in files:
        if not isinstance(item, dict):
            raise RuntimeError('Invalid hotfix manifest entry')
        relative = safe_hotfix_path(item.get('path'))
        expected = str(item.get('sha256') or '').lower()
        if not relative or len(expected) != 64:
            raise RuntimeError('Unsafe hotfix manifest path/hash')
        source = os.path.join(CURRENT_FILES, *PurePosixPath(relative).parts)
        if not os.path.isfile(source) or _sha256(source) != expected:
            raise RuntimeError('Persistent hotfix overlay verification failed: ' + relative)
        verified.append((relative, source))

    for relative, source in verified:
        destination = os.path.join(APP_DIR, *PurePosixPath(relative).parts)
        _atomic_copy(source, destination)

    version = str(manifest.get('hotfix_version') or manifest.get('version') or '')
    if version:
        os.environ['EASYPRINTER_ACTIVE_HOTFIX'] = version
    print('[EasyPrinter] persistent hotfix applied: {} ({} files)'.format(version or 'unknown', len(verified)), file=sys.stderr)
    return {'active': True, 'version': version, 'applied': len(verified)}

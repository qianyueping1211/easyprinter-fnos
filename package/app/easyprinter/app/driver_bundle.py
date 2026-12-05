"""Persistent, collision-safe metadata and source storage for vendor drivers."""
import hashlib
import json
import os
import re
import shutil
import tempfile
import time

DRIVER_ROOT = os.environ.get('EASYPRINTER_DRIVER_ROOT', '/data/drivers')
BUNDLES_ROOT = os.path.join(DRIVER_ROOT, 'bundles')

def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, 'rb') as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()

def safe_name(name, fallback='driver'):
    base = os.path.basename(str(name or fallback))
    value = re.sub(r'[^A-Za-z0-9._+-]+', '_', base).strip('._')
    return (value or fallback)[:180]

def bundle_id_for(path, original_filename=''):
    digest = sha256_file(path)
    stem = safe_name(original_filename or os.path.basename(path), 'driver')
    stem = re.sub(r'\.(ppd\.gz|tar\.gz|tar\.bz2|tar\.xz|deb|ppd|zip|tgz|tbz2|txz|tar)$', '', stem, flags=re.I)
    stem = (stem or 'driver')[:40]
    return f'{stem}-{digest[:20]}', digest

def bundle_dir(bundle_id):
    return os.path.join(BUNDLES_ROOT, safe_name(bundle_id, 'bundle'))

def ensure_bundle_dirs(bundle_id):
    root = bundle_dir(bundle_id)
    for part in ('source', 'ppd', 'filter', 'backend'):
        os.makedirs(os.path.join(root, part), exist_ok=True)
    return root

def copy_into_bundle(bundle_id, category, src, name=None, executable=None):
    if category not in ('source', 'ppd', 'filter', 'backend'):
        raise ValueError('invalid bundle category')
    root = ensure_bundle_dirs(bundle_id)
    dest = os.path.join(root, category, safe_name(name or os.path.basename(src)))
    shutil.copy2(src, dest)
    if executable is True:
        os.chmod(dest, 0o755)
    elif category == 'ppd':
        os.chmod(dest, 0o644)
    return dest

def manifest_path(bundle_id):
    return os.path.join(bundle_dir(bundle_id), 'manifest.json')

def write_manifest(manifest):
    manifest = dict(manifest or {})
    bundle_id = manifest.get('bundle_id')
    if not bundle_id:
        raise ValueError('bundle_id is required')
    root = ensure_bundle_dirs(bundle_id)
    manifest['updated_at'] = time.time()
    manifest.setdefault('manifest_version', 1)
    path = os.path.join(root, 'manifest.json')
    fd, tmp = tempfile.mkstemp(prefix='.manifest-', suffix='.json', dir=root)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as handle:
            json.dump(manifest, handle, ensure_ascii=False, indent=2, sort_keys=True)
            handle.flush(); os.fsync(handle.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp): os.unlink(tmp)
    return path

def load_manifest(bundle_id):
    with open(manifest_path(bundle_id), 'r', encoding='utf-8') as handle:
        return json.load(handle)

def list_manifests():
    result = []
    if not os.path.isdir(BUNDLES_ROOT): return result
    for name in sorted(os.listdir(BUNDLES_ROOT)):
        path = os.path.join(BUNDLES_ROOT, name, 'manifest.json')
        if not os.path.isfile(path): continue
        try:
            with open(path, 'r', encoding='utf-8') as handle: item = json.load(handle)
            if isinstance(item, dict) and item.get('bundle_id'): result.append(item)
        except Exception: continue
    return result

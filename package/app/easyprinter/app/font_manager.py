import os
import subprocess
import tempfile
from pathlib import Path

from werkzeug.utils import secure_filename

FONT_DIR = Path(os.environ.get('EASYPRINTER_FONT_DIR', '/usr/share/fonts/easyprinter'))
LO_PROFILE_ROOT = Path(os.environ.get('EASYPRINTER_LIBREOFFICE_PROFILE', '/data/libreoffice-profile'))
LO_HOME_ROOT = Path(os.environ.get('EASYPRINTER_LIBREOFFICE_HOME', '/data/libreoffice-home'))
ALLOWED_EXTENSIONS = {'.ttf', '.ttc', '.otf'}
MAX_FONT_SIZE = 50 * 1024 * 1024


def _scan(path):
    try:
        result = subprocess.run(
            ['fc-scan', '--format', '%{family}\n%{style}\n%{fullname}\n', str(path)],
            capture_output=True, text=True, timeout=10,
            env=dict(os.environ, LC_ALL='C', LANG='C', LANGUAGE='C'))
        if result.returncode != 0:
            return None
        lines = [line.strip() for line in result.stdout.splitlines() if line.strip()]
        if not lines:
            return None
        return {'family': lines[0], 'style': lines[1] if len(lines) > 1 else '',
                'fullname': lines[2] if len(lines) > 2 else lines[0]}
    except Exception:
        return None


def refresh_cache():
    """Refresh the *global* Fontconfig cache used by LibreOffice.

    1.6.4 refreshed only the upload directory.  That is enough for fc-scan but
    not reliable for a new headless LibreOffice process, especially after a
    mounted font directory changes underneath an already-created user profile.
    Refresh all Fontconfig caches and invalidate only LO/font caches -- never
    user documents or application settings.
    """
    FONT_DIR.mkdir(parents=True, exist_ok=True)
    try:
        result = subprocess.run(
            ['fc-cache', '-f'], capture_output=True, text=True, timeout=120,
            env=dict(os.environ, LC_ALL='C', LANG='C', LANGUAGE='C'))
        if result.returncode != 0:
            return False, (result.stderr or result.stdout or '').strip()

        # Old persistent profiles may cache font discovery.  Conversions in
        # 1.6.5 use an isolated profile, but remove stale cache directories too
        # so diagnostics and any legacy invocation see the newly uploaded font.
        for cache in (LO_HOME_ROOT / '.cache' / 'fontconfig',
                      LO_PROFILE_ROOT / 'user' / 'cache'):
            if cache.exists():
                import shutil
                shutil.rmtree(cache, ignore_errors=True)
        try:
            LO_PROFILE_ROOT.mkdir(parents=True, exist_ok=True)
            (LO_PROFILE_ROOT / '.font-generation').write_text(str(__import__('time').time()))
        except Exception:
            pass
        return True, (result.stderr or result.stdout or '').strip()
    except Exception as exc:
        return False, str(exc)



def _match_family(name):
    try:
        result = subprocess.run(
            ['fc-match', '-f', '%{family}|%{file}\n', str(name or '')],
            capture_output=True, text=True, timeout=8,
            env=dict(os.environ, LC_ALL='C', LANG='C', LANGUAGE='C'))
        line = (result.stdout or '').splitlines()[0].strip() if result.returncode == 0 and result.stdout else ''
        family, _, path = line.partition('|')
        return family.strip(), path.strip()
    except Exception:
        return '', ''

def list_fonts():
    FONT_DIR.mkdir(parents=True, exist_ok=True)
    rows = []
    for path in sorted(FONT_DIR.iterdir(), key=lambda p: p.name.lower()):
        if not path.is_file() or path.suffix.lower() not in ALLOWED_EXTENSIONS:
            continue
        meta = _scan(path) or {}
        family = meta.get('family', '')
        primary_family = family.split(',')[0].strip() if family else meta.get('fullname', '')
        active_family, active_file = _match_family(primary_family)
        try:
            active_uploaded = bool(active_file and Path(active_file).resolve().parent == FONT_DIR.resolve())
        except Exception:
            active_uploaded = False
        rows.append({'filename': path.name, 'size': path.stat().st_size,
                     'family': family, 'style': meta.get('style', ''),
                     'fullname': meta.get('fullname', ''),
                     'active_family': active_family, 'active_file': active_file,
                     'active_uploaded': active_uploaded})
    return rows


def import_font(storage, refresh=True):
    if not storage or not storage.filename:
        raise ValueError('请选择字体文件')
    original = os.path.basename(storage.filename)
    suffix = Path(original).suffix.lower()
    if suffix not in ALLOWED_EXTENSIONS:
        raise ValueError('仅支持 TTF / TTC / OTF 字体文件')
    filename = secure_filename(original)
    if not filename or not filename.lower().endswith(suffix):
        filename = 'font' + suffix
    FONT_DIR.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix='font-upload-', suffix=suffix, dir=str(FONT_DIR))
    os.close(fd)
    tmp = Path(tmp_name)
    try:
        storage.save(str(tmp))
        size = tmp.stat().st_size
        if size <= 0 or size > MAX_FONT_SIZE:
            raise ValueError('字体文件为空或超过 50MB')
        meta = _scan(tmp)
        if not meta:
            raise ValueError('字体文件无法被 Fontconfig 识别，可能已损坏')
        target = FONT_DIR / filename
        counter = 1
        while target.exists():
            target = FONT_DIR / f'{Path(filename).stem}-{counter}{suffix}'
            counter += 1
        os.replace(tmp, target)
        if refresh:
            ok, message = refresh_cache()
            if not ok:
                try:
                    target.unlink()
                except OSError:
                    pass
                raise ValueError('字体缓存刷新失败：' + (message or 'fc-cache failed'))
        meta['filename'] = target.name
        meta['size'] = target.stat().st_size
        return meta
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def delete_font(filename, refresh=True):
    safe = os.path.basename(filename or '')
    path = (FONT_DIR / safe).resolve()
    root = FONT_DIR.resolve()
    if path.parent != root or path.suffix.lower() not in ALLOWED_EXTENSIONS:
        return False
    if not path.exists():
        return False
    path.unlink()
    if refresh:
        refresh_cache()
    return True

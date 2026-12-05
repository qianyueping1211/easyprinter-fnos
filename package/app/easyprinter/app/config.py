import hashlib
import hmac
import json
import os
import secrets

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get('DATA_DIR', '/data')
DB_PATH = os.path.join(DATA_DIR, 'db', 'easyprinter.db')
UPLOAD_DIR = os.path.join(DATA_DIR, 'uploads')
PREVIEW_DIR = os.path.join(DATA_DIR, 'previews')
LOG_DIR = os.path.join(DATA_DIR, 'logs')
CONFIG_PATH = os.path.join(DATA_DIR, 'config.json')
STATIC_DIR = os.path.join(BASE_DIR, 'static')
DOWNLOAD_DIR = os.path.join(STATIC_DIR, 'downloads')
SECURITY_DIR = os.path.join(DATA_DIR, 'security')
SESSION_SECRET_PATH = os.path.join(SECURITY_DIR, 'flask_session_secret')

WEB_PORT = int(os.environ.get('WEB_PORT', '6310'))
AIRPRINT_ENABLED = os.environ.get('AIRPRINT_ENABLED', 'true').lower() == 'true'
HOST = '0.0.0.0'

for _directory in (os.path.dirname(DB_PATH), UPLOAD_DIR, PREVIEW_DIR, LOG_DIR, DOWNLOAD_DIR):
    os.makedirs(_directory, exist_ok=True)
os.makedirs(SECURITY_DIR, mode=0o700, exist_ok=True)
try:
    os.chmod(SECURITY_DIR, 0o700)
except OSError:
    pass


def _persistent_secret_key():
    supplied = str(os.environ.get('SECRET_KEY', '') or '').strip()
    if supplied and supplied != 'easyprinter-fnos-2026-secret-key' and len(supplied) >= 32:
        return supplied
    try:
        with open(SESSION_SECRET_PATH, 'r', encoding='utf-8') as handle:
            existing = handle.read().strip()
        if len(existing) >= 32:
            try:
                os.chmod(SESSION_SECRET_PATH, 0o600)
            except OSError:
                pass
            return existing
    except OSError:
        pass
    generated = secrets.token_urlsafe(48)
    tmp = SESSION_SECRET_PATH + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as handle:
        handle.write(generated)
        handle.flush()
        os.fsync(handle.fileno())
    os.chmod(tmp, 0o600)
    os.replace(tmp, SESSION_SECRET_PATH)
    return generated


SECRET_KEY = _persistent_secret_key()

ALLOWED_EXTENSIONS = {
    'pdf', 'doc', 'docx', 'xls', 'xlsx', 'ppt', 'pptx', 'wps', 'csv',
    'odt', 'ods', 'odp', 'txt', 'rtf',
    'jpg', 'jpeg', 'png', 'gif', 'bmp', 'tiff', 'webp'
}

MAX_UPLOAD_SIZE = 100 * 1024 * 1024

DEFAULT_CONFIG = {
    'airprint_enabled': True,
    'default_paper_size': 'A4',
    'default_orientation': 'portrait',
    'default_color_mode': 'color',
    'default_duplex': 'none',
    'default_copies': 1,
    'auth_enabled': True,
    'username': 'admin',
    'password_hash': '',
    'qr_code_enabled': True,
    'auto_delete_jobs_hours': 48,
    'supplies_monitor_enabled': True,
    'supplies_alert_threshold': 10,
    'supplies_check_interval': 600,
    'supplies_alert_cooldown': 3600,
    'supplies_page_yield': 1200,
    'snmp_community': 'public',
    'bark_enabled': False,
    'bark_server': 'https://api.day.app',
    'bark_key': '',
    'bark_sound': 'alarm',
    'bark_group': 'EasyPrinter',
    'pushdeer_enabled': False,
    'pushdeer_server': 'https://api2.pushdeer.com',
    'pushdeer_key': '',
    'serverchan_enabled': False,
    'serverchan_key': '',
}

CLOUD_ONLY_KEYS = {
    'pdd_enabled', 'pdd_pid', 'pdd_api_url', 'pdd_api_key', 'pdd_search_url',
    'ai_driver_enabled', 'ai_driver_base_url', 'ai_driver_api_key',
    'ai_driver_model', 'ai_driver_timeout',
}

PBKDF2_ITERATIONS = max(200000, int(os.environ.get('EASYPRINTER_PASSWORD_PBKDF2_ITERATIONS', '260000') or 260000))


def hash_password(password, salt=None):
    salt = str(salt or secrets.token_hex(16))
    digest = hashlib.pbkdf2_hmac(
        'sha256', str(password).encode('utf-8'), salt.encode('utf-8'), PBKDF2_ITERATIONS)
    return 'pbkdf2_sha256${}${}${}'.format(PBKDF2_ITERATIONS, salt, digest.hex())


def verify_password(password, password_hash):
    value = str(password_hash or '')
    if value.startswith('pbkdf2_sha256$'):
        parts = value.split('$')
        if len(parts) != 4:
            return False
        try:
            iterations = int(parts[1])
            if iterations < 100000 or iterations > 2000000:
                return False
            salt = parts[2]
            expected = parts[3]
            actual = hashlib.pbkdf2_hmac(
                'sha256', str(password).encode('utf-8'), salt.encode('utf-8'), iterations).hex()
            return hmac.compare_digest(actual, expected)
        except Exception:
            return False
    if '$' not in value:
        return False
    salt, expected = value.split('$', 1)
    actual = hashlib.sha256((salt + str(password)).encode('utf-8')).hexdigest()
    return hmac.compare_digest(actual, expected)


def password_hash_needs_upgrade(password_hash):
    return not str(password_hash or '').startswith('pbkdf2_sha256$')


def load_config():
    if os.path.exists(CONFIG_PATH):
        try:
            try:
                os.chmod(CONFIG_PATH, 0o600)
            except OSError:
                pass
            with open(CONFIG_PATH, 'r', encoding='utf-8') as f:
                cfg = json.load(f)
            merged = DEFAULT_CONFIG.copy()
            merged.update(cfg)
            for key in CLOUD_ONLY_KEYS:
                merged.pop(key, None)
            if not merged.get('password_hash'):
                merged['password_hash'] = hash_password('admin123')
                save_config(merged)
            return merged
        except Exception:
            pass
    cfg = DEFAULT_CONFIG.copy()
    cfg['password_hash'] = hash_password('admin123')
    save_config(cfg)
    return cfg


def save_config(cfg):
    directory = os.path.dirname(CONFIG_PATH)
    os.makedirs(directory, mode=0o700, exist_ok=True)
    cfg = {key: value for key, value in cfg.items() if key not in CLOUD_ONLY_KEYS}
    tmp = CONFIG_PATH + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.chmod(tmp, 0o600)
    os.replace(tmp, CONFIG_PATH)
    try:
        os.chmod(CONFIG_PATH, 0o600)
    except OSError:
        pass
"""Production hardening for the fnOS Virtual Client V2 bridge.

Kept separate from the protocol implementation so the compatibility surface
stays easy to compare with the Windows host while production-only invariants
(idempotency, token expiry, reinstall identity, retention and reprint safety)
remain explicit and testable.
"""

import hmac
import logging
import os
import shutil
import threading
import time
import uuid
from functools import wraps

from flask import flash, redirect, request, url_for
from werkzeug.utils import secure_filename

import config
import models

logger = logging.getLogger('easyprinter.virtual-client.hardening')

_MAINTENANCE_SECONDS = 10 * 60
_ORPHAN_PART_SECONDS = 60 * 60
_ORPHAN_FINAL_SECONDS = 24 * 60 * 60


def _atomic_pairing_code(store):
    """Consume a one-time pairing code atomically.

    The protocol route calls verify_pairing_code() and consume_pairing_code()
    separately. Under an 8-thread Waitress server two requests could otherwise
    both verify the same code before either request invalidates it. The
    replacement below validates and invalidates the expiry row in one guarded
    SQL update; the later consume call becomes intentionally harmless.
    """
    if getattr(store, '_atomic_pairing_installed', False):
        return

    def verify_pairing_code(code):
        supplied = str(code or '').strip()
        if not supplied:
            return False
        now = time.time()
        with models.db_cursor() as cur:
            cur.execute("SELECT value FROM virtual_client_settings WHERE key='pairing_code'")
            row_code = cur.fetchone()
            cur.execute("SELECT value FROM virtual_client_settings WHERE key='pairing_code_expires_at'")
            row_expiry = cur.fetchone()
            if not row_code or not row_expiry:
                return False
            current = str(row_code['value'] or '')
            raw_expiry = str(row_expiry['value'] or '0')
            try:
                expires_at = float(raw_expiry or 0)
            except Exception:
                return False
            if expires_at <= now or not hmac.compare_digest(current, supplied):
                return False
            cur.execute("""
                UPDATE virtual_client_settings
                SET value='0'
                WHERE key='pairing_code_expires_at' AND value=?
                  AND EXISTS (
                      SELECT 1 FROM virtual_client_settings
                      WHERE key='pairing_code' AND value=?
                  )
            """, (raw_expiry, current))
            return cur.rowcount == 1

    store.verify_pairing_code = verify_pairing_code
    store.consume_pairing_code = lambda: None
    store._atomic_pairing_installed = True


def _race_safe_upload_claim(store):
    """Make request_id claiming deterministic under simultaneous retries."""
    if getattr(store, '_race_safe_claim_installed', False):
        return

    def claim_upload(request_id, client_id, share_id):
        now = time.time()
        with models.db_cursor() as cur:
            cur.execute('''
                INSERT OR IGNORE INTO virtual_upload_requests(
                    request_id, client_id, share_id, state, created_at, updated_at)
                VALUES (?, ?, ?, 'receiving', ?, ?)
            ''', (request_id, client_id, share_id, now, now))
            inserted = cur.rowcount == 1
            if inserted:
                return True, None
            cur.execute('SELECT * FROM virtual_upload_requests WHERE request_id=?', (request_id,))
            row = cur.fetchone()
            return False, (dict(row) if row else None)

    store.claim_upload = claim_upload
    store._race_safe_claim_installed = True


def _canonicalize_reinstall_identity(service):
    """Reuse the oldest authorization for the same Windows machine fingerprint."""
    if getattr(service, '_canonical_identity_installed', False):
        return
    original_identity = service._identity_from_payload

    def identity_from_payload(data):
        identity = original_identity(data)
        fingerprint = str(identity.get('machine_fingerprint') or '').strip()[:64]
        identity['machine_fingerprint'] = fingerprint
        if fingerprint:
            with models.db_cursor() as cur:
                cur.execute('''
                    SELECT client_id FROM virtual_clients
                    WHERE machine_fingerprint=?
                    ORDER BY CASE WHEN created_at > 0 THEN created_at ELSE 0 END ASC, client_id ASC
                    LIMIT 1
                ''', (fingerprint,))
                row = cur.fetchone()
            if row and row['client_id']:
                identity['client_id'] = str(row['client_id'])
        return identity

    service._identity_from_payload = identity_from_payload
    service._canonical_identity_installed = True


def _expire_join_tokens_and_records(store):
    """Expire approval hand-off tokens even when the NAS runs for months."""
    if getattr(store, '_join_expiry_installed', False):
        return
    original_get_join = store.get_join
    original_cleanup = store.cleanup

    def get_join(request_id):
        row = original_get_join(request_id)
        if not row:
            return row
        now = time.time()
        status = str(row.get('status') or '')
        expires_at = float(row.get('expires_at') or 0)
        if expires_at > 0 and expires_at <= now and status in ('pending', 'approved'):
            with models.db_cursor() as cur:
                cur.execute('''
                    UPDATE virtual_join_requests
                    SET status='expired', issued_token=''
                    WHERE request_id=? AND status=? AND expires_at<=?
                ''', (request_id, status, now))
            row['status'] = 'expired'
            row['issued_token'] = ''
        return row

    def cleanup():
        original_cleanup()
        now = time.time()
        with models.db_cursor() as cur:
            cur.execute("""
                UPDATE virtual_join_requests
                SET status='expired', issued_token=''
                WHERE status IN ('pending','approved') AND expires_at>0 AND expires_at<=?
            """, (now,))
            cur.execute("""
                DELETE FROM virtual_join_requests
                WHERE status IN ('approved','expired','rejected')
                  AND expires_at>0 AND expires_at<?
            """, (now - 86400,))

    store.get_join = get_join
    store.cleanup = cleanup
    store._join_expiry_installed = True


def _cleanup_virtual_orphans():
    """Bound crash leftovers without deleting any file referenced by a job."""
    root = os.path.join(config.UPLOAD_DIR, 'virtual')
    if not os.path.isdir(root):
        return 0
    referenced = set()
    with models.db_cursor() as cur:
        cur.execute("SELECT file_path FROM print_jobs WHERE file_path<>''")
        referenced.update(os.path.abspath(str(row['file_path'])) for row in cur.fetchall() if row['file_path'])
        cur.execute("SELECT file_path FROM virtual_upload_requests WHERE file_path<>''")
        referenced.update(os.path.abspath(str(row['file_path'])) for row in cur.fetchall() if row['file_path'])

    now = time.time()
    removed = 0
    for current_root, dirs, files in os.walk(root, topdown=False):
        for name in files:
            path = os.path.abspath(os.path.join(current_root, name))
            if path in referenced:
                continue
            try:
                age = now - os.path.getmtime(path)
            except OSError:
                continue
            threshold = _ORPHAN_PART_SECONDS if '.part-' in name else _ORPHAN_FINAL_SECONDS
            if age < threshold:
                continue
            try:
                os.remove(path)
                removed += 1
            except OSError:
                pass
        for name in dirs:
            try:
                os.rmdir(os.path.join(current_root, name))
            except OSError:
                pass
    if removed:
        logger.info('Removed %s orphaned Virtual Client upload artifact(s)', removed)
    return removed


def _install_maintenance(service):
    if getattr(service, '_maintenance_installed', False):
        return
    original_start = service.start
    original_stop = service.stop
    stop_event = threading.Event()
    state = {'thread': None}

    @wraps(original_start)
    def start():
        original_start()
        thread = state.get('thread')
        if thread and thread.is_alive():
            return
        stop_event.clear()

        def loop():
            while not stop_event.wait(_MAINTENANCE_SECONDS):
                try:
                    service.store.cleanup()
                    _cleanup_virtual_orphans()
                    now = time.time()
                    with service._pair_lock:
                        for key in list(service._pair_failures):
                            recent = [stamp for stamp in service._pair_failures.get(key, []) if now - stamp < 300]
                            if recent:
                                service._pair_failures[key] = recent
                            else:
                                service._pair_failures.pop(key, None)
                except Exception as exc:
                    logger.warning('Virtual Client maintenance pass failed: %s', exc)

        thread = threading.Thread(target=loop, name='fnos-virtual-client-maintenance', daemon=True)
        state['thread'] = thread
        thread.start()

    @wraps(original_stop)
    def stop():
        stop_event.set()
        return original_stop()

    service.start = start
    service.stop = stop
    service._maintenance_installed = True


def _install_reprint_extension_fix(base_app):
    """Reprint the stored bytes using their real on-disk suffix.

    Preview and Virtual Client jobs can intentionally keep the human document
    title (for example "报价单.docx") while the retained source is a rendered
    PDF. Copying those PDF bytes to a new .docx path makes LibreOffice attempt a
    second conversion and can break reprint. The replacement keeps display text
    unchanged but derives the replay path suffix from the actual stored file.
    """
    app = base_app.app
    if getattr(app, '_reprint_extension_fix_installed', False):
        return

    def reprint_job(job_id):
        job = models.get_job(job_id)
        if not job or job.get('status') != 'completed' or job.get('submitted_by') in ('cloud', 'external'):
            flash('该任务不能在 NAS 本地直接再次打印，请从原入口重新提交', 'error')
            return redirect(url_for('queue_page'))
        source_path = str(job.get('file_path') or '')
        if not source_path or not os.path.isfile(source_path):
            flash('原文件已不存在，请重新上传后打印', 'error')
            return redirect(url_for('queue_page'))

        printer_name = str(request.form.get('printer_name') or '').strip() or str(job.get('printer_name') or '')
        if not base_app.cups_mgr.get_printer(printer_name):
            printer_name = base_app.cups_mgr.get_default_printer() or str(job.get('printer_name') or '')
        if not printer_name or not base_app.cups_mgr.get_printer(printer_name):
            flash('原打印机当前不可用，请先检查打印机连接', 'error')
            return redirect(url_for('queue_page'))

        display = secure_filename(str(job.get('file_name') or '')) or 'file'
        display_base = os.path.splitext(display)[0].strip('._') or 'file'
        source_ext = os.path.splitext(source_path)[1]
        if not source_ext:
            source_ext = os.path.splitext(display)[1]
        replay_path = os.path.join(
            config.UPLOAD_DIR,
            '{}_reprint_{}{}'.format(uuid.uuid4().hex[:12], display_base[:120], source_ext),
        )
        try:
            shutil.copy2(source_path, replay_path)
            try:
                copies = int(request.form.get('copies', job.get('copies', 1)) or 1)
            except Exception:
                copies = int(job.get('copies') or 1)
            copies = max(1, min(99, copies))
            new_id = base_app.print_engine.submit_job(
                printer_name=printer_name,
                file_name=job.get('file_name') or os.path.basename(replay_path),
                file_path=replay_path,
                copies=copies,
                page_range=job.get('page_range', ''),
                paper_size=job.get('paper_size', 'A4'),
                orientation=job.get('orientation', 'portrait'),
                duplex=job.get('duplex', 'none'),
                color_mode=job.get('color_mode', 'color'),
                scale_mode=job.get('scale_mode', 'actual'),
                scale=job.get('scale', 100),
                margin=job.get('margin', 'normal'),
                submitted_by='reprint',
                original_file_path=job.get('original_file_path', ''),
            )
            flash('已再次提交打印（任务 #{}）'.format(new_id), 'success')
        except Exception as exc:
            try:
                os.remove(replay_path)
            except OSError:
                pass
            logger.exception('Reprint submission failed original_job=%s', job_id)
            flash('再次打印失败：{}'.format(str(exc)[:180]), 'error')
        return redirect(url_for('queue_page'))

    app.view_functions['reprint_job'] = reprint_job
    app._reprint_extension_fix_installed = True


def apply_virtual_client_hardening(service, base_app):
    """Install all production invariants before service.start()."""
    _atomic_pairing_code(service.store)
    _race_safe_upload_claim(service.store)
    _canonicalize_reinstall_identity(service)
    _expire_join_tokens_and_records(service.store)
    _install_maintenance(service)
    _install_reprint_extension_fix(base_app)
    return service

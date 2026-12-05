"""Bounded retention for fnOS local print sources.

Cloud jobs already use per-job work directories that are removed immediately.
This module only manages persistent local uploads after terminal jobs. History
rows remain in SQLite after the file bytes are removed.
"""

import logging
import os
import threading
import time

import config
import models

logger = logging.getLogger(__name__)
_TERMINAL = ('completed', 'failed', 'cancelled', 'canceled')


def ensure_legacy_schema():
    """Add retention metadata columns missing from older fnOS databases.

    Fresh installs already create original_file_path in models.init_db(). Older
    v1.5.x databases can predate that column while create_print_job() now writes
    it unconditionally. Run this synchronously before waitress starts so an
    upgrade cannot fail its first new print job.
    """
    with models.db_cursor() as cur:
        cur.execute('PRAGMA table_info(print_jobs)')
        columns = {str(row[1]) for row in cur.fetchall()}
        if 'original_file_path' not in columns:
            cur.execute("ALTER TABLE print_jobs ADD COLUMN original_file_path TEXT DEFAULT ''")
            logger.info('fnOS retention compatibility added original_file_path')


def _inside_uploads(path):
    value = os.path.abspath(str(path or ''))
    root = os.path.abspath(config.UPLOAD_DIR)
    return bool(value) and value.startswith(root + os.sep)


def _delete_if_safe(path):
    if not _inside_uploads(path):
        return False
    try:
        if os.path.isfile(path) or os.path.islink(path):
            os.remove(path)
            parent = os.path.dirname(path)
            # Remove empty job folders, never climbing above UPLOAD_DIR.
            root = os.path.abspath(config.UPLOAD_DIR)
            while parent.startswith(root + os.sep) and parent != root:
                try:
                    os.rmdir(parent)
                except OSError:
                    break
                parent = os.path.dirname(parent)
        return True
    except OSError as exc:
        logger.warning('Retention delete failed path=%s: %s', path, exc)
        return False


def purge_once():
    cfg = config.load_config()
    try:
        hours = int(cfg.get('auto_delete_jobs_hours', 48) or 48)
    except Exception:
        hours = 48
    hours = max(1, min(24 * 30, hours))
    cutoff = time.time() - hours * 3600

    # A path can be referenced by a retry/reprint row. Delete bytes only when
    # every reference is terminal and the newest reference is past retention.
    with models.db_cursor() as cur:
        cur.execute("""
            SELECT file_path,
                   MAX(CASE WHEN completed_at > 0 THEN completed_at ELSE submitted_at END) AS newest_terminal,
                   SUM(CASE WHEN status IN ('completed','failed','cancelled','canceled') THEN 0 ELSE 1 END) AS active_refs,
                   SUM(CASE WHEN submitted_by IN ('cloud','external') THEN 1 ELSE 0 END) AS excluded_refs
            FROM print_jobs
            WHERE file_path <> ''
            GROUP BY file_path
        """)
        groups = [dict(row) for row in cur.fetchall()]

    deleted = 0
    for row in groups:
        path = str(row.get('file_path') or '')
        if int(row.get('active_refs') or 0) != 0 or int(row.get('excluded_refs') or 0) != 0:
            continue
        if float(row.get('newest_terminal') or 0) <= 0 or float(row.get('newest_terminal') or 0) > cutoff:
            continue
        if not _inside_uploads(path):
            continue
        if _delete_if_safe(path):
            with models.db_cursor() as cur:
                cur.execute("""
                    UPDATE print_jobs
                    SET file_path='', original_file_path=''
                    WHERE file_path=? AND status IN ('completed','failed','cancelled','canceled')
                """, (path,))
            deleted += 1

    if deleted:
        logger.info('fnOS retention removed %s terminal print source(s), keep_hours=%s', deleted, hours)
    return deleted


def _loop(stop_event):
    # Clean once shortly after startup, then hourly. Cleanup never runs in the
    # print engine thread and therefore cannot block job claiming/CUPS I/O.
    stop_event.wait(30)
    while not stop_event.is_set():
        try:
            purge_once()
        except Exception as exc:
            logger.warning('fnOS retention pass failed: %s', exc)
        stop_event.wait(3600)


def start_retention_worker():
    # This runs after base_app.initialize() but before waitress starts accepting
    # requests, so legacy schema repair is complete before the first print job.
    ensure_legacy_schema()
    stop_event = threading.Event()
    thread = threading.Thread(target=_loop, args=(stop_event,), name='fnos-retention', daemon=True)
    thread.start()
    return stop_event

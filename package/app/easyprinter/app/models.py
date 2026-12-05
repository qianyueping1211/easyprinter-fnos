import sqlite3
import os
import time
from contextlib import contextmanager
from config import DB_PATH, UPLOAD_DIR
from print_error_messages import decorate_job, decorate_jobs


def get_db():
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


@contextmanager
def db_cursor():
    conn = get_db()
    try:
        cur = conn.cursor()
        yield cur
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db():
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    os.makedirs(UPLOAD_DIR, exist_ok=True)
    conn = get_db()
    cur = conn.cursor()

    cur.executescript('''
        CREATE TABLE IF NOT EXISTS print_jobs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            job_id_cups INTEGER DEFAULT 0,
            printer_name TEXT NOT NULL,
            file_name TEXT NOT NULL,
            file_path TEXT NOT NULL,
            original_file_path TEXT DEFAULT '',
            copies INTEGER DEFAULT 1,
            page_range TEXT DEFAULT '',
            paper_size TEXT DEFAULT 'A4',
            orientation TEXT DEFAULT 'portrait',
            duplex TEXT DEFAULT 'none',
            color_mode TEXT DEFAULT 'color',
            scale_mode TEXT DEFAULT 'actual',
            scale INTEGER DEFAULT 100,
            margin TEXT DEFAULT 'normal',
            cloud_job_id TEXT DEFAULT '',
            status TEXT DEFAULT 'pending',
            error_message TEXT DEFAULT '',
            submitted_by TEXT DEFAULT 'web',
            submitted_at REAL DEFAULT 0,
            started_at REAL DEFAULT 0,
            completed_at REAL DEFAULT 0,
            file_size INTEGER DEFAULT 0,
            page_count INTEGER DEFAULT 0
        );

        CREATE TABLE IF NOT EXISTS printer_configs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            printer_name TEXT UNIQUE NOT NULL,
            display_name TEXT DEFAULT '',
            is_default INTEGER DEFAULT 0,
            airprint_enabled INTEGER DEFAULT 1,
            location TEXT DEFAULT '',
            created_at REAL DEFAULT 0,
            updated_at REAL DEFAULT 0
        );

        CREATE TABLE IF NOT EXISTS app_settings (
            key TEXT PRIMARY KEY,
            value TEXT DEFAULT ''
        );

        CREATE INDEX IF NOT EXISTS idx_jobs_status ON print_jobs(status);
        CREATE INDEX IF NOT EXISTS idx_jobs_printer ON print_jobs(printer_name);
        CREATE INDEX IF NOT EXISTS idx_jobs_time ON print_jobs(submitted_at DESC);
    ''')
    # Additive migration for installations created by fnOS v1.5.x.
    cur.execute("PRAGMA table_info(print_jobs)")
    existing_cols = {row[1] for row in cur.fetchall()}
    for name, ddl in {
        'original_file_path': "TEXT DEFAULT ''",
        'scale_mode': "TEXT DEFAULT 'actual'",
        'scale': 'INTEGER DEFAULT 100',
        'margin': "TEXT DEFAULT 'normal'",
        'cloud_job_id': "TEXT DEFAULT ''",
        'page_count': 'INTEGER DEFAULT 0',
    }.items():
        if name not in existing_cols:
            cur.execute(f'ALTER TABLE print_jobs ADD COLUMN {name} {ddl}')
    cur.execute('CREATE INDEX IF NOT EXISTS idx_jobs_cloud_job ON print_jobs(cloud_job_id)')
    conn.commit()
    conn.close()


def create_print_job(printer_name, file_name, file_path, **kwargs):
    now = time.time()
    with db_cursor() as cur:
        cur.execute('''
            INSERT INTO print_jobs
            (printer_name, file_name, file_path, copies, page_range, paper_size,
             orientation, duplex, color_mode, scale_mode, scale, margin, cloud_job_id,
             status, submitted_by, submitted_at, file_size, page_count, original_file_path)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ''', (
            printer_name, file_name, file_path,
            kwargs.get('copies', 1),
            kwargs.get('page_range', ''),
            kwargs.get('paper_size', 'A4'),
            kwargs.get('orientation', 'portrait'),
            kwargs.get('duplex', 'none'),
            kwargs.get('color_mode', 'color'),
            kwargs.get('scale_mode', 'actual'),
            kwargs.get('scale', 100),
            kwargs.get('margin', 'normal'),
            kwargs.get('cloud_job_id', ''),
            kwargs.get('status', 'pending'),
            kwargs.get('submitted_by', 'web'),
            now,
            kwargs.get('file_size', 0),
            kwargs.get('page_count', 0),
            kwargs.get('original_file_path', ''),
        ))
        return cur.lastrowid


def get_job(job_id):
    with db_cursor() as cur:
        cur.execute('SELECT * FROM print_jobs WHERE id = ?', (job_id,))
        row = cur.fetchone()
        return decorate_job(dict(row)) if row else None


def claim_pending_job(job_id):
    """Atomically claim a pending queue item before any conversion/printing starts."""
    now = time.time()
    with db_cursor() as cur:
        cur.execute("UPDATE print_jobs SET status='processing', started_at=?, error_message='' WHERE id=? AND status='pending'", (now, job_id))
        return cur.rowcount == 1


def get_jobs(status=None, limit=100, offset=0):
    with db_cursor() as cur:
        if status:
            cur.execute('SELECT * FROM print_jobs WHERE status = ? ORDER BY submitted_at DESC LIMIT ? OFFSET ?',
                       (status, limit, offset))
        else:
            cur.execute('SELECT * FROM print_jobs ORDER BY submitted_at DESC LIMIT ? OFFSET ?',
                       (limit, offset))
        return decorate_jobs([dict(r) for r in cur.fetchall()])


def update_job(job_id, **kwargs):
    fields = []
    values = []
    for k, v in kwargs.items():
        fields.append(f'{k} = ?')
        values.append(v)
    if not fields:
        return
    values.append(job_id)
    with db_cursor() as cur:
        cur.execute(f'UPDATE print_jobs SET {", ".join(fields)} WHERE id = ?', values)



def _count_page_range(page_range, total_pages=0):
    """Count selected document pages; mirrors the Windows conservative fallback."""
    text = str(page_range or '').strip().lower()
    if not text or text == 'all':
        return max(1, int(total_pages or 0))
    selected = set()
    for part in text.split(','):
        part = part.strip()
        if not part:
            continue
        if '-' in part:
            left, right = part.split('-', 1)
            try:
                start, end = int(left), int(right)
            except Exception:
                continue
            if start <= 0 or end <= 0:
                continue
            if start > end:
                start, end = end, start
            if total_pages > 0:
                end = min(end, total_pages)
            if start <= end:
                selected.update(range(start, end + 1))
        else:
            try:
                page = int(part)
            except Exception:
                continue
            if page > 0 and (total_pages <= 0 or page <= total_pages):
                selected.add(page)
    return max(1, len(selected))


def get_printer_usage(printer_name, limit=2000):
    """Return Windows-compatible estimated printed page usage for one queue."""
    name = str(printer_name or '')
    now = time.time()
    since_30d = now - 30 * 86400
    printed_pages = 0
    recent_30d_pages = 0
    completed_jobs = 0
    with db_cursor() as cur:
        cur.execute("""
            SELECT copies, page_range, page_count, submitted_at, completed_at
            FROM print_jobs
            WHERE printer_name = ? AND status = 'completed'
            ORDER BY completed_at DESC, submitted_at DESC
            LIMIT ?
        """, (name, int(limit)))
        rows = cur.fetchall()
    for row in rows:
        completed_jobs += 1
        source_pages = max(0, int(row['page_count'] or 0))
        per_copy = _count_page_range(row['page_range'], source_pages)
        pages = max(1, int(row['copies'] or 1)) * per_copy
        printed_pages += pages
        stamp = float(row['completed_at'] or row['submitted_at'] or 0)
        if stamp >= since_30d:
            recent_30d_pages += pages
    if printed_pages <= 0 and completed_jobs > 0:
        printed_pages = completed_jobs
    return {
        'printed_pages': int(printed_pages),
        'recent_30d_pages': int(recent_30d_pages),
        'completed_jobs': int(completed_jobs),
    }

def get_printer_config(name):
    with db_cursor() as cur:
        cur.execute('SELECT * FROM printer_configs WHERE printer_name = ?', (name,))
        row = cur.fetchone()
        return dict(row) if row else None


def save_printer_config(printer_name, **kwargs):
    now = time.time()
    cfg = get_printer_config(printer_name)
    with db_cursor() as cur:
        if cfg:
            fields = []
            values = []
            for k, v in kwargs.items():
                fields.append(f'{k} = ?')
                values.append(v)
            values.append(now)
            values.append(printer_name)
            cur.execute(f'UPDATE printer_configs SET {", ".join(fields)}, updated_at = ? WHERE printer_name = ?',
                       values + [printer_name] if not values else values)
        else:
            cur.execute('''
                INSERT INTO printer_configs (printer_name, display_name, is_default, airprint_enabled, location, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            ''', (printer_name, kwargs.get('display_name', ''), kwargs.get('is_default', 0),
                  kwargs.get('airprint_enabled', 1), kwargs.get('location', ''), now, now))


def get_all_printer_configs():
    with db_cursor() as cur:
        cur.execute('SELECT * FROM printer_configs ORDER BY is_default DESC, printer_name')
        return [dict(r) for r in cur.fetchall()]


def delete_printer_config(printer_name):
    with db_cursor() as cur:
        cur.execute('DELETE FROM printer_configs WHERE printer_name = ?', (printer_name,))


def get_statistics():
    with db_cursor() as cur:
        cur.execute('SELECT COUNT(*) as total FROM print_jobs')
        total = cur.fetchone()['total']
        cur.execute('SELECT COUNT(*) as today FROM print_jobs WHERE submitted_at > ?',
                   (time.time() - 86400,))
        today = cur.fetchone()['today']
        cur.execute('SELECT status, COUNT(*) as cnt FROM print_jobs GROUP BY status')
        by_status = {r['status']: r['cnt'] for r in cur.fetchall()}
        return {'total': total, 'today': today, 'by_status': by_status}


def get_app_settings():
    settings = {}
    try:
        with db_cursor() as cur:
            cur.execute('SELECT key, value FROM app_settings')
            for row in cur.fetchall():
                settings[row['key']] = row['value'] or ''
    except Exception:
        pass
    return settings


def save_app_settings(settings_dict):
    with db_cursor() as cur:
        for k, v in settings_dict.items():
            cur.execute('INSERT OR REPLACE INTO app_settings (key, value) VALUES (?, ?)', (str(k), str(v) if v is not None else ''))
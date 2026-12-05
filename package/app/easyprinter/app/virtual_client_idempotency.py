"""Long-horizon idempotency recovery for Virtual Client V2.

`virtual_upload_requests` is a compact fast-path ledger and may be cleaned after
retention. The durable print history already stores `cloud_job_id` as
`virtual:<request_id>`. Rebuild the ledger from that history before accepting a
new claim so a very late network retry cannot create another physical job.
"""

import time

import models


def apply_virtual_client_history_idempotency(service):
    store = service.store
    if getattr(store, '_history_idempotency_installed', False):
        return store

    original_claim = store.claim_upload

    def claim_upload(request_id, client_id, share_id):
        with models.db_cursor() as cur:
            cur.execute('''
                SELECT id, file_path, submitted_at
                FROM print_jobs
                WHERE cloud_job_id=?
                ORDER BY id ASC
                LIMIT 1
            ''', ('virtual:' + str(request_id),))
            job = cur.fetchone()
            if job:
                now = time.time()
                created = float(job['submitted_at'] or now)
                cur.execute('''
                    INSERT OR IGNORE INTO virtual_upload_requests(
                        request_id, client_id, share_id, local_job_id, state,
                        file_path, error_message, created_at, updated_at)
                    VALUES (?, ?, ?, ?, 'accepted', ?, '', ?, ?)
                ''', (
                    request_id, client_id, share_id, int(job['id']),
                    str(job['file_path'] or ''), created, now,
                ))
                cur.execute('SELECT * FROM virtual_upload_requests WHERE request_id=?', (request_id,))
                row = cur.fetchone()
                return False, (dict(row) if row else {
                    'request_id': request_id,
                    'client_id': client_id,
                    'share_id': share_id,
                    'local_job_id': int(job['id']),
                    'state': 'accepted',
                    'file_path': str(job['file_path'] or ''),
                    'created_at': created,
                    'updated_at': now,
                })
        return original_claim(request_id, client_id, share_id)

    store.claim_upload = claim_upload
    store._history_idempotency_installed = True
    return store

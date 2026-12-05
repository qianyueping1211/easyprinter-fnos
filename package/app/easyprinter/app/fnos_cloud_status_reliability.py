import logging
import re
import time

from cloud_client import CloudApiError, CloudClient
from fnos_printer_observability import (
    forget_cloud_failure,
    get_cloud_failure_details,
    sanitize_cloud_text,
)

logger = logging.getLogger(__name__)
_applied = False

_TERMINAL_STATUSES = frozenset(('COMPLETED', 'FAILED', 'CANCELED'))
_NON_RETRYABLE_CODES = frozenset(('CLIENT_SESSION_STALE', 'CLIENT_AUTH_REQUIRED', 'INVALID_STATUS'))
_CONTROL_RE = re.compile(r'[\x00-\x1f\x7f]')
_URI_AUTHORITY_RE = re.compile(r'(?i)\b([a-z][a-z0-9+.-]*://)[^\s/]+')
_URI_CREDENTIAL_RE = re.compile(
    r'(?i)([?&](?:password|passwd|token|secret|api[_-]?key|key)=)[^&\s]+'
)
_original_heartbeat = CloudClient.heartbeat
_original_register = CloudClient.register
_original_process_job = None


def _pending_reports(self):
    pending = getattr(self, '_pending_terminal_status_reports', None)
    if not isinstance(pending, dict):
        pending = {}
        self._pending_terminal_status_reports = pending
    return pending


def _remember_terminal_report(self, job_id, body):
    if str(body.get('status') or '').upper() not in _TERMINAL_STATUSES:
        return
    _pending_reports(self)[str(job_id)] = dict(body)


def _forget_terminal_report(self, job_id):
    _pending_reports(self).pop(str(job_id), None)
    forget_cloud_failure(job_id)


def _flush_pending_terminal_reports(self):
    pending = _pending_reports(self)
    if not pending:
        return 0
    flushed = 0
    for job_id, body in list(pending.items()):
        try:
            self._post(
                '/api/v1/client/jobs/{}/status'.format(job_id),
                body,
                include_session=True,
            )
            pending.pop(job_id, None)
            forget_cloud_failure(job_id)
            flushed += 1
        except CloudApiError as exc:
            if str(exc.code or '').upper() in _NON_RETRYABLE_CODES:
                pending.pop(job_id, None)
                forget_cloud_failure(job_id)
                logger.warning(
                    'Dropping unrecoverable terminal status report job=%s status=%s code=%s',
                    job_id,
                    body.get('status'),
                    exc.code,
                )
        except Exception:
            pass
    return flushed


def _cloud_text(value, limit):
    text = _CONTROL_RE.sub('', sanitize_cloud_text(value, max(limit * 2, limit)))
    text = _URI_AUTHORITY_RE.sub(r'\1<endpoint>', text)
    text = _URI_CREDENTIAL_RE.sub(r'\1<redacted>', text)
    return text[:limit]


def _availability_dirty_jobs(self):
    dirty = getattr(self, '_printer_availability_dirty_jobs', None)
    if not isinstance(dirty, set):
        dirty = set()
        self._printer_availability_dirty_jobs = dirty
    return dirty


def _mark_printer_availability_dirty(self, job_id):
    job_key = str(job_id or '').strip()
    if not job_key:
        return
    with self._status_lock:
        _availability_dirty_jobs(self).add(job_key)


def _consume_printer_availability_dirty(self, job_id):
    """Consume one job-scoped observer signal for #395's heartbeat path."""
    job_key = str(job_id or '').strip()
    if not job_key:
        return False
    with self._status_lock:
        dirty = _availability_dirty_jobs(self)
        if job_key not in dirty:
            return False
        dirty.discard(job_key)
        return True


def _append_failure_observability(self, body, job_id):
    """Append diagnostics without changing the pipeline's authoritative error code.

    CUPS/IPP observations are presentation and availability signals only. They
    never replace body['error_code'], so server refund/quota/terminal semantics
    remain exactly those chosen by the normal print pipeline. Warning-only
    observations such as PRINTER_TONER_LOW remain diagnostic-only. An observed
    PRINTER_OFFLINE marks this job's printer availability dirty for #395's
    selective heartbeat path without changing the FAILED cause used for
    execution logic.
    """
    try:
        details = get_cloud_failure_details(job_id)
        if not isinstance(details, dict) or not details:
            return

        message = _cloud_text(details.get('error_message'), 500)
        reasons = _cloud_text(details.get('printer_state_reasons'), 1000)
        source = re.sub(
            r'[^A-Za-z0-9_.-]', '', str(details.get('error_source') or ''))[:32]
        observed_code = re.sub(
            r'[^A-Z0-9_]', '', str(details.get('observed_error_code') or '').upper())[:64]
        try:
            platform_job_id = int(details.get('platform_job_id') or 0)
        except Exception:
            platform_job_id = 0

        # Older cloud servers safely ignore these optional diagnostic fields.
        # display_error_code is presentation-only; observed_error_code remains
        # the raw diagnostic classification. Neither is authoritative.
        if message:
            body['error_message'] = message
        if source:
            body['error_source'] = source
        if reasons:
            body['printer_state_reasons'] = reasons
        if platform_job_id > 0:
            body['platform_job_id'] = platform_job_id
        if observed_code:
            body['observed_error_code'] = observed_code
            if observed_code != 'PRINTER_TONER_LOW':
                body['display_error_code'] = observed_code
            if observed_code == 'PRINTER_OFFLINE':
                _mark_printer_availability_dirty(self, job_id)
    except Exception as exc:
        logger.debug('Skipping fnOS failure observability metadata job=%s: %s', job_id, exc)


def _report_status_with_retry(self, job_id, status, error_code=''):
    """Report cloud job state with bounded retry plus reconnect reconciliation.

    Printing is never repeated here. Only the idempotent cloud status request is
    retried. If a terminal state cannot be delivered during a longer transient
    outage, it is retained in memory and retried after the next successful
    registration/heartbeat in the same client session.
    """
    normalized = str(status or '').strip().upper()
    body = {'status': normalized}
    if error_code:
        body['error_code'] = str(error_code).strip().upper()
    if normalized == 'FAILED':
        _append_failure_observability(self, body, job_id)

    attempts = 4 if normalized in _TERMINAL_STATUSES else 2
    delay = 0.35
    last_error = None

    for attempt in range(attempts):
        try:
            result = self._post(
                '/api/v1/client/jobs/{}/status'.format(job_id),
                body,
                include_session=True,
            )
            if normalized in _TERMINAL_STATUSES:
                _forget_terminal_report(self, job_id)
            return result
        except CloudApiError as exc:
            last_error = exc
            if str(exc.code or '').upper() in _NON_RETRYABLE_CODES:
                break
        except Exception as exc:
            last_error = exc

        if attempt + 1 < attempts:
            time.sleep(delay)
            delay = min(1.4, delay * 2.0)

    if normalized in _TERMINAL_STATUSES and not (
        isinstance(last_error, CloudApiError)
        and str(last_error.code or '').upper() in _NON_RETRYABLE_CODES
    ):
        _remember_terminal_report(self, job_id, body)
    elif normalized in _TERMINAL_STATUSES:
        forget_cloud_failure(job_id)

    logger.warning(
        'Unable to report cloud job status after %s attempt(s) job=%s status=%s deferred=%s: %s',
        attempts,
        job_id,
        normalized,
        normalized in _TERMINAL_STATUSES and str(job_id) in _pending_reports(self),
        last_error,
    )
    return None


def _process_job_with_availability_refresh(self, job):
    """Feed observer-only offline evidence into #395's existing refresh boolean.

    The process handler captured at install time remains authoritative for print
    status/error_code. This wrapper only consumes a job-scoped observer signal
    after processing and ORs it with #395's existing local PRINTER_OFFLINE
    refresh result.
    """
    job_id = str(job.get('job_id') or '').strip() if isinstance(job, dict) else ''
    handler = _original_process_job
    if handler is None:
        raise RuntimeError('fnOS cloud status reliability installed without a process handler')
    refresh_printer_availability = bool(handler(self, job))
    observed_dirty = _consume_printer_availability_dirty(self, job_id)
    return refresh_printer_availability or observed_dirty


def _heartbeat_and_flush(self):
    result = _original_heartbeat(self)
    flushed = _flush_pending_terminal_reports(self)
    if flushed:
        logger.info('Reconciled %s deferred fnOS terminal print status report(s)', flushed)
    return result


def _register_and_flush(self):
    result = _original_register(self)
    flushed = _flush_pending_terminal_reports(self)
    if flushed:
        logger.info('Reconciled %s deferred fnOS terminal print status report(s) after reconnect', flushed)
    return result


def apply_cloud_status_reliability():
    global _applied, _original_process_job
    if _applied:
        return

    # runtime_entry installs fnos_runtime_fixes and specialty compatibility
    # before this layer. Capture the handler now, not at module import time, so
    # the reliability wrapper preserves the production specialty/multi-source
    # processing chain instead of falling back to CloudClient's base handler.
    _original_process_job = CloudClient._process_job
    CloudClient._report_status = _report_status_with_retry
    CloudClient._process_job = _process_job_with_availability_refresh
    CloudClient.heartbeat = _heartbeat_and_flush
    CloudClient.register = _register_and_flush
    _applied = True
    logger.info(
        'fnOS cloud status reliability enabled: bounded retries + same-session terminal reconciliation'
    )

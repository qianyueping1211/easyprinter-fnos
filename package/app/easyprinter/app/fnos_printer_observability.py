import logging
import math
import os
import re
import shutil
import subprocess
import threading
import time
from urllib.parse import quote

import models
from print_engine import PrintEngine

logger = logging.getLogger(__name__)
_applied = False
_original_run_pipeline = None
_failure_lock = threading.RLock()
_cloud_failure_details = {}
_MAX_FAILURE_DETAILS = 128
_FAILURE_TTL_SECONDS = 3600
_DIAGNOSTIC_BUDGET_SECONDS = 6.0
_SINGLE_CALL_MAX_SECONDS = 3.5
_MIN_CALL_SECONDS = 0.25

_IPP_KEYS = frozenset((
    'job-state',
    'job-state-reasons',
    'job-state-message',
    'job-printer-state-reasons',
    'job-printer-state-message',
    'printer-state',
    'printer-state-reasons',
    'printer-state-message',
))

_CONTROL_RE = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]')
_URI_USERINFO_RE = re.compile(r'(?i)\b([a-z][a-z0-9+.-]*://)([^\s/@]+@)')
_IPV4_RE = re.compile(r'(?<![0-9])(?:\d{1,3}\.){3}\d{1,3}(?![0-9])')
_WINDOWS_PATH_RE = re.compile(r'(?i)(?<![\w])(?:[a-z]:\\(?:[^\s\\]+\\)*[^\s\\]*)')
_POSIX_LOCAL_PATH_RE = re.compile(
    r'(?<![\w])/(?:home|root|tmp|var|data|mnt|media|volume\d*|run|srv)/(?:[^\s]*)',
    re.I,
)


def _clean(value, limit=500):
    text = _CONTROL_RE.sub('', str(value or '')).strip()
    return text[:limit]


def sanitize_cloud_text(value, limit=500):
    """Lightly redact diagnostic free text before it leaves the fnOS device."""
    text = _clean(value, max(limit * 3, limit))
    if not text:
        return ''
    text = _URI_USERINFO_RE.sub(r'\1<redacted>@', text)
    text = _WINDOWS_PATH_RE.sub('<local-path>', text)
    text = _POSIX_LOCAL_PATH_RE.sub('<local-path>', text)
    text = _IPV4_RE.sub('<ip>', text)
    return text[:limit]


def _safe_platform_job_id(value):
    try:
        result = int(value or 0)
        return result if result > 0 else 0
    except Exception:
        return 0


def _cloud_safe_details(details):
    if not isinstance(details, dict):
        return {}
    source = re.sub(r'[^A-Za-z0-9_.-]', '', str(details.get('error_source') or ''))[:32]
    observed_code = re.sub(
        r'[^A-Z0-9_]', '', str(details.get('observed_error_code') or '').upper())[:64]
    payload = {
        'error_message': sanitize_cloud_text(details.get('error_message'), 500),
        'error_source': source,
        'platform_job_id': _safe_platform_job_id(details.get('platform_job_id')),
        'printer_state_reasons': sanitize_cloud_text(
            details.get('printer_state_reasons'), 1000),
        'observed_error_code': observed_code,
    }
    return {key: value for key, value in payload.items() if value not in ('', 0, None)}


def _prune_failure_details(now=None):
    now = float(now or time.time())
    expired = [key for key, value in _cloud_failure_details.items()
               if now - float(value.get('_recorded_at') or 0) > _FAILURE_TTL_SECONDS]
    for key in expired:
        _cloud_failure_details.pop(key, None)
    if len(_cloud_failure_details) > _MAX_FAILURE_DETAILS:
        oldest = sorted(
            _cloud_failure_details.items(),
            key=lambda item: float(item[1].get('_recorded_at') or 0),
        )[:len(_cloud_failure_details) - _MAX_FAILURE_DETAILS]
        for key, _ in oldest:
            _cloud_failure_details.pop(key, None)


def remember_cloud_failure(job_id, details):
    key = str(job_id or '').strip()
    if not key or not isinstance(details, dict):
        return
    payload = _cloud_safe_details(details)
    if not payload:
        return
    payload['_recorded_at'] = time.time()
    with _failure_lock:
        _cloud_failure_details[key] = payload
        _prune_failure_details(payload['_recorded_at'])


def get_cloud_failure_details(job_id):
    key = str(job_id or '').strip()
    if not key:
        return {}
    with _failure_lock:
        _prune_failure_details()
        value = _cloud_failure_details.get(key)
        if not isinstance(value, dict):
            return {}
        return _cloud_safe_details(value)


def forget_cloud_failure(job_id):
    key = str(job_id or '').strip()
    if not key:
        return
    with _failure_lock:
        _cloud_failure_details.pop(key, None)


def _parse_ipptool_output(text):
    attrs = {}
    pattern = re.compile(r'^\s*([a-z][a-z0-9-]+)\s+\([^)]*\)\s*=\s*(.*?)\s*$')
    for raw in str(text or '').splitlines():
        match = pattern.match(raw)
        if not match:
            continue
        key = match.group(1).lower()
        if key not in _IPP_KEYS:
            continue
        value = _clean(match.group(2), 1000)
        if not value:
            continue
        previous = attrs.get(key)
        if previous and value not in previous:
            attrs[key] = _clean(previous + ', ' + value, 1500)
        else:
            attrs[key] = value
    return attrs


def _run_ipptool(printer_name, test_file, job_id=0, deadline=None):
    executable = shutil.which('ipptool')
    if not executable:
        return {}, 'ipptool unavailable'

    name = str(printer_name or '').strip()
    if not name:
        return {}, 'printer name unavailable'

    remaining = _SINGLE_CALL_MAX_SECONDS
    if deadline is not None:
        remaining = min(remaining, max(0.0, float(deadline) - time.monotonic()))
    if remaining < _MIN_CALL_SECONDS:
        return {}, 'diagnostic budget exhausted'

    uri = 'ipp://localhost/printers/' + quote(name, safe='')
    ipp_timeout = max(1, min(4, int(math.ceil(remaining))))
    command = [executable, '-t', '-v', '-T', str(ipp_timeout)]
    platform_job_id = _safe_platform_job_id(job_id)
    if platform_job_id > 0:
        command.extend(['-d', 'job-id={}'.format(platform_job_id)])
    command.extend([uri, test_file])
    env = dict(os.environ, LC_ALL='C', LANG='C', LANGUAGE='C')
    try:
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=remaining,
            env=env,
        )
        output = (result.stdout or '') + '\n' + (result.stderr or '')
        attrs = _parse_ipptool_output(output)
        if attrs:
            return attrs, ''
        detail = _clean(output, 500)
        if result.returncode != 0:
            return {}, 'ipptool rc={}: {}'.format(result.returncode, detail)
        return {}, detail or 'IPP attributes unavailable'
    except subprocess.TimeoutExpired:
        return {}, 'ipptool timeout'
    except Exception as exc:
        return {}, 'ipptool error: {}'.format(_clean(exc, 300))


def diagnose_cups_failure(printer_name, cups_job_id, budget_seconds=_DIAGNOSTIC_BUDGET_SECONDS):
    """Read CUPS/IPP state only after the normal CUPS pipeline already failed.

    lp/lpstat/wait_for_job remain authoritative. This routine never submits,
    cancels, holds, resumes or retries paper output. A single shared deadline
    bounds both ipptool calls; missing time simply produces no enrichment.
    """
    budget = max(0.0, min(float(budget_seconds or 0), _DIAGNOSTIC_BUDGET_SECONDS))
    deadline = time.monotonic() + budget

    job_attrs, job_error = _run_ipptool(
        printer_name, 'get-job-attributes.test', cups_job_id, deadline=deadline)

    printer_attrs = {}
    printer_error = 'diagnostic budget exhausted'
    if deadline - time.monotonic() >= _MIN_CALL_SECONDS:
        printer_attrs, printer_error = _run_ipptool(
            printer_name, 'get-printer-attributes.test', deadline=deadline)

    attrs = dict(printer_attrs)
    attrs.update(job_attrs)
    if not attrs:
        logger.debug(
            'IPP failure diagnostics unavailable printer=%s job=%s job_error=%s printer_error=%s',
            printer_name, cups_job_id, job_error, printer_error)
        return {}

    reasons = _clean(
        attrs.get('job-printer-state-reasons')
        or attrs.get('printer-state-reasons')
        or attrs.get('job-state-reasons'),
        1000,
    )
    message = _clean(
        attrs.get('job-printer-state-message')
        or attrs.get('printer-state-message')
        or attrs.get('job-state-message'),
        500,
    )
    state = _clean(
        attrs.get('job-state') or attrs.get('printer-state'),
        100,
    )
    if not message:
        message = reasons or state

    diagnostic = {
        'error_source': 'CUPS_IPP',
        'error_message': message,
        'printer_state_reasons': reasons,
        'platform_job_id': _safe_platform_job_id(cups_job_id),
        'ipp_state': state,
    }
    diagnostic = {key: value for key, value in diagnostic.items()
                  if value not in ('', 0, None)}
    logger.info(
        'CUPS IPP failure diagnosis printer=%s job=%s state=%s reasons=%s message=%s',
        printer_name, cups_job_id, state, reasons, message)
    return diagnostic


def _known_cloud_error_code(original_code, state, lpstat_details, diagnostic):
    """Return an observed diagnostic code without changing the original code."""
    text = ' '.join((
        str(state or ''),
        str(lpstat_details or ''),
        str((diagnostic or {}).get('printer_state_reasons') or ''),
        str((diagnostic or {}).get('error_message') or ''),
    )).lower()
    if any(token in text for token in (
            'media-empty', 'out-of-paper', 'paper-out', 'media-needed',
            'input-tray-missing')):
        return 'PRINTER_PAPER_OUT'
    if any(token in text for token in ('media-jam', 'paper-jam', 'jammed')):
        return 'PRINTER_JAMMED'
    if any(token in text for token in (
            'offline', 'printer-offline', 'not-connected', 'connecting-to-device')):
        return 'PRINTER_OFFLINE'
    return str(original_code or 'PRINT_FAILED').strip().upper() or 'PRINT_FAILED'


def _run_pipeline_with_observability(self, local_job_id, printer_name, file_name,
                                     file_path, options, on_submitted=None,
                                     already_claimed=False):
    original = _original_run_pipeline
    if original is None:
        # This is initialization failure, not a print observation result. The
        # wrapper cannot safely invent a pipeline result when no original exists.
        raise RuntimeError('fnOS printer observability was not initialized')

    result = original(
        self, local_job_id, printer_name, file_name, file_path, options,
        on_submitted=on_submitted, already_claimed=already_claimed)

    # The original return value is authoritative. Everything below is guarded so
    # observability faults can only remove enrichment, never replace this value.
    if not isinstance(result, dict):
        return result
    if result.get('success') or result.get('cancelled'):
        return result

    try:
        cups_job_id = _safe_platform_job_id(result.get('cups_job_id'))
        if cups_job_id <= 0:
            return result

        diagnostic = diagnose_cups_failure(printer_name, cups_job_id)
        observed_code = _known_cloud_error_code(
            result.get('error_code'), result.get('cups_state'),
            result.get('message'), diagnostic)

        # Work on a copy. If any enrichment step raises, the untouched original
        # dict is returned below. status/success/error_code are never rewritten.
        enriched = dict(result)
        enriched['platform_job_id'] = cups_job_id
        enriched['observed_error_code'] = observed_code
        if diagnostic:
            enriched.update(diagnostic)
        else:
            enriched.setdefault('error_source', 'CUPS_LPSTAT')
            enriched.setdefault('error_message', _clean(result.get('message'), 500))

        local_message = _clean(
            enriched.get('error_message') or result.get('message')
            or 'CUPS print failed',
            500,
        )

        try:
            local_job = models.get_job(local_job_id) or {}
            cloud_job_id = str(local_job.get('cloud_job_id') or '').strip()
            if cloud_job_id:
                remember_cloud_failure(cloud_job_id, {
                    'error_message': local_message,
                    'error_source': enriched.get('error_source') or 'CUPS_LPSTAT',
                    'platform_job_id': cups_job_id,
                    'printer_state_reasons': enriched.get('printer_state_reasons'),
                    'observed_error_code': observed_code,
                })
        except Exception as exc:
            logger.debug('Unable to retain cloud failure diagnosis job=%s: %s',
                         local_job_id, exc)

        return enriched
    except Exception as exc:
        logger.warning(
            'fnOS observability enrichment failed open local_job=%s printer=%s: %s',
            local_job_id, printer_name, exc)
        return result


def apply_printer_observability():
    global _applied, _original_run_pipeline
    if _applied:
        return
    # Capture the currently active pipeline at apply-time so earlier runtime
    # compatibility patches remain in the chain. This module is always the
    # outer, diagnostics-only layer.
    _original_run_pipeline = PrintEngine._run_pipeline
    PrintEngine._run_pipeline = _run_pipeline_with_observability
    _applied = True
    logger.info(
        'fnOS printer observability enabled: failure-only IPP diagnostics; '
        'shared deadline + fail-open enrichment; CUPS terminal semantics unchanged')

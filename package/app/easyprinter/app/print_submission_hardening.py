"""Fail-safe CUPS submission semantics for fnOS.

CUPS `lp` normally returns a request id immediately. A timeout or a successful
return without a parseable request id is different: the scheduler may already
have accepted the document. Retrying automatically in that state can print the
same physical document twice. This adapter records a durable SUBMITTING state
before invoking `lp` and never auto-retries an ambiguous submission outcome.
"""

import logging
import os
import re
import subprocess
import time

import models
from cups_manager import CUPS_CLI_ENV

logger = logging.getLogger('easyprinter.print-submission')

UNKNOWN_PREFIX = 'SUBMISSION_OUTCOME_UNKNOWN:'


def _local_job_id(job_name):
    match = re.match(r'^EasyPrinter_(\d+)_', str(job_name or ''))
    return int(match.group(1)) if match else 0


def _request_id(output):
    text = str(output or '')
    match = re.search(r'request id is\s+[^\s]+-(\d+)', text, re.I)
    if not match:
        match = re.search(r'request id is[^\d]*(\d+)', text, re.I)
    return match.group(1) if match else ''


def apply_print_submission_hardening(base_app):
    cups = getattr(base_app, 'cups_mgr', None)
    engine = getattr(base_app, 'print_engine', None)
    if cups is None or engine is None or getattr(engine, '_submission_hardening_applied', False):
        return engine

    def safe_print_file(printer_name, file_path, options=None, job_name=None):
        if not os.path.exists(file_path):
            return False, 'File not found: {}'.format(file_path)

        local_job_id = _local_job_id(job_name)
        if local_job_id:
            # Persist BEFORE crossing the external CUPS boundary. If the process
            # dies after CUPS accepts the job but before its numeric id returns,
            # startup recovery will see SUBMITTING and will not submit it again.
            models.update_job(local_job_id, status='submitting', started_at=time.time())

        attempts = [
            cups._build_print_command(printer_name, file_path, options, job_name, renderer='gs'),
            cups._build_print_command(printer_name, file_path, options, job_name, renderer='pdftocairo'),
            cups._build_print_command(printer_name, file_path, options, job_name, renderer='gs', minimal=True),
        ]
        last_error = ''
        for index, cmd in enumerate(attempts):
            logger.info('Print command%s: %s', '' if index == 0 else ' retry#{}'.format(index), ' '.join(cmd))
            try:
                result = subprocess.run(
                    cmd, capture_output=True, text=True, timeout=180, env=CUPS_CLI_ENV)
            except subprocess.TimeoutExpired as exc:
                # A timed-out `lp` may have handed the document to cupsd already.
                # Never issue a second physical submission automatically.
                partial = ''
                for value in (getattr(exc, 'stdout', None), getattr(exc, 'stderr', None)):
                    if isinstance(value, bytes):
                        value = value.decode('utf-8', 'replace')
                    if value:
                        partial += str(value) + '\n'
                job_id = _request_id(partial)
                if job_id:
                    logger.warning('CUPS submission timed out after request id became visible; treating job %s as accepted', job_id)
                    return True, job_id
                return False, (UNKNOWN_PREFIX + ' CUPS 提交超时，任务可能已经被打印系统接收。'
                               '为避免重复打印，EasyPrinter 不会自动再次提交；请先检查打印机/CUPS 队列后再决定是否重打。')
            except Exception as exc:
                last_error = 'Print failed: {}'.format(exc)
                continue

            output = (result.stdout or '') + '\n' + (result.stderr or '')
            job_id = _request_id(output)
            if job_id:
                # A visible CUPS request id is authoritative even if a wrapper
                # exits non-zero afterwards: the scheduler already owns the job.
                return True, job_id
            if result.returncode == 0:
                # Success without a request id is also ambiguous. Do not submit
                # a second copy merely to obtain a parseable id.
                logger.error('CUPS accepted submission but request id could not be parsed: %s', output.strip()[:500])
                return False, (UNKNOWN_PREFIX + ' CUPS 已返回成功，但无法确认任务编号。'
                               '为避免重复打印，已停止自动重试；请检查打印机/CUPS 队列。')

            # A non-zero lp exit without any request-id is a definite pre-submit
            # failure (unsupported option/filter invocation/etc.) and is safe to
            # retry with the existing fidelity-preserving fallback command.
            last_error = (result.stderr or result.stdout or 'lp command failed').strip()

        return False, last_error[:500] or 'lp command failed'

    cups.print_file = safe_print_file

    original_recover = engine._recover_interrupted_jobs

    def recover_interrupted_jobs():
        # SUBMITTING is intentionally NOT requeued. We cannot prove whether a
        # crash happened immediately before or after cupsd accepted the bytes.
        with models.db_cursor() as cur:
            cur.execute("SELECT id FROM print_jobs WHERE status='submitting' AND (job_id_cups IS NULL OR job_id_cups=0)")
            uncertain = [int(row['id']) for row in cur.fetchall()]
        for job_id in uncertain:
            models.update_job(
                job_id,
                status='failed',
                completed_at=time.time(),
                error_message=(UNKNOWN_PREFIX + ' NAS 在向 CUPS 提交任务期间重启。'
                               '无法安全判断纸张是否已输出，因此没有自动重试；请先检查打印机后再决定是否重新打印。'),
            )
            logger.warning('Recovered ambiguous CUPS submission without automatic retry local_job=%s', job_id)
        return original_recover()

    engine._recover_interrupted_jobs = recover_interrupted_jobs

    original_retry = engine.retry_job

    def retry_job(job_id):
        job = models.get_job(job_id)
        if job and str(job.get('error_message') or '').startswith(UNKNOWN_PREFIX):
            logger.warning('Blocked automatic/manual queue retry for ambiguous CUPS submission local_job=%s', job_id)
            return False
        return original_retry(job_id)

    engine.retry_job = retry_job
    engine._submission_hardening_applied = True
    return engine

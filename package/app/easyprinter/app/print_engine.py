import logging
import os
import re
import shutil
import subprocess
import threading
import time

from cups_manager import cups_mgr
from doc_converter import doc_converter
import models

logger = logging.getLogger(__name__)


class PrintEngine:
    def __init__(self):
        self._running = False
        self._thread = None
        self._sync_thread = None
        self._synced_cups_jobs = set()

    def document_processor_version(self):
        return getattr(doc_converter.libreoffice, 'version', '') or ''

    def start(self):
        if self._running:
            return
        self._recover_interrupted_jobs()
        self._running = True
        self._thread = threading.Thread(target=self._process_loop, name='print-engine', daemon=True)
        self._thread.start()
        self._sync_thread = threading.Thread(target=self._sync_cups_loop, name='cups-sync', daemon=True)
        self._sync_thread.start()
        logger.info('Print engine started (atomic queue claiming + terminal CUPS tracking enabled)')

    def stop(self):
        self._running = False
        if self._thread:
            self._thread.join(timeout=5)
        if self._sync_thread:
            self._sync_thread.join(timeout=5)
        logger.info('Print engine stopped')

    def _recover_interrupted_jobs(self):
        try:
            for job in models.get_jobs(limit=500):
                if str(job.get('status') or '') != 'processing' or job.get('job_id_cups'):
                    continue
                path = job.get('file_path') or ''
                if job.get('submitted_by') == 'cloud':
                    models.update_job(job['id'], status='failed', completed_at=time.time(),
                                      error_message='NAS restarted before the cloud task reached CUPS')
                elif os.path.exists(path):
                    models.update_job(job['id'], status='pending', started_at=0, error_message='')
                else:
                    models.update_job(job['id'], status='failed', completed_at=time.time(),
                                      error_message='Source file no longer exists after restart')
        except Exception as exc:
            logger.warning('Interrupted job recovery skipped: %s', exc)

    def _process_loop(self):
        while self._running:
            try:
                for job in models.get_jobs(status='pending', limit=5):
                    self._process_local_job(job)
            except Exception as exc:
                logger.error('Process loop error: %s', exc, exc_info=True)
            time.sleep(2)

    def _sync_cups_loop(self):
        time.sleep(8)
        while self._running:
            try:
                self._sync_external_cups_jobs()
                self._update_managed_terminal_jobs()
            except Exception as exc:
                logger.error('CUPS sync loop error: %s', exc)
            time.sleep(10)

    def _sync_external_cups_jobs(self):
        try:
            r = subprocess.run(
                ['lpstat', '-W', 'not-completed', '-o'], capture_output=True, text=True,
                timeout=10, env=dict(os.environ, LC_ALL='C', LANG='C', LANGUAGE='C'))
            if r.returncode != 0:
                return
            for line in r.stdout.splitlines():
                parts = line.split()
                if not parts:
                    continue
                match = re.match(r'^(.+)-(\d+)$', parts[0])
                if not match:
                    continue
                printer = match.group(1)
                cups_job_id = int(match.group(2))
                if cups_job_id in self._synced_cups_jobs:
                    continue
                with models.db_cursor() as cur:
                    cur.execute('SELECT id FROM print_jobs WHERE job_id_cups = ?', (cups_job_id,))
                    if cur.fetchone():
                        self._synced_cups_jobs.add(cups_job_id)
                        continue
                title = ' '.join(parts[1:]) if len(parts) > 1 else 'External Print'
                with models.db_cursor() as cur:
                    cur.execute(
                        "INSERT INTO print_jobs (job_id_cups, printer_name, file_name, file_path, status, submitted_by, submitted_at, started_at, file_size) "
                        "VALUES (?, ?, ?, ?, 'printing', 'external', ?, ?, 0)",
                        (cups_job_id, printer, title, f'(external:{cups_job_id})', time.time(), time.time()))
                self._synced_cups_jobs.add(cups_job_id)
        except Exception as exc:
            logger.debug('sync_external_cups_jobs: %s', exc)

    def _update_managed_terminal_jobs(self):
        with models.db_cursor() as cur:
            cur.execute("SELECT id, job_id_cups, submitted_at, started_at, submitted_by FROM print_jobs WHERE status='printing' AND job_id_cups > 0")
            rows = [dict(row) for row in cur.fetchall()]
        for row in rows:
            state, details = cups_mgr.get_job_state(row['job_id_cups'])
            if state == 'completed':
                models.update_job(row['id'], status='completed', completed_at=time.time(), error_message='')
            elif state == 'canceled':
                models.update_job(row['id'], status='cancelled', completed_at=time.time(), error_message='')
            elif state in ('aborted', 'stopped'):
                models.update_job(row['id'], status='failed', completed_at=time.time(),
                                  error_message=f'CUPS {state}: {details}'[:500])
            elif state == 'unknown':
                # After a container/CUPS restart a lost history record must not
                # leave the EasyPrinter queue in PRINTING forever. Active jobs
                # still appear in lpstat, so an old unknown record is terminally
                # unresolvable rather than merely slow.
                anchor = float(row.get('started_at') or row.get('submitted_at') or 0)
                if anchor and time.time() - anchor > 180:
                    models.update_job(row['id'], status='failed', completed_at=time.time(),
                                      error_message='CUPS job history unavailable after restart')

    @staticmethod
    def _normalize_options(options):
        options = dict(options or {})
        page_range = str(options.get('page_range') or '')
        if page_range.lower() == 'all':
            page_range = ''
        return {
            'copies': max(1, min(99, int(options.get('copies', 1) or 1))),
            'paper_size': str(options.get('paper_size') or ''),
            'orientation': str(options.get('orientation') or 'auto').lower(),
            'duplex': str(options.get('duplex') or 'none').lower(),
            'color_mode': str(options.get('color_mode') or 'color').lower(),
            'page_range': page_range,
            'scale_mode': str(options.get('scale_mode') or 'actual').lower(),
            'scale': max(10, min(400, int(options.get('scale', 100) or 100))),
            'margin': str(options.get('margin') or 'normal').lower(),
        }

    def _prepare_pdf(self, file_path):
        ext = os.path.splitext(file_path)[1].lower()
        if ext == '.pdf':
            return file_path, False, None
        if not (doc_converter.needs_conversion(file_path) or doc_converter.is_image(file_path)):
            return None, False, 'Unsupported file format'
        converted_path, error = doc_converter.convert_to_pdf(file_path)
        if error:
            return None, False, error
        return converted_path, True, None


    @staticmethod
    def _pdf_page_count(pdf_path):
        try:
            from pypdf import PdfReader
            return max(1, len(PdfReader(pdf_path).pages))
        except Exception as exc:
            logger.debug('pypdf page count failed for %s: %s', pdf_path, exc)
        try:
            result = subprocess.run(['pdfinfo', pdf_path], capture_output=True, text=True, timeout=15)
            match = re.search(r'^Pages:\s*(\d+)', result.stdout, re.M | re.I)
            return max(1, int(match.group(1))) if match else 0
        except Exception:
            return 0

    @staticmethod
    def _error_code_for_cups_state(state, details=None):
        text = str(details or '').lower()
        if 'media-empty' in text or 'out-of-paper' in text or 'paper-out' in text:
            return 'PRINTER_PAPER_OUT'
        if 'media-jam' in text or 'paper-jam' in text:
            return 'PRINTER_JAMMED'
        return 'PRINT_FAILED'

    @staticmethod
    def _is_cancelled(job_id):
        current = models.get_job(job_id)
        return bool(current and current.get('status') == 'cancelled')

    @staticmethod
    def _cancel_result(local_job_id, cups_job_id=0):
        models.update_job(local_job_id, status='cancelled', completed_at=time.time(), error_message='')
        return {'success': False, 'cancelled': True, 'cups_job_id': cups_job_id,
                'cups_state': 'canceled', 'error_code': 'CANCELED', 'message': 'Canceled'}

    def _run_pipeline(self, local_job_id, printer_name, file_name, file_path, options,
                      on_submitted=None, already_claimed=False):
        converted_path = None
        cleanup_conversion = False
        if not already_claimed and not models.claim_pending_job(local_job_id):
            current = models.get_job(local_job_id) or {}
            if current.get('status') == 'cancelled':
                return self._cancel_result(local_job_id, int(current.get('job_id_cups') or 0))
            return {'success': False, 'error_code': 'PRINT_FAILED', 'message': 'Job is no longer pending'}
        if already_claimed:
            current = models.get_job(local_job_id) or {}
            if current.get('status') != 'processing':
                if current.get('status') == 'cancelled':
                    return self._cancel_result(local_job_id, int(current.get('job_id_cups') or 0))
                return {'success': False, 'error_code': 'PRINT_FAILED', 'message': 'Claimed job state changed'}
        try:
            if self._is_cancelled(local_job_id):
                return self._cancel_result(local_job_id)
            if not os.path.exists(file_path):
                models.update_job(local_job_id, status='failed', completed_at=time.time(), error_message='File not found')
                return {'success': False, 'error_code': 'DOWNLOAD_FAILED', 'message': 'File not found'}

            print_file, cleanup_conversion, convert_error = self._prepare_pdf(file_path)
            if convert_error:
                if self._is_cancelled(local_job_id):
                    return self._cancel_result(local_job_id)
                models.update_job(local_job_id, status='failed', completed_at=time.time(),
                                  error_message=f'Conversion failed: {convert_error}'[:500])
                return {'success': False, 'error_code': 'CONVERT_FAILED', 'message': str(convert_error)}
            converted_path = print_file if cleanup_conversion else None
            page_count = self._pdf_page_count(print_file)
            if page_count > 0:
                models.update_job(local_job_id, page_count=page_count)

            if self._is_cancelled(local_job_id):
                return self._cancel_result(local_job_id)
            printer = cups_mgr.get_printer(printer_name)
            if not printer:
                models.update_job(local_job_id, status='failed', completed_at=time.time(), error_message='Printer not found')
                return {'success': False, 'error_code': 'PRINTER_OFFLINE', 'message': 'Printer not found'}
            if str(printer.get('state') or '').lower() == 'stopped' or not printer.get('accepting', True):
                models.update_job(local_job_id, status='failed', completed_at=time.time(), error_message='Printer offline/stopped')
                return {'success': False, 'error_code': 'PRINTER_OFFLINE', 'message': 'Printer offline/stopped'}

            if self._is_cancelled(local_job_id):
                return self._cancel_result(local_job_id)
            ok, result = cups_mgr.print_file(
                printer_name, print_file, options=self._normalize_options(options),
                job_name=f'EasyPrinter_{local_job_id}_{file_name}')
            if not ok:
                if self._is_cancelled(local_job_id):
                    return self._cancel_result(local_job_id)
                models.update_job(local_job_id, status='failed', completed_at=time.time(), error_message=str(result)[:500])
                return {'success': False, 'error_code': 'PRINT_FAILED', 'message': str(result)}

            cups_job_id = int(result)
            if self._is_cancelled(local_job_id):
                cups_mgr.cancel_job(cups_job_id)
                return self._cancel_result(local_job_id, cups_job_id)
            models.update_job(local_job_id, job_id_cups=cups_job_id, status='printing')
            self._synced_cups_jobs.add(cups_job_id)
            if on_submitted:
                try:
                    on_submitted(cups_job_id)
                except Exception as exc:
                    logger.warning('on_submitted callback failed: %s', exc)

            state, details = cups_mgr.wait_for_job(
                cups_job_id,
                timeout=int(os.environ.get('EASYPRINTER_PRINT_TIMEOUT_SECONDS', '900') or 900),
                poll_interval=2)
            if state == 'completed':
                models.update_job(local_job_id, status='completed', completed_at=time.time(), error_message='')
                logger.info('Job %s completed by CUPS job %s', local_job_id, cups_job_id)
                return {'success': True, 'cups_job_id': cups_job_id, 'cups_state': state}
            if state == 'canceled':
                return self._cancel_result(local_job_id, cups_job_id)

            code = self._error_code_for_cups_state(state, details)
            if self._is_cancelled(local_job_id):
                return self._cancel_result(local_job_id, cups_job_id)
            models.update_job(local_job_id, status='failed', completed_at=time.time(),
                              error_message=f'CUPS {state}: {details}'[:500])
            return {'success': False, 'cups_job_id': cups_job_id, 'cups_state': state,
                    'error_code': code, 'message': str(details)}
        except Exception as exc:
            logger.exception('Print pipeline failed local_job=%s', local_job_id)
            if self._is_cancelled(local_job_id):
                return self._cancel_result(local_job_id)
            models.update_job(local_job_id, status='failed', completed_at=time.time(), error_message=str(exc)[:500])
            return {'success': False, 'error_code': 'PRINT_FAILED', 'message': str(exc)}
        finally:
            if cleanup_conversion and converted_path and os.path.exists(converted_path):
                try:
                    parent = os.path.dirname(converted_path)
                    if parent.startswith('/tmp/'):
                        shutil.rmtree(parent, ignore_errors=True)
                    else:
                        os.remove(converted_path)
                except Exception:
                    pass

    def _process_local_job(self, job):
        options = {
            'copies': job.get('copies', 1),
            'paper_size': job.get('paper_size', ''),
            'orientation': job.get('orientation', 'auto'),
            'duplex': job.get('duplex', 'none'),
            'color_mode': job.get('color_mode', 'color'),
            'page_range': job.get('page_range', ''),
            'scale_mode': job.get('scale_mode', 'actual'),
            'scale': job.get('scale', 100),
            'margin': job.get('margin', 'normal'),
        }
        self._run_pipeline(job['id'], job['printer_name'], job['file_name'], job['file_path'], options)

    def execute_file_job(self, printer_name, file_name, file_path, options=None,
                         submitted_by='cloud', cloud_job_id='', on_submitted=None):
        options = self._normalize_options(options)
        local_job_id = models.create_print_job(
            printer_name=printer_name, file_name=file_name, file_path=file_path,
            copies=options['copies'], page_range=options['page_range'],
            paper_size=options['paper_size'], orientation=options['orientation'],
            duplex=options['duplex'], color_mode=options['color_mode'],
            scale_mode=options['scale_mode'], scale=options['scale'], margin=options['margin'],
            submitted_by=submitted_by, cloud_job_id=cloud_job_id, status='processing',
            file_size=os.path.getsize(file_path) if os.path.exists(file_path) else 0)
        # Cloud jobs are inserted directly as processing so the local pending-job
        # worker cannot steal the task between INSERT and pipeline start.
        return self._run_pipeline(local_job_id, printer_name, file_name, file_path, options,
                                  on_submitted=on_submitted, already_claimed=True)

    def submit_job(self, printer_name, file_name, file_path, **kwargs):
        file_size = os.path.getsize(file_path) if os.path.exists(file_path) else 0
        return models.create_print_job(
            printer_name=printer_name, file_name=file_name, file_path=file_path,
            file_size=file_size, **kwargs)

    def cancel_job(self, job_id):
        job = models.get_job(job_id)
        if not job or job.get('status') not in ('pending', 'processing', 'printing'):
            return False
        cups_id = int(job.get('job_id_cups') or 0)
        if not cups_id:
            # Conversion/download may still be running, but the pipeline checks
            # this local terminal flag before it can submit anything to CUPS.
            models.update_job(job_id, status='cancelled', completed_at=time.time(), error_message='')
            return True

        requested = cups_mgr.cancel_job(cups_id)
        # Do not treat `cancel` exit-code 0 as proof of physical cancellation.
        # The page should say canceled only after CUPS agrees; a job that already
        # finished must stay completed rather than being rewritten as canceled.
        for _ in range(6):
            state, details = cups_mgr.get_job_state(cups_id)
            if state == 'canceled':
                models.update_job(job_id, status='cancelled', completed_at=time.time(), error_message='')
                return True
            if state == 'completed':
                models.update_job(job_id, status='completed', completed_at=time.time(), error_message='')
                return False
            if state in ('aborted', 'stopped'):
                models.update_job(job_id, status='failed', completed_at=time.time(),
                                  error_message=f'CUPS {state}: {details}'[:500])
                return False
            if not requested:
                return False
            time.sleep(0.5)
        logger.warning('CUPS accepted cancel request for job %s but terminal cancellation was not confirmed', cups_id)
        return False

    def retry_job(self, job_id):
        job = models.get_job(job_id)
        if not job or job.get('status') != 'failed':
            return False
        if job.get('submitted_by') in ('cloud', 'external'):
            return False
        if not os.path.exists(job.get('file_path') or ''):
            return False
        models.update_job(job_id, status='pending', error_message='', started_at=0,
                          completed_at=0, job_id_cups=0)
        return True

    def delete_job(self, job_id):
        job = models.get_job(job_id)
        if not job or job.get('status') not in ('completed', 'failed', 'cancelled'):
            return False
        file_path = job.get('file_path') or ''
        # Reprint jobs deliberately reference the same upload. Never remove that
        # file while another history/active row still points at it.
        other_refs = 0
        if file_path:
            with models.db_cursor() as cur:
                cur.execute('SELECT COUNT(*) AS cnt FROM print_jobs WHERE id <> ? AND file_path = ?',
                            (job_id, file_path))
                row = cur.fetchone()
                other_refs = int(row['cnt'] if row else 0)
        if (other_refs == 0 and file_path.startswith('/data/') and os.path.exists(file_path)
                and job.get('submitted_by') != 'cloud'):
            try:
                os.remove(file_path)
            except Exception:
                pass
        with models.db_cursor() as cur:
            cur.execute('DELETE FROM print_jobs WHERE id = ?', (job_id,))
        return True

    def get_queue_stats(self):
        stats = models.get_statistics()
        cups_jobs = cups_mgr.get_jobs(which='not-completed')
        return {
            'total_jobs': stats['total'],
            'today_jobs': stats['today'],
            'pending': len([job for job in cups_jobs if job['state'] in ('pending', 'held')]),
            'processing': len([job for job in cups_jobs if job['state'] in ('processing', 'stopped')]),
            'by_status': stats['by_status'],
        }


print_engine = PrintEngine()

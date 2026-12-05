import logging
import os
import re
import shutil
import socket
import subprocess
import tempfile
import time
from urllib.parse import urlparse

import config
from cups_manager import CupsManager, cups_mgr, CUPS_CLI_ENV
from print_engine import PrintEngine, print_engine
from cloud_client import CloudClient, CloudApiError
from specialty_processor import specialty_processor, SpecialtyProcessingError

logger = logging.getLogger(__name__)

_applied = False
_reachability_cache = {}
_original_get_printers = CupsManager._get_printers_via_lpstat
_original_build_print_command = CupsManager._build_print_command
_original_device_info = CloudClient._device_info


def _truthy(value):
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    return str(value or '').strip().lower() in ('1', 'true', 'yes', 'on', 'color')


def _network_reachable(uri, ttl=12.0, timeout=0.8):
    text = str(uri or '').strip()
    parsed = urlparse(text)
    scheme = parsed.scheme.lower()
    defaults = {
        'socket': 9100,
        'lpd': 515,
        'ipp': 631,
        'ipps': 443,
        'http': 80,
        'https': 443,
    }
    if scheme not in defaults or not parsed.hostname:
        return None
    now = time.monotonic()
    cached = _reachability_cache.get(text)
    if cached and now - cached[0] < ttl:
        return cached[1]
    port = parsed.port or defaults[scheme]
    ok = False
    try:
        with socket.create_connection((parsed.hostname, int(port)), timeout=timeout):
            ok = True
    except Exception:
        ok = False
    _reachability_cache[text] = (now, ok)
    return ok


def _patched_get_printers(self):
    printers = _original_get_printers(self)
    for printer in printers:
        reachable = _network_reachable(printer.get('device_uri'))
        printer['reachable'] = reachable
        if reachable is False and str(printer.get('state') or '').lower() != 'printing':
            printer['state_reason'] = 'network-unreachable'
    return printers


def _patched_printer_payload(self):
    printers = []
    for printer in cups_mgr.get_printers():
        name = str(printer.get('name') or '').strip()
        if not name:
            continue
        state = str(printer.get('state') or '').lower()
        reachable = printer.get('reachable')
        online = bool(printer.get('accepting', True)) and state != 'stopped' and reachable is not False
        capabilities = cups_mgr.get_printer_capabilities(name)
        printers.append({
            'name': name,
            'is_default': bool(printer.get('is_default')),
            'online': online,
            'state': ('PRINTING' if state == 'printing' else ('ONLINE' if online else 'OFFLINE')),
            'driver_name': str(printer.get('make_model') or printer.get('display_name') or ''),
            'port_name': str(printer.get('device_uri') or ''),
            'capabilities': capabilities,
        })
    return printers


def _patched_device_info(self, include_name=False):
    info = _original_device_info(self, include_name=include_name)
    info['supported_features'] = {
        'filePrint': True,
        'imagePrint': True,
        'photoPrint': True,
        'documentCopy': True,
        'examPrint': True,
        'a3Split': False,
        'invoicePrint': True,
        'certificatePrint': True,
        'ofd': False,
    }
    info['specialty_processor'] = {
        'engine': 'fnOS-Python',
        'opencv': True,
        'a3_split': False,
    }
    return info


def _patched_normalize_options(options):
    options = dict(options or {})
    page_range = str(options.get('page_range') or '')
    if page_range.lower() == 'all':
        page_range = ''
    return {
        'copies': max(1, min(999, int(options.get('copies', 1) or 1))),
        'paper_size': str(options.get('paper_size') or ''),
        'orientation': str(options.get('orientation') or 'auto').lower(),
        'duplex': str(options.get('duplex') or 'none').lower(),
        'color_mode': str(options.get('color_mode') or 'color').lower(),
        'page_range': page_range,
        'scale_mode': str(options.get('scale_mode') or 'actual').lower(),
        'scale': max(10, min(400, int(options.get('scale', 100) or 100))),
        'margin': str(options.get('margin') or 'normal').lower(),
    }


def _patched_build_print_command(self, printer_name, file_path, options=None, job_name=None,
                                 renderer='gs', minimal=False):
    cmd = _original_build_print_command(self, printer_name, file_path, options,
                                        job_name, renderer=renderer, minimal=minimal)
    try:
        copies = max(1, min(999, int((options or {}).get('copies', 1) or 1)))
        if '-n' in cmd:
            index = cmd.index('-n')
            if index + 1 < len(cmd):
                cmd[index + 1] = str(copies)
        mono = str((options or {}).get('color_mode') or '').lower() in (
            'mono', 'bw', 'gray', 'grey', 'monochrome')
        if minimal and mono:
            insert_at = max(0, len(cmd) - 1)
            cmd[insert_at:insert_at] = ['-o', 'print-color-mode=monochrome']
    except Exception:
        pass
    return cmd


def _gray_pdf(source_path):
    fd, output = tempfile.mkstemp(prefix='easyprinter-gray-', suffix='.pdf')
    os.close(fd)
    try:
        result = subprocess.run([
            'gs', '-q', '-dNOPAUSE', '-dBATCH', '-dSAFER',
            '-sDEVICE=pdfwrite',
            '-sColorConversionStrategy=Gray',
            '-dProcessColorModel=/DeviceGray',
            '-dCompatibilityLevel=1.4',
            f'-sOutputFile={output}',
            source_path,
        ], capture_output=True, text=True, timeout=180, env=CUPS_CLI_ENV)
        if result.returncode != 0 or not os.path.exists(output) or os.path.getsize(output) <= 0:
            raise RuntimeError((result.stderr or result.stdout or 'grayscale conversion failed')[:300])
        return output
    except Exception:
        try:
            os.remove(output)
        except Exception:
            pass
        raise


def _patched_print_file(self, printer_name, file_path, options=None, job_name=None):
    if not os.path.exists(file_path):
        return False, f'File not found: {file_path}'
    options = dict(options or {})
    mono = str(options.get('color_mode') or '').lower() in (
        'mono', 'bw', 'gray', 'grey', 'monochrome')
    grayscale_path = None
    attempts = [
        self._build_print_command(printer_name, file_path, options, job_name, renderer='gs'),
        self._build_print_command(printer_name, file_path, options, job_name, renderer='pdftocairo'),
    ]
    try:
        if mono:
            try:
                grayscale_path = _gray_pdf(file_path)
                minimal_options = dict(options)
                minimal_options['color_mode'] = 'color'
                attempts.append(self._build_print_command(
                    printer_name, grayscale_path, minimal_options, job_name,
                    renderer='gs', minimal=True))
            except Exception as exc:
                logger.warning('Grayscale fallback preparation failed: %s', exc)
                attempts.append(self._build_print_command(
                    printer_name, file_path, options, job_name, renderer='gs', minimal=True))
        else:
            attempts.append(self._build_print_command(
                printer_name, file_path, options, job_name, renderer='gs', minimal=True))

        last_error = ''
        for index, cmd in enumerate(attempts):
            logger.info('Print command%s: %s', '' if index == 0 else f' retry#{index}', ' '.join(cmd))
            try:
                result = subprocess.run(cmd, capture_output=True, text=True, timeout=180, env=CUPS_CLI_ENV)
            except subprocess.TimeoutExpired:
                last_error = 'Print submission timeout'
                continue
            except Exception as exc:
                last_error = f'Print failed: {exc}'
                continue
            output = (result.stdout or '') + '\n' + (result.stderr or '')
            if result.returncode == 0:
                match = re.search(r'request id is\s+[^\s]+-(\d+)', output, re.I)
                if not match:
                    match = re.search(r'request id is[^\d]*(\d+)', output, re.I)
                if match:
                    return True, match.group(1)
                logger.error('CUPS accepted job but job id could not be parsed: %s', output.strip()[:500])
                return False, 'CUPS job id unavailable'
            last_error = (result.stderr or result.stdout or 'lp command failed').strip()
        return False, last_error[:500] or 'lp command failed'
    finally:
        if grayscale_path:
            try:
                os.remove(grayscale_path)
            except Exception:
                pass


def _download_sources(client, job, work_dir):
    sources = job.get('source_files')
    if not isinstance(sources, list) or not sources:
        sources = [{
            'original_name': job.get('original_name') or 'cloud-file',
            'download_path': job.get('download_path') or '',
            'sha256': job.get('sha256') or '',
            'file_size': job.get('file_size') or 0,
        }]
    paths = []
    for index, source in enumerate(sources):
        if not isinstance(source, dict):
            continue
        name = client._safe_name(source.get('original_name'), f'cloud-file-{index + 1}')
        local_name = f'{index + 1:02d}-{name}'
        local_path = os.path.join(work_dir, local_name)
        client._download_file(source.get('download_path', ''), local_path,
                              source.get('sha256', ''), source.get('file_size', 0))
        paths.append(local_path)
    if not paths:
        raise CloudApiError('DOWNLOAD_FAILED', 'No source files were downloaded')
    return paths


def _patched_process_job(self, job):
    job_id = str(job.get('job_id') or '').strip()
    if not job_id:
        return False
    with self._status_lock:
        self._processing_job = job_id
    work_dir = os.path.join(config.UPLOAD_DIR, 'cloud', job_id.replace('/', '_'))
    shutil.rmtree(work_dir, ignore_errors=True)
    os.makedirs(work_dir, exist_ok=True)
    try:
        source_type = str(job.get('source_type') or job.get('content_source_type') or 'FILE').upper()
        if source_type == 'A3_SPLIT':
            logger.info('A3 split remains disabled on fnOS job=%s', job_id)
            self._report_status(job_id, 'FAILED', 'PROCESSOR_UNAVAILABLE')
            return False

        self._report_status(job_id, 'DOWNLOADING')
        source_paths = _download_sources(self, job, work_dir)

        self._report_status(job_id, 'PROCESSING')
        prepared_path = specialty_processor.process(job, source_paths, work_dir) \
            if specialty_processor.requires_processing(job) else source_paths[0]
        if not prepared_path or not os.path.exists(prepared_path):
            raise SpecialtyProcessingError('CONVERT_FAILED', 'Processor did not create output')

        options = dict(job.get('print_options') or {})
        options.update({
            'copies': int(job.get('copies') or options.get('copies') or 1),
            'paper_size': str(job.get('paper_size') or options.get('paperSize') or ''),
            'orientation': str(job.get('orientation') or options.get('orientation') or 'auto'),
            'duplex': str(job.get('duplex') or 'none'),
            'color_mode': 'color' if _truthy(job.get('color')) else 'mono',
            'page_range': '' if str(job.get('page_range') or 'all').lower() == 'all'
                          else str(job.get('page_range') or ''),
            'scale_mode': str(options.get('scaleMode') or 'FIT').lower(),
            'scale': int(options.get('scale') or 100),
            'margin': str(options.get('margin') or 'normal').lower(),
        })

        original_name = self._safe_name(job.get('original_name'), 'cloud-file')
        print_name = original_name if prepared_path == source_paths[0] else f'{os.path.splitext(original_name)[0]}-processed.pdf'
        result = print_engine.execute_file_job(
            printer_name=str(job.get('printer_name') or ''),
            file_name=print_name,
            file_path=prepared_path,
            options=options,
            submitted_by='cloud',
            cloud_job_id=job_id,
            on_submitted=lambda _cups_job_id: self._report_status(job_id, 'PRINTING'),
        )
        if result.get('cancelled') or result.get('cups_state') == 'canceled':
            self._report_status(job_id, 'CANCELED')
            return False
        if not result.get('success'):
            error_code = str(result.get('error_code') or 'PRINT_FAILED').upper()
            self._report_status(job_id, 'FAILED', error_code)
            return error_code == 'PRINTER_OFFLINE'
        final_state = result.get('cups_state') or 'completed'
        if final_state == 'completed':
            self._report_status(job_id, 'COMPLETED')
        elif final_state == 'canceled':
            self._report_status(job_id, 'CANCELED')
        else:
            error_code = str(result.get('error_code') or 'PRINT_FAILED').upper()
            self._report_status(job_id, 'FAILED', error_code)
            return error_code == 'PRINTER_OFFLINE'
        return False
    except SpecialtyProcessingError as exc:
        logger.error('fnOS specialty job %s failed: %s %s', job_id, exc.code, exc)
        self._report_status(job_id, 'FAILED', exc.code if exc.code in (
            'CONVERT_FAILED', 'PROCESSOR_UNAVAILABLE') else 'CONVERT_FAILED')
        return False
    except CloudApiError as exc:
        logger.error('Cloud job %s failed: %s %s', job_id, exc.code, exc)
        code = exc.code if exc.code in ('DOWNLOAD_FAILED', 'FILE_EXPIRED') else 'DOWNLOAD_FAILED'
        self._report_status(job_id, 'FAILED', code)
        return False
    except Exception:
        logger.exception('Cloud job %s failed', job_id)
        self._report_status(job_id, 'FAILED', 'PRINT_FAILED')
        return False
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)
        with self._status_lock:
            self._processing_job = ''


def apply_patches():
    global _applied
    if _applied:
        return
    CupsManager._get_printers_via_lpstat = _patched_get_printers
    CupsManager._build_print_command = _patched_build_print_command
    CupsManager.print_file = _patched_print_file
    PrintEngine._normalize_options = staticmethod(_patched_normalize_options)
    CloudClient._printer_payload = _patched_printer_payload
    CloudClient._device_info = _patched_device_info
    CloudClient._process_job = _patched_process_job
    _applied = True
    logger.info('fnOS runtime fixes enabled: specialty processor, 999 copies, network reachability, safe monochrome fallback')

import hashlib
import json
import logging
import os
import platform
import random
import shutil
import socket
import threading
import time
from urllib.parse import urljoin, urlparse

import requests

import config
import models
from cloud_identity import cloud_identity
from cloud_job_wakeup import CloudJobWakeupGate
from cloud_job_websocket_shadow import CloudJobWebSocketShadow
from cups_manager import cups_mgr
from print_engine import print_engine

logger = logging.getLogger(__name__)

APP_VERSION = '1.6.9'
DEVICE_TYPE = 'FNOS_NAS'
DEVICE_PLATFORM = 'fnOS'


class CloudApiError(RuntimeError):
    def __init__(self, code, message='', status=0):
        super().__init__(message or code)
        self.code = code or 'CLOUD_ERROR'
        self.status = int(status or 0)


def _post_job_heartbeat_due(printer_availability_dirty, now, heartbeat_deadline):
    """Return whether post-job work must refresh cloud device/printer presence."""
    return bool(printer_availability_dirty) or float(now) >= float(heartbeat_deadline)


class CloudClient:
    def __init__(self):
        self._enabled = os.environ.get('EASYPRINTER_CLOUD_ENABLED', 'true').lower() in ('1', 'true', 'yes', 'on')
        self.base_url = os.environ.get('EASYPRINTER_CLOUD_API_URL', 'https://api.ccwl.net.cn').strip().rstrip('/')
        self.heartbeat_interval = max(10, int(os.environ.get('EASYPRINTER_CLOUD_HEARTBEAT_SECONDS', '30') or 30))
        # Preserve the released 3-second cadence only while actively draining
        # work after a real job. Stage2B changes truly idle polling below.
        self.poll_interval = max(2, int(os.environ.get('EASYPRINTER_CLOUD_POLL_SECONDS', '3') or 3))
        self.unhealthy_poll_interval = max(
            10, int(os.environ.get('EASYPRINTER_CLOUD_UNHEALTHY_POLL_SECONDS', '10') or 10)
        )
        self.healthy_poll_interval = max(
            30, int(os.environ.get('EASYPRINTER_CLOUD_HEALTHY_POLL_SECONDS', '60') or 60)
        )
        self.timeout = max(5, int(os.environ.get('EASYPRINTER_CLOUD_TIMEOUT_SECONDS', '20') or 20))
        self._running = False
        self._thread = None
        self._status_lock = threading.Lock()
        self._last_heartbeat = 0.0
        self._last_register = 0.0
        self._last_error = ''
        self._online = False
        self._web_url = ''
        self._processing_job = ''
        self._session = requests.Session()
        self._session.headers.update({'User-Agent': f'EasyPrinter-fnOS/{APP_VERSION}'})
        self._preview_client = None
        self._job_wakeup = CloudJobWakeupGate()
        # Exists before either worker/socket starts; never shared with jobs.
        self._preview_wakeup = CloudJobWakeupGate()
        self._ws_shadow = None
        self._lifecycle_lock = threading.RLock()
        self._registration_lock = threading.RLock()
        self._realtime_required = False
        self._runtime_generation = 0
        self._session_ready = False
        self._last_presence_at = 0.0
        self._next_presence = 0.0
        self._next_heartbeat = 0.0
        self._next_poll = 0.0
        self._next_register = 0.0

    def _adaptive_poll_interval(self):
        shadow = self._ws_shadow
        if shadow is not None and shadow.healthy:
            return self.healthy_poll_interval
        return self.unhealthy_poll_interval

    def _on_websocket_health_change(self, healthy):
        interval = self.healthy_poll_interval if healthy else self.unhealthy_poll_interval
        logger.info(
            'Cloud WebSocket Stage2B health=%s; idle HTTP fallback=%ss',
            'HEALTHY' if healthy else 'UNHEALTHY',
            interval,
        )
        # Interrupt any old 60s/10s wait so both health transitions immediately
        # reconcile through the authoritative HTTP GET path.
        self._job_wakeup.request_wake()
        self._request_preview_wake()

    def _request_preview_wake(self):
        # Safe before preview construction and after stop; no worker dereference.
        gate = getattr(self, '_preview_wakeup', None)
        if gate is not None:
            try:
                gate.request_wake()
            except Exception:
                pass

    @property
    def enabled(self):
        return self._enabled

    @enabled.setter
    def enabled(self, value):
        with self._lifecycle_lock:
            if self._enabled == bool(value):
                return
            self._enabled = bool(value)
            self._reconcile_realtime_cloud()

    def should_run_realtime_cloud(self):
        return self._running and self._realtime_required and self.enabled

    def set_realtime_cloud_required(self, active_binding):
        with self._lifecycle_lock:
            required = bool(active_binding)
            if required == self._realtime_required:
                return
            self._realtime_required = required
            self._reconcile_realtime_cloud()

    def _reconcile_realtime_cloud(self):
        with self._lifecycle_lock:
            required = self.should_run_realtime_cloud()
            self._runtime_generation += 1
            self._session_ready = False
            self._next_heartbeat = self._next_poll = 0.0
            if not required:
                self._stop_realtime_helpers()
                with self._status_lock:
                    self._online = False
                self._schedule_presence(startup=True)
            logger.info('Cloud mode=%s reason=binding_%s realtime %s',
                        'ACTIVE' if required else 'DORMANT',
                        'active' if required else 'inactive',
                        'started' if required else 'stopped')
            self._job_wakeup.request_wake()

    def start(self):
        # Maintenance is independent of the legacy enabled default and binding.
        with self._lifecycle_lock:
            if self._running or (self._thread and self._thread.is_alive()):
                return
            self._running = True
            self._next_heartbeat = self._next_poll = 0.0
            self._schedule_presence(startup=True)
            self._thread = threading.Thread(target=self._loop, name='fnos-cloud-client', daemon=True)
            self._thread.start()

    def _stop_realtime_helpers(self):
        # Keep references to retiring workers. Never overlap them with a new
        # worker if a bounded network/conversion operation is still finishing.
        if self._ws_shadow:
            self._ws_shadow.stop(wait=False)
        if self._preview_client:
            self._preview_client.stop(wait=False)
        self._job_wakeup.request_wake()
        self._request_preview_wake()

    def _start_realtime_helpers(self):
        with self._lifecycle_lock:
            if not self.should_run_realtime_cloud() or not self._session_ready:
                return
            if self._ws_shadow is None or not self._ws_shadow.is_alive():
                self._ws_shadow = CloudJobWebSocketShadow(
                    device_id=cloud_identity.device_id,
                    client_token=cloud_identity.client_token,
                    client_session_id=cloud_identity.client_session_id,
                    on_wake=self._job_wakeup.request_wake,
                    on_health_change=self._on_websocket_health_change,
                    on_preview_wake=self._request_preview_wake,
                    version=APP_VERSION)
                self._ws_shadow.start()
            if self._preview_client is None or not self._preview_client.is_alive():
                from cloud_preview_client import CloudPreviewClient
                self._preview_client = CloudPreviewClient(self)
                self._preview_client.start()

    def stop(self):
        with self._lifecycle_lock:
            self._running = False
            with self._status_lock:
                self._online = False
            self._runtime_generation += 1
            self._session_ready = False
            self._stop_realtime_helpers()
        thread = self._thread
        if thread and thread is not threading.current_thread():
            thread.join(timeout=5)
        if self._thread and not self._thread.is_alive():
            self._thread = None

    def _schedule_presence(self, startup=False):
        delay = random.uniform(30, 180) if startup else 21600 + random.uniform(0, 900)
        self._next_presence = time.monotonic() + delay
        logger.info('Cloud mode=DORMANT presence scheduled in %.0fs', delay)

    def _send_presence(self):
        self._schedule_presence()
        try:
            self._post('/api/v1/client/presence', {
                'device_id': cloud_identity.device_id, 'version': APP_VERSION,
                'platform': 'FNOS_NAS', 'mode': 'DORMANT'})
            self._last_presence_at = time.time()
            logger.info('Cloud presence sent')
        except Exception:
            # No registration/heartbeat fallback, including 404 and timeout.
            logger.info('Cloud presence unavailable; continuing DORMANT')

    def _headers(self, include_session=False):
        headers = {
            'Accept': 'application/json',
            'Content-Type': 'application/json',
            'X-EasyPrinter-Client-Token': cloud_identity.client_token,
        }
        if include_session:
            headers['X-EasyPrinter-Client-Session'] = cloud_identity.client_session_id
        return headers

    def _url(self, path):
        return self.base_url + '/' + str(path or '').lstrip('/')

    @staticmethod
    def _memory_info():
        total = used = 0
        try:
            values = {}
            with open('/proc/meminfo', 'r', encoding='utf-8') as handle:
                for line in handle:
                    key, value = line.split(':', 1)
                    values[key] = int(value.strip().split()[0])
            total = int(values.get('MemTotal', 0) / 1024)
            available = int(values.get('MemAvailable', values.get('MemFree', 0)) / 1024)
            used = max(0, total - available)
        except Exception:
            pass
        return total, used

    @staticmethod
    def _disk_info():
        try:
            usage = shutil.disk_usage(config.DATA_DIR)
            return int(usage.total / (1024 ** 3)), int(usage.free / (1024 ** 3))
        except Exception:
            return 0, 0

    @staticmethod
    def _cpu_info():
        try:
            with open('/proc/cpuinfo', 'r', encoding='utf-8', errors='ignore') as handle:
                for line in handle:
                    if line.lower().startswith(('model name', 'hardware', 'processor')) and ':' in line:
                        value = line.split(':', 1)[1].strip()
                        if value:
                            return value[:500]
        except Exception:
            pass
        return platform.processor() or platform.machine()

    @staticmethod
    def _os_info():
        pretty = ''
        try:
            with open('/etc/os-release', 'r', encoding='utf-8') as handle:
                for line in handle:
                    if line.startswith('PRETTY_NAME='):
                        pretty = line.split('=', 1)[1].strip().strip('"')
                        break
        except Exception:
            pass
        kernel = platform.release()
        return (pretty or 'fnOS/Linux'), kernel

    def _printer_payload(self):
        printers = []
        for printer in cups_mgr.get_printers():
            name = str(printer.get('name') or '').strip()
            if not name:
                continue
            state = str(printer.get('state') or '').lower()
            online = bool(printer.get('accepting', True)) and state != 'stopped'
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

    def _device_info(self, include_name=False):
        mem_total, mem_used = self._memory_info()
        disk_total, disk_free = self._disk_info()
        os_name, kernel = self._os_info()
        info = {
            'device_id': cloud_identity.device_id,
            'device_uuid': cloud_identity.device_uuid,
            'version': APP_VERSION,
            'app_version': APP_VERSION,
            'os': os_name,
            'device_type': DEVICE_TYPE,
            'platform': DEVICE_PLATFORM,
            'client_session_id': cloud_identity.client_session_id,
            'cloud_enabled': True,
            'hostname': socket.gethostname()[:128],
            'os_info': os_name[:256],
            'os_version': kernel[:256],
            'cpu_info': self._cpu_info()[:512],
            'memory_total_mb': mem_total,
            'memory_used_mb': mem_used,
            'disk_total_gb': disk_total,
            'disk_free_gb': disk_free,
            'printers': self._printer_payload(),
            'supported_features': {
                'filePrint': True,
                'imagePrint': True,
                # Specialty Windows processing (photo grids/document-copy/exam)
                # is not advertised until its processing pipeline exists on fnOS.
                'photoPrint': False,
                'documentCopy': False,
                'examPrint': False,
                'a3Split': False,
                'invoicePrint': False,
                'ofd': False,
            },
            'document_processor_version': 'LibreOffice-' + (print_engine.document_processor_version() or 'unknown'),
        }
        if include_name:
            configured = os.environ.get('EASYPRINTER_DEVICE_NAME', '').strip()
            info['device_name'] = configured or ('飞牛NAS-' + socket.gethostname())[:100]
        return info

    def _decode_json(self, response):
        try:
            payload = response.json()
        except Exception:
            raise CloudApiError('INVALID_RESPONSE', 'Cloud response is not JSON', response.status_code)
        if response.status_code >= 400:
            code = payload.get('error_code') or payload.get('code') or 'HTTP_ERROR'
            message = payload.get('message') or payload.get('error_message') or str(payload)
            raise CloudApiError(str(code), str(message), response.status_code)
        # Server success shape is {code:0,data:{...}}. Keep compatibility with
        # direct-object responses used by older test deployments.
        if isinstance(payload, dict) and payload.get('code') not in (None, 0, '0'):
            raise CloudApiError(str(payload.get('error_code') or payload.get('code')), str(payload.get('message') or ''), response.status_code)
        if isinstance(payload, dict) and isinstance(payload.get('data'), dict):
            return payload['data']
        return payload if isinstance(payload, dict) else {}

    def _post(self, path, body, include_session=False):
        response = self._session.post(self._url(path), headers=self._headers(include_session), json=body, timeout=self.timeout)
        return self._decode_json(response)

    def _get(self, path, include_session=False):
        response = self._session.get(self._url(path), headers={k: v for k, v in self._headers(include_session).items() if k != 'Content-Type'}, timeout=self.timeout)
        return self._decode_json(response)

    def register(self):
        with self._registration_lock:
            data = self._post('/api/v1/client/register', {'info': self._device_info(include_name=not cloud_identity.registered)})
            cloud_identity.mark_registered()
            with self._status_lock:
                self._last_register = time.time()
                self._last_error = ''
                self._web_url = str(data.get('web_url') or '')
            logger.info('Cloud registration successful device=%s', cloud_identity.device_id)
            return data

    def ensure_registered(self):
        # Account binding and startup can race. Double-check under the same lock.
        with self._registration_lock:
            if cloud_identity.registered:
                return
            self.register()

    def heartbeat(self):
        generation = self._runtime_generation
        if not self.should_run_realtime_cloud():
            return {}
        data = self._post('/api/v1/client/heartbeat', {'info': self._device_info(include_name=False)})
        with self._lifecycle_lock:
            if generation != self._runtime_generation or not self.should_run_realtime_cloud():
                return {}
            with self._status_lock:
                self._online = True
                self._last_heartbeat = time.time()
                self._last_error = ''
            self._session_ready = True
        return data

    def create_bind_code(self):
        if not self.enabled:
            raise CloudApiError('CLOUD_DISABLED', 'Cloud printing is disabled')
        self.ensure_registered()
        return self._post('/api/v1/bind/create', {'device_id': cloud_identity.device_id})

    def published_printers(self):
        """Return the exact printer payload currently advertised to cloud/Web/mini-program."""
        return self._printer_payload()

    def status(self):
        with self._status_lock:
            return {
                'cloud_runtime_mode': ('UNREGISTERED' if not cloud_identity.registered
                    else ('ACTIVE' if self.should_run_realtime_cloud() else 'DORMANT')),
                'realtime_cloud_required': self._realtime_required,
                'last_presence_at': self._last_presence_at,
                'enabled': self.enabled,
                'online': self._online,
                'device_id': cloud_identity.device_id,
                'device_type': DEVICE_TYPE,
                'platform': DEVICE_PLATFORM,
                'api_url': self.base_url,
                'web_url': self._web_url,
                'last_heartbeat': self._last_heartbeat,
                'last_error': self._last_error,
                'processing_job': self._processing_job,
            }

    def _mark_error(self, exc):
        with self._status_lock:
            self._online = False
            self._last_error = f'{getattr(exc, "code", type(exc).__name__)}: {str(exc)}'[:500]

    def _poll_job(self):
        query = f'/api/v1/client/jobs?device_id={cloud_identity.device_id}'
        data = self._get(query, include_session=True)
        return data.get('job') if isinstance(data, dict) else None

    def _report_status(self, job_id, status, error_code=''):
        body = {'status': status}
        if error_code:
            body['error_code'] = error_code
        try:
            return self._post(f'/api/v1/client/jobs/{job_id}/status', body, include_session=True)
        except Exception as exc:
            logger.warning('Unable to report cloud job status job=%s status=%s: %s', job_id, status, exc)
            return None

    def _download_file(self, path, destination, expected_sha256='', expected_size=0):
        # First request must NOT automatically follow the COS redirect, otherwise
        # the private client token header could be forwarded to object storage.
        headers = {k: v for k, v in self._headers(True).items() if k != 'Content-Type'}
        response = self._session.get(self._url(path), headers=headers, timeout=self.timeout, stream=True, allow_redirects=False)
        if response.status_code in (301, 302, 303, 307, 308):
            location = response.headers.get('Location', '').strip()
            parsed = urlparse(location)
            if parsed.scheme != 'https' or not parsed.netloc:
                raise CloudApiError('DOWNLOAD_FAILED', 'Invalid storage redirect')
            response.close()
            response = requests.get(location, timeout=max(self.timeout, 60), stream=True, allow_redirects=True,
                                    headers={'User-Agent': f'EasyPrinter-fnOS/{APP_VERSION}'})
        if response.status_code >= 400:
            response.close()
            raise CloudApiError('DOWNLOAD_FAILED', f'HTTP {response.status_code}')
        hasher = hashlib.sha256()
        size = 0
        os.makedirs(os.path.dirname(destination), exist_ok=True)
        try:
            with open(destination, 'wb') as handle:
                for chunk in response.iter_content(chunk_size=1024 * 256):
                    if not chunk:
                        continue
                    handle.write(chunk)
                    hasher.update(chunk)
                    size += len(chunk)
        finally:
            response.close()
        if expected_size and int(expected_size) != size:
            raise CloudApiError('DOWNLOAD_FAILED', f'File size mismatch {size}/{expected_size}')
        digest = hasher.hexdigest()
        if expected_sha256 and digest.lower() != str(expected_sha256).lower():
            raise CloudApiError('DOWNLOAD_FAILED', 'SHA256 mismatch')
        return destination

    def _safe_name(self, name, fallback='print-file'):
        name = os.path.basename(str(name or '')).replace('\x00', '').strip()
        if not name:
            name = fallback
        return name[:240]

    def _process_job(self, job):
        job_id = str(job.get('job_id') or '').strip()
        if not job_id:
            return False
        with self._status_lock:
            self._processing_job = job_id
        work_dir = os.path.join(config.UPLOAD_DIR, 'cloud', job_id.replace('/', '_'))
        shutil.rmtree(work_dir, ignore_errors=True)
        os.makedirs(work_dir, exist_ok=True)
        try:
            print_mode = str(job.get('print_mode') or 'STANDARD').upper()
            if print_mode != 'STANDARD':
                logger.warning('fnOS processor does not yet support print_mode=%s job=%s', print_mode, job_id)
                self._report_status(job_id, 'FAILED', 'PROCESSOR_UNAVAILABLE')
                return False
            self._report_status(job_id, 'DOWNLOADING')
            original_name = self._safe_name(job.get('original_name'), 'cloud-file')
            local_path = os.path.join(work_dir, original_name)
            self._download_file(job.get('download_path', ''), local_path, job.get('sha256', ''), job.get('file_size', 0))

            self._report_status(job_id, 'PROCESSING')
            options = dict(job.get('print_options') or {})
            # Keep V1 scalar fields authoritative for compatibility.
            options.update({
                'copies': int(job.get('copies') or options.get('copies') or 1),
                'paper_size': str(job.get('paper_size') or options.get('paperSize') or ''),
                'orientation': str(job.get('orientation') or options.get('orientation') or 'auto'),
                'duplex': str(job.get('duplex') or 'none'),
                'color_mode': 'color' if bool(job.get('color')) else 'mono',
                'page_range': '' if str(job.get('page_range') or 'all').lower() == 'all' else str(job.get('page_range') or ''),
                'scale_mode': str(options.get('scaleMode') or 'FIT').lower(),
                'scale': int(options.get('scale') or 100),
                'margin': str(options.get('margin') or 'normal').lower(),
            })
            result = print_engine.execute_file_job(
                printer_name=str(job.get('printer_name') or ''),
                file_name=original_name,
                file_path=local_path,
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
                # Only a local CUPS availability failure bypasses the normal
                # heartbeat deadline. Conversion/download/general failures stay
                # quiet so the pressure reduction from #395 is preserved.
                return error_code == 'PRINTER_OFFLINE'
            final_state = result.get('cups_state') or 'completed'
            if final_state == 'completed':
                self._report_status(job_id, 'COMPLETED')
            elif final_state == 'canceled':
                self._report_status(job_id, 'CANCELED')
            else:
                self._report_status(job_id, 'FAILED', result.get('error_code') or 'PRINT_FAILED')
            return False
        except CloudApiError as exc:
            logger.error('Cloud job %s failed: %s %s', job_id, exc.code, exc)
            code = exc.code if exc.code in ('DOWNLOAD_FAILED', 'FILE_EXPIRED') else 'DOWNLOAD_FAILED'
            self._report_status(job_id, 'FAILED', code)
            return False
        except Exception as exc:
            logger.exception('Cloud job %s failed', job_id)
            self._report_status(job_id, 'FAILED', 'PRINT_FAILED')
            return False
        finally:
            shutil.rmtree(work_dir, ignore_errors=True)
            with self._status_lock:
                self._processing_job = ''

    def _step(self):
        """One scheduler turn; deadlines use a monotonic clock for offline tests."""
        now = time.monotonic()
        if not cloud_identity.registered:
            if now < self._next_register:
                return self._next_register - now
            self._next_register = now + 60
            self.ensure_registered()
        if not self.should_run_realtime_cloud():
            if self._ws_shadow and not self._ws_shadow.is_alive():
                self._ws_shadow = None
            if self._preview_client and not self._preview_client.is_alive():
                self._preview_client = None
            if now >= self._next_presence:
                self._send_presence()
            return max(0, self._next_presence - time.monotonic())
        generation = self._runtime_generation
        if now >= self._next_heartbeat:
            self.heartbeat()
            if generation != self._runtime_generation or not self.should_run_realtime_cloud():
                return 0
            self._next_heartbeat = time.monotonic() + self.heartbeat_interval
        if not self._session_ready:
            return max(0, self._next_heartbeat - time.monotonic())
        try:
            self._start_realtime_helpers()
        except Exception as exc:
            logger.warning('Cloud realtime helper unavailable; HTTP printing continues: %s', exc)
        if now >= self._next_poll:
            job = self._poll_job()
            if generation != self._runtime_generation or not self.should_run_realtime_cloud():
                return 0
            if job:
                refresh_printer_availability = False
                try:
                    refresh_printer_availability = self._process_job(job)
                finally:
                    self._request_preview_wake()
                if generation != self._runtime_generation or not self.should_run_realtime_cloud():
                    return 0
                post_job_now = time.monotonic()
                # A local PRINTER_OFFLINE result means the cloud printer snapshot
                # may now be stale. Mark the existing heartbeat deadline due
                # before sending so a failed selective refresh retries through
                # the normal loop/backoff instead of waiting a full 30 seconds.
                if refresh_printer_availability and post_job_now < self._next_heartbeat:
                    self._next_heartbeat = post_job_now
                # Normal short jobs stay quiet; long jobs and explicit local
                # availability failures refresh immediately.
                if _post_job_heartbeat_due(
                        refresh_printer_availability, post_job_now, self._next_heartbeat):
                    self.heartbeat()
                    if generation != self._runtime_generation or not self.should_run_realtime_cloud():
                        return 0
                    self._next_heartbeat = time.monotonic() + self.heartbeat_interval
            self._next_poll = time.monotonic() + (self.poll_interval if job else self._adaptive_poll_interval())
        return max(0, min(self._next_poll, self._next_heartbeat) - time.monotonic())

    def _loop(self):
        while self._running:
            generation = self._runtime_generation
            try:
                delay = self._step()
            except CloudApiError as exc:
                if generation != self._runtime_generation or not self._running:
                    continue
                self._mark_error(exc)
                logger.warning('Cloud client error %s', exc.code)
                # Keep released recovery for explicit missing/stale credentials.
                if self.should_run_realtime_cloud() and exc.code in (
                        'CLIENT_AUTH_REQUIRED', 'CLIENT_SESSION_STALE', 'DEVICE_NOT_FOUND'):
                    try:
                        self.register()
                        self._next_heartbeat = 0
                    except Exception:
                        pass
                delay = 10 if exc.status == 409 else 5
            except Exception as exc:
                if generation != self._runtime_generation or not self._running:
                    continue
                self._mark_error(exc)
                logger.warning('Cloud client loop error: %s', type(exc).__name__)
                delay = 5
            if not self._running:
                break
            if self._job_wakeup.wait_and_consume(delay):
                self._next_poll = 0
        if self._thread is threading.current_thread():
            self._thread = None


cloud_client = CloudClient()

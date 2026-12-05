import hashlib
import logging
import os
import random
import shutil
import threading
import time
from urllib.parse import urlparse

import requests

import config
from cloud_identity import cloud_identity
from converters.pdf_validator import validate_pdf
from doc_converter import doc_converter

logger = logging.getLogger(__name__)


class CloudPreviewClient:
    """Process Web Cloud preview jobs without touching the normal print queue.

    The released fnOS print path keeps polling /client/jobs exactly as before.
    This worker only claims /client/previews, converts the source to one local
    canonical PDF, uploads that PDF with the server-issued short-lived COS PUT
    URL, and marks the preview ready. It never creates a CUPS job.
    """

    MAX_PDF_SIZE = 100 * 1024 * 1024
    PAPER_MAP = {
        'A3': 'A3', 'A4': 'A4', 'A5': 'A5', 'B4': 'B4', 'B5': 'B5',
        'LETTER': 'Letter', 'LEGAL': 'Legal', 'EXECUTIVE': 'Executive',
    }

    def __init__(self, cloud_client):
        self.cloud = cloud_client
        self._running = False
        self._thread = None
        self._processing_preview = ''
        self._stop_event = threading.Event()
        self._preview_wakeup = cloud_client._preview_wakeup
        self._error_backoff = 0
        self.poll_interval = max(
            10, int(os.environ.get(
                'EASYPRINTER_CLOUD_PREVIEW_POLL_SECONDS', '10') or 10)
        )
        self.poll_jitter = max(
            0, min(5, int(os.environ.get(
                'EASYPRINTER_CLOUD_PREVIEW_POLL_JITTER_SECONDS', '3') or 3))
        )
        self._session = requests.Session()
        self._session.headers.update({'User-Agent': 'EasyPrinter-fnOS-preview'})
        # Reuse the released conversion manager. Its Office lock remains the
        # single authority for LibreOffice, preventing preview work from running
        # a second concurrent Office conversion beside a real print job.
        self._converter = doc_converter

    def is_alive(self):
        return bool(self._thread and self._thread.is_alive())

    def _run_worker(self):
        try:
            self._loop()
        finally:
            self._running = False
            self._thread = None
            self.cloud._job_wakeup.request_wake()

    def start(self):
        if self._running or self.is_alive():
            return
        self._running = True
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run_worker, name='fnos-cloud-preview', daemon=True)
        self._thread.start()
        logger.info('fnOS Web cloud preview worker started')

    def stop(self, wait=True):
        self._running = False
        self._stop_event.set()
        self._preview_wakeup.request_wake()
        thread = self._thread
        if wait and thread and thread is not threading.current_thread():
            thread.join(timeout=5)
        if not self.is_alive():
            self._thread = None
        try:
            self._session.close()
        except Exception:
            pass

    def _wait(self, seconds):
        """Wait interruptibly so a longer idle cadence never delays shutdown."""
        if not self._stop_event.is_set():
            self._preview_wakeup.wait(max(0.0, float(seconds)), stop_event=self._stop_event)

    def _idle_poll_delay(self):
        # Small jitter prevents hundreds of NAS clients that restarted together
        # from reconnecting to MySQL in the same second forever.
        base = max(self.poll_interval, self.cloud._adaptive_poll_interval())
        return base + random.uniform(0, self.poll_jitter)

    def _next_error_delay(self):
        self._error_backoff = min(60, max(10, self._error_backoff * 2))
        return self._error_backoff

    def _headers(self):
        return {
            'Accept': 'application/json',
            'Content-Type': 'application/json',
            'X-EasyPrinter-Client-Token': cloud_identity.client_token,
            'X-EasyPrinter-Client-Session': cloud_identity.client_session_id,
        }

    def _decode_json(self, response):
        return self.cloud._decode_json(response)

    def _get(self, path):
        headers = self._headers()
        headers.pop('Content-Type', None)
        response = self._session.get(
            self.cloud._url(path), headers=headers, timeout=self.cloud.timeout)
        return self._decode_json(response)

    def _post(self, path, body):
        response = self._session.post(
            self.cloud._url(path), headers=self._headers(), json=body,
            timeout=self.cloud.timeout)
        return self._decode_json(response)

    def _normal_print_busy(self):
        try:
            with self.cloud._status_lock:
                return bool(self.cloud._processing_job)
        except Exception:
            return False

    def _ready_to_poll(self):
        if not self._running or not cloud_identity.registered:
            return False
        try:
            with self.cloud._status_lock:
                online = bool(self.cloud._online)
        except Exception:
            online = False
        return online and not self._normal_print_busy()

    def _poll_preview(self):
        query = f'/api/v1/client/previews?device_id={cloud_identity.device_id}'
        data = self._get(query)
        return data.get('preview') if isinstance(data, dict) else None

    @staticmethod
    def _safe_name(name, fallback='preview-source'):
        value = os.path.basename(str(name or '')).replace('\x00', '').strip()
        return (value or fallback)[:240]

    def _download_source(self, preview, destination):
        path = str(preview.get('download_path') or '')
        headers = self._headers()
        headers.pop('Content-Type', None)
        response = self._session.get(
            self.cloud._url(path), headers=headers, timeout=self.cloud.timeout,
            stream=True, allow_redirects=False)
        if response.status_code in (301, 302, 303, 307, 308):
            location = response.headers.get('Location', '').strip()
            parsed = urlparse(location)
            if parsed.scheme.lower() != 'https' or not parsed.netloc:
                response.close()
                raise RuntimeError('preview download redirect is invalid')
            response.close()
            response = requests.get(
                location, timeout=max(self.cloud.timeout, 60), stream=True,
                allow_redirects=True,
                headers={'User-Agent': 'EasyPrinter-fnOS-preview'})
        if response.status_code >= 400:
            status = response.status_code
            response.close()
            raise RuntimeError(f'preview download HTTP {status}')

        expected_size = int(preview.get('file_size') or 0)
        expected_sha256 = str(preview.get('sha256') or '').strip().lower()
        hasher = hashlib.sha256()
        size = 0
        os.makedirs(os.path.dirname(destination), exist_ok=True)
        try:
            with open(destination, 'wb') as handle:
                for chunk in response.iter_content(chunk_size=1024 * 256):
                    if self._stop_event.is_set():
                        raise RuntimeError("preview stopped")
                    if not chunk:
                        continue
                    handle.write(chunk)
                    hasher.update(chunk)
                    size += len(chunk)
        finally:
            response.close()
        if expected_size and size != expected_size:
            raise RuntimeError(
                f'preview download size mismatch {size}/{expected_size}')
        digest = hasher.hexdigest().lower()
        if expected_sha256 and digest != expected_sha256:
            raise RuntimeError('preview download SHA256 mismatch')
        return destination

    def _wait_for_normal_print_gap(self, max_seconds=60):
        """Give already-running normal print work priority before conversion."""
        deadline = time.monotonic() + max(0, int(max_seconds))
        while self._running and self._normal_print_busy() and time.monotonic() < deadline:
            self._stop_event.wait(0.5)

    def _build_canonical_pdf(self, preview, source_path, canonical_path):
        ext = os.path.splitext(source_path)[1].lower()
        if ext == '.pdf':
            shutil.copy2(source_path, canonical_path)
        elif self._converter.is_image(source_path):
            paper = self.PAPER_MAP.get(
                str(preview.get('paper_size') or 'A4').upper(), 'A4')
            orientation = str(preview.get('orientation') or 'auto').lower()
            result = self._converter.image_to_print_pdf(
                source_path, canonical_path, paper_size=paper,
                orientation=orientation, margin_mm=5.0)
            if not result.success:
                raise RuntimeError(result.error_code or result.error_message or 'image conversion failed')
        elif self._converter.needs_conversion(source_path):
            result = self._converter.convert(source_path, canonical_path)
            if not result.success:
                raise RuntimeError(result.error_code or result.error_message or 'document conversion failed')
        else:
            raise RuntimeError('unsupported preview file type')

        valid, pages, code = validate_pdf(canonical_path)
        if not valid:
            raise RuntimeError(code or 'canonical PDF validation failed')
        size = os.path.getsize(canonical_path)
        if size <= 0 or size > self.MAX_PDF_SIZE:
            raise RuntimeError('canonical PDF exceeds size limit')
        logger.info(
            'fnOS preview canonical ready preview=%s pages=%s size=%s',
            preview.get('preview_id'), pages, size)
        return size

    def _init_asset(self, preview_id, size):
        data = self._post(
            f'/api/v1/client/previews/{preview_id}/assets/init',
            {'kind': 'CANONICAL', 'size': int(size)})
        asset_id = str(data.get('asset_id') or data.get('file_id') or '').strip()
        put_url = str(data.get('put_upload_url') or '').strip()
        put_host = str(data.get('put_upload_host') or '').strip().lower()
        content_type = str(data.get('put_content_type') or 'application/pdf').strip()
        if not asset_id or not put_url or not put_host:
            raise RuntimeError('preview upload reservation is incomplete')
        parsed = urlparse(put_url)
        if parsed.scheme.lower() != 'https' or parsed.netloc.lower() != put_host:
            raise RuntimeError('preview upload target is invalid')
        if content_type.lower() != 'application/pdf':
            raise RuntimeError('preview upload content type is invalid')
        return asset_id, put_url, content_type

    def _upload_pdf(self, put_url, content_type, canonical_path):
        size = os.path.getsize(canonical_path)
        with open(canonical_path, 'rb') as handle:
            response = requests.put(
                put_url,
                data=handle,
                headers={
                    'Content-Type': content_type,
                    'Content-Length': str(size),
                    'User-Agent': 'EasyPrinter-fnOS-preview',
                },
                timeout=max(self.cloud.timeout, 120),
                allow_redirects=False,
            )
        if response.status_code < 200 or response.status_code >= 300:
            raise RuntimeError(f'preview COS upload HTTP {response.status_code}')

    def _complete_asset(self, preview_id, asset_id):
        self._post(
            f'/api/v1/client/previews/{preview_id}/assets/complete',
            {'asset_id': asset_id})

    def _complete_preview(self, preview_id, canonical_file_id):
        self._post(
            f'/api/v1/client/previews/{preview_id}/complete',
            {'success': True, 'canonical_file_id': canonical_file_id})

    def _fail_preview(self, preview_id, code, message):
        safe_code = ''.join(
            ch for ch in str(code or 'PREVIEW_FAILED').upper()
            if ch.isalnum() or ch == '_')[:64] or 'PREVIEW_FAILED'
        safe_message = str(message or 'fnOS preview rendering failed')[:500]
        try:
            self._post(
                f'/api/v1/client/previews/{preview_id}/complete',
                {
                    'success': False,
                    'error_code': safe_code,
                    'error_message': safe_message,
                })
        except Exception as exc:
            logger.warning(
                'Unable to report fnOS preview failure preview=%s: %s',
                preview_id, exc)

    def _process_preview(self, preview):
        preview_id = str(preview.get('preview_id') or '').strip()
        if not preview_id:
            return
        self._processing_preview = preview_id
        safe_id = ''.join(ch if ch.isalnum() or ch in '-_' else '_' for ch in preview_id)
        work_dir = os.path.join(config.UPLOAD_DIR, 'cloud-preview', safe_id)
        shutil.rmtree(work_dir, ignore_errors=True)
        os.makedirs(work_dir, exist_ok=True)
        try:
            # A preview already claimed from the server may wait here while an
            # ordinary cloud print is running. This keeps preview work outside
            # the normal print state machine and gives actual printing priority.
            self._wait_for_normal_print_gap()
            if self._stop_event.is_set():
                return

            original_name = self._safe_name(
                preview.get('original_name'), 'preview-source')
            source_path = os.path.join(work_dir, original_name)
            canonical_path = os.path.join(work_dir, 'canonical.pdf')
            self._download_source(preview, source_path)
            if self._stop_event.is_set():
                return
            size = self._build_canonical_pdf(
                preview, source_path, canonical_path)
            if self._stop_event.is_set():
                return

            asset_id, put_url, content_type = self._init_asset(
                preview_id, size)
            if self._stop_event.is_set():
                return
            self._upload_pdf(put_url, content_type, canonical_path)
            if self._stop_event.is_set():
                return
            self._complete_asset(preview_id, asset_id)
            self._complete_preview(preview_id, asset_id)
            logger.info('fnOS Web cloud preview completed preview=%s', preview_id)
        except Exception as exc:
            if self._stop_event.is_set():
                return
            error_text = str(exc)[:400]
            logger.error(
                'fnOS Web cloud preview failed preview=%s: %s',
                preview_id, error_text, exc_info=True)
            lowered = error_text.lower()
            if 'download' in lowered or 'http 404' in lowered:
                code = 'PREVIEW_DOWNLOAD_FAILED'
                message = '飞牛 NAS 下载预览源文件失败，请重新上传后再试。'
            elif 'size limit' in lowered:
                code = 'PREVIEW_TOO_LARGE'
                message = '飞牛 NAS 生成的预览 PDF 超过大小限制。'
            elif 'upload' in lowered or 'cos' in lowered:
                code = 'PREVIEW_UPLOAD_FAILED'
                message = '飞牛 NAS 上传预览 PDF 失败，请稍后重试。'
            elif 'unsupported' in lowered:
                code = 'PREVIEW_UNSUPPORTED'
                message = '飞牛 NAS 当前无法为该文件生成打印预览。'
            else:
                code = 'PREVIEW_CONVERT_FAILED'
                message = '飞牛 NAS 生成打印预览失败，请检查文档或 LibreOffice 后重试。'
            self._fail_preview(preview_id, code, message)
        finally:
            shutil.rmtree(work_dir, ignore_errors=True)
            self._processing_preview = ''

    def _loop(self):
        while self._running:
            try:
                generation = self._preview_wakeup.requested_generation
                if not self._ready_to_poll():
                    # Never consume/reset a hint or backoff while normal print
                    # resources are busy. Print completion requests a generation.
                    if self._stop_event.is_set():
                        break
                    self._preview_wakeup.wait_for_change(generation, 1.0, stop_event=self._stop_event)
                    continue
                if self._stop_event.is_set():
                    break
                self._preview_wakeup.consume_if_idle()
                preview = self._poll_preview()
                self._error_backoff = 0
                if not self._running or self._stop_event.is_set():
                    break
                if preview:
                    self._process_preview(preview)
                    continue
                self._wait(self._idle_poll_delay())
            except Exception as exc:
                # Preview failures must never mark the main cloud client offline
                # or interfere with /client/jobs polling.
                logger.warning('fnOS preview worker poll error: %s', exc)
                self._wait(self._next_error_delay())

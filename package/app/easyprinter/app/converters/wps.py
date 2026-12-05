import logging
import os
import signal
import shlex
import shutil
import subprocess
import tempfile
import time

from .base import DocumentConverter
from .pdf_validator import validate_pdf

logger = logging.getLogger(__name__)


class WpsConverter(DocumentConverter):
    name = 'WPS'
    extensions = {'.doc', '.docx', '.xls', '.xlsx', '.ppt', '.pptx', '.rtf', '.txt', '.csv'}

    def __init__(self, settings=None):
        settings = settings or {}
        self.enabled = self._bool(settings.get('wps_enabled', os.environ.get('WPS_ENABLED', 'false')))
        self.executable = str(settings.get('wps_executable', os.environ.get('WPS_EXECUTABLE', ''))).strip() or self._find_executable()
        self.command_template = str(settings.get('wps_convert_command', os.environ.get('WPS_CONVERT_COMMAND', ''))).strip()
        self.version = self._version()
        if self.enabled and self.executable and self.command_template:
            logger.info('WPS Office detected: executable=%s version=%s', self.executable, self.version or 'unknown')
        elif self.enabled:
            logger.warning('WPS enabled but no verified WPS_CONVERT_COMMAND is configured')

    @staticmethod
    def _bool(value):
        return str(value).lower() in {'1', 'true', 'yes', 'on'}

    def _find_executable(self):
        for path in ('/usr/bin/wps', '/usr/bin/wps-office', '/opt/kingsoft/wps-office/office6/wps'):
            if os.path.isfile(path):
                return path
        return shutil.which('wps') or shutil.which('wps-office')

    def _version(self):
        if not self.executable:
            return None
        try:
            result = subprocess.run([self.executable, '--version'], capture_output=True, text=True, timeout=5)
            return (result.stdout or result.stderr).strip()[:120]
        except Exception:
            return None

    def is_available(self):
        # A binary alone is not enough: the automation command must be explicitly
        # configured and verified for the installed WPS build.
        return bool(self.enabled and self.executable and self.command_template)

    def status(self):
        return {'available': self.is_available(), 'enabled': self.enabled,
                'executable': self.executable or '', 'version': self.version or '',
                'automation_configured': bool(self.command_template),
                'worker': 'ready' if self.is_available() else 'disabled'}

    def convert(self, input_file, output_file=None, options=None):
        start = time.monotonic()
        ext = os.path.splitext(input_file)[1].lower()
        if ext not in self.extensions:
            return self._result(False, start, error_code='WPS_UNSUPPORTED_FORMAT', error_message=ext)
        if not self.is_available():
            return self._result(False, start, error_code='WPS_NOT_INSTALLED', error_message='WPS automation is not configured')
        work_dir = os.path.dirname(output_file) if output_file else tempfile.mkdtemp(prefix='easyprinter-wps-')
        os.makedirs(work_dir, exist_ok=True)
        output_file = output_file or os.path.join(work_dir, os.path.splitext(os.path.basename(input_file))[0] + '.pdf')
        command = self._build_command(input_file, output_file, work_dir)
        env = os.environ.copy()
        env.setdefault('DISPLAY', ':99')
        env.setdefault('HOME', os.path.join(work_dir, 'home'))
        os.makedirs(env['HOME'], exist_ok=True)
        try:
            process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                       text=True, env=env, start_new_session=True)
            try:
                stdout, stderr = process.communicate(timeout=self._timeout(ext))
            except subprocess.TimeoutExpired:
                self._terminate_process(process)
                return self._result(False, start, error_code='WPS_TIMEOUT', error_message='WPS conversion timeout')
            result = subprocess.CompletedProcess(command, process.returncode, stdout, stderr)
            if result.returncode != 0:
                return self._result(False, start, error_code='WPS_EXPORT_FAILED', error_message=(result.stderr or result.stdout or '')[:300])
            valid, pages, code = validate_pdf(output_file)
            if not valid:
                return self._result(False, start, error_code=code or 'OUTPUT_INVALID', error_message='WPS output is not a valid PDF')
            return self._result(True, start, output_path=output_file, page_count=pages, version=self.version)
        except Exception as exc:
            return self._result(False, start, error_code='WPS_CRASHED', error_message=str(exc)[:300])

    @staticmethod
    def _terminate_process(process):
        try:
            if os.name == 'posix':
                os.killpg(process.pid, signal.SIGTERM)
            else:
                process.terminate()
            process.wait(timeout=5)
        except Exception:
            try:
                if os.name == 'posix':
                    os.killpg(process.pid, signal.SIGKILL)
                else:
                    process.kill()
            except Exception:
                pass

    def _build_command(self, input_file, output_file, work_dir):
        values = {'wps': self.executable, 'input': input_file, 'output': output_file, 'output_dir': work_dir}
        return [part.format(**values) for part in shlex.split(self.command_template)]

    @staticmethod
    def _timeout(ext):
        return 120 if ext in {'.xls', '.xlsx', '.ppt', '.pptx'} else 60

    def _result(self, success, start, **kwargs):
        from .base import ConvertResult
        return ConvertResult(success=success, engine=self.name,
                             duration_ms=int((time.monotonic() - start) * 1000), **kwargs)

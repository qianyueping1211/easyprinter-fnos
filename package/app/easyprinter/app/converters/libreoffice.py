import json
import logging
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

import config
from font_preflight import report as font_preflight_report
from .base import DocumentConverter
from .pdf_validator import validate_pdf

logger = logging.getLogger(__name__)


class LibreOfficeConverter(DocumentConverter):
    name = 'LIBREOFFICE'
    office_extensions = {'.doc', '.docx', '.xls', '.xlsx', '.ppt', '.pptx',
                         '.odt', '.ods', '.odp', '.rtf', '.txt', '.html', '.htm', '.wps', '.csv'}
    image_extensions = {'.jpg', '.jpeg', '.png', '.gif', '.bmp', '.tiff', '.webp'}

    def __init__(self):
        self.executable = self._find_executable()
        self.version = self._get_version()
        # Kept as a persistent diagnostics/cache root.  Actual conversions use
        # an isolated user profile so old PDF/export settings can never leak
        # from one Office document to the next.
        self.profile_dir = os.environ.get(
            'EASYPRINTER_LIBREOFFICE_PROFILE',
            os.path.join(config.DATA_DIR, 'libreoffice-profile'),
        )
        self.home_dir = os.environ.get(
            'EASYPRINTER_LIBREOFFICE_HOME',
            os.path.join(config.DATA_DIR, 'libreoffice-home'),
        )
        os.makedirs(self.profile_dir, exist_ok=True)
        os.makedirs(self.home_dir, exist_ok=True)
        if self.executable:
            logger.info('LibreOffice detected: %s (%s)', self.executable, self.version or 'unknown')
        else:
            logger.warning('LibreOffice not detected')

    def _find_executable(self):
        for path in ('/usr/bin/libreoffice', '/usr/bin/soffice', '/snap/bin/libreoffice'):
            if os.path.isfile(path):
                return path
        return shutil.which('libreoffice') or shutil.which('soffice')

    def _get_version(self):
        if not self.executable:
            return None
        try:
            result = subprocess.run([self.executable, '--version'], capture_output=True, text=True, timeout=10)
            return (result.stdout or result.stderr).strip()[:120]
        except Exception:
            return None

    def is_available(self):
        return bool(self.executable)

    def needs_conversion(self, path):
        return os.path.splitext(path)[1].lower() in self.office_extensions

    def is_image(self, path):
        return os.path.splitext(path)[1].lower() in self.image_extensions

    def _env(self, profile_home=None):
        env = os.environ.copy()
        env.update({
            # A fresh HOME avoids stale LibreOffice/font cache state while the
            # mounted Windows font directory is changed from the web UI.
            'HOME': profile_home or self.home_dir,
            'SAL_USE_VCLPLUGIN': 'svp',
            'SAL_DISABLE_OPENCL': '1',
            'LANG': 'zh_CN.UTF-8',
            'LANGUAGE': 'zh_CN:zh',
            'LC_ALL': 'zh_CN.UTF-8',
        })
        return env

    @staticmethod
    def _pdf_options(ext):
        """Return deterministic PDF export properties.

        LibreOffice remembers several PDF options in the user profile.  Using a
        persistent profile without explicit FilterData can therefore turn a
        spreadsheet into one giant page or export hidden/notes pages depending
        on an earlier job.  These values are explicit and layout-neutral.
        """
        props = {
            'Quality': ('long', '100'),
            'ReduceImageResolution': ('boolean', 'false'),
            'SelectPdfVersion': ('long', '0'),
            'UseTaggedPDF': ('boolean', 'false'),
            'ExportNotes': ('boolean', 'false'),
            'ExportNotesInMargin': ('boolean', 'false'),
            'EmbedStandardFonts': ('boolean', 'true'),
            'IsAddStream': ('boolean', 'false'),
        }
        if ext in {'.doc', '.docx', '.odt', '.rtf', '.txt', '.html', '.htm', '.wps'}:
            props['IsSkipEmptyPages'] = ('boolean', 'false')
        if ext in {'.xls', '.xlsx', '.ods', '.csv'}:
            # Never use "whole sheet export".  It ignores the workbook paper
            # size/print ranges and is a common cause of wildly different XLSX.
            props['SinglePageSheets'] = ('boolean', 'false')
        if ext in {'.ppt', '.pptx', '.odp'}:
            props['ExportNotesPages'] = ('boolean', 'false')
            props['ExportOnlyNotesPages'] = ('boolean', 'false')
            props['ExportHiddenSlides'] = ('boolean', 'false')
        return {name: {'type': typ, 'value': value} for name, (typ, value) in props.items()}

    @staticmethod
    def _export_filter(ext):
        if ext in {'.xls', '.xlsx', '.ods', '.csv'}:
            return 'calc_pdf_Export'
        if ext in {'.ppt', '.pptx', '.odp'}:
            return 'impress_pdf_Export'
        return 'writer_pdf_Export'

    def _command(self, input_file, work_dir, profile_uri, ext, with_options=True):
        export_filter = self._export_filter(ext)
        target = 'pdf:' + export_filter
        if with_options:
            target += ':' + json.dumps(self._pdf_options(ext), ensure_ascii=False, separators=(',', ':'))
        return [
            self.executable,
            '--headless', '--invisible', '--nodefault', '--nologo', '--norestore',
            '--nofirststartwizard', '--nolockcheck',
            f'-env:UserInstallation={profile_uri}',
            '--convert-to', target,
            '--outdir', work_dir,
            input_file,
        ]

    @staticmethod
    def _pdf_font_audit(pdf_path):
        """Return a small pdffonts audit for logs/support diagnostics."""
        if not shutil.which('pdffonts'):
            return {'available': False, 'rows': []}
        try:
            result = subprocess.run(
                ['pdffonts', pdf_path], capture_output=True, text=True, timeout=20,
                env=dict(os.environ, LC_ALL='C', LANG='C', LANGUAGE='C'))
            if result.returncode != 0:
                return {'available': True, 'rows': [], 'error': (result.stderr or '')[:300]}
            lines = [line.rstrip() for line in (result.stdout or '').splitlines()]
            rows = lines[2:42] if len(lines) > 2 else []
            not_embedded = []
            # pdffonts columns are fixed-width-ish.  Split from the right:
            # name type encoding emb sub uni object ID.  Keep only obvious 'no'.
            for line in rows:
                parts = line.split()
                if len(parts) >= 7:
                    # Locate the yes/no triplet near the end instead of relying
                    # on a specific font type having one or two words.
                    yn = [i for i, value in enumerate(parts) if value in ('yes', 'no')]
                    if yn and parts[yn[0]] == 'no':
                        not_embedded.append(parts[0])
            return {'available': True, 'rows': rows, 'not_embedded': not_embedded[:20]}
        except Exception as exc:
            return {'available': True, 'rows': [], 'error': str(exc)[:300]}

    @staticmethod
    def _pdf_geometry(pdf_path):
        try:
            result = subprocess.run(
                ['pdfinfo', pdf_path], capture_output=True, text=True, timeout=15,
                env=dict(os.environ, LC_ALL='C', LANG='C', LANGUAGE='C'))
            for line in (result.stdout or '').splitlines():
                if line.lower().startswith('page size:'):
                    return line.split(':', 1)[1].strip()[:160]
        except Exception:
            pass
        return ''

    def convert(self, input_file, output_file=None, options=None):
        start = time.monotonic()
        if not self.is_available():
            return self._result(False, start, error_code='CONVERSION_FAILED', error_message='LibreOffice not installed')
        if not os.path.isfile(input_file):
            return self._result(False, start, error_code='CONVERSION_FAILED', error_message='Input file not found')

        ext = os.path.splitext(input_file)[1].lower()
        requested_dir = os.path.dirname(output_file) if output_file else None
        if requested_dir:
            os.makedirs(requested_dir, exist_ok=True)
        if output_file is None:
            requested_dir = tempfile.mkdtemp(prefix='easyprinter-convert-')
            output_file = os.path.join(requested_dir, os.path.splitext(os.path.basename(input_file))[0] + '.pdf')

        # Keep both the source path and LO profile ASCII-only.  This fixes NAS
        # locale edge cases and also guarantees each job starts from clean PDF
        # export / compatibility settings.
        stage_dir = tempfile.mkdtemp(prefix='easyprinter-lo-stage-')
        job_profile = tempfile.mkdtemp(prefix='easyprinter-lo-profile-')
        job_home = tempfile.mkdtemp(prefix='easyprinter-lo-home-')
        staged_input = os.path.join(stage_dir, 'source' + (ext or '.bin'))
        staged_pdf = os.path.join(stage_dir, 'source.pdf')
        try:
            shutil.copy2(input_file, staged_input)
        except Exception as exc:
            shutil.rmtree(stage_dir, ignore_errors=True)
            shutil.rmtree(job_profile, ignore_errors=True)
            shutil.rmtree(job_home, ignore_errors=True)
            return self._result(False, start, error_code='CONVERSION_FAILED', error_message=f'Unable to stage Office file: {exc}')

        profile_uri = Path(job_profile).resolve().as_uri()
        preflight = font_preflight_report(input_file)
        substitutions = preflight.get('substitutions') or []
        if substitutions:
            logger.warning('Office fidelity warning: %d font family/families still substituted: %s',
                           len(substitutions), substitutions[:20])
        else:
            logger.info('Office font preflight: all detected document fonts resolve to their real family')

        try:
            command = self._command(staged_input, stage_dir, profile_uri, ext, with_options=True)
            logger.info('LibreOffice high-fidelity conversion: ext=%s version=%s isolated_profile=yes',
                        ext, self.version or 'unknown')
            result = subprocess.run(command, capture_output=True, text=True,
                                    timeout=self._timeout(ext), env=self._env(job_home))
            if result.returncode != 0 or not os.path.isfile(staged_pdf):
                # Keep a compatibility fallback for a distro that parses the
                # filter JSON differently, but still use the isolated profile.
                logger.warning('LibreOffice explicit-filter conversion failed: %s',
                               (result.stderr or result.stdout or '')[:600])
                fallback = self._command(staged_input, stage_dir, profile_uri, ext, with_options=False)
                result = subprocess.run(fallback, capture_output=True, text=True,
                                        timeout=self._timeout(ext), env=self._env(job_home))
            if result.returncode != 0 or not os.path.isfile(staged_pdf):
                return self._result(False, start, error_code='CONVERSION_FAILED',
                                    error_message=(result.stderr or result.stdout or 'conversion failed')[:600],
                                    details={'font_preflight': preflight})

            valid, pages, code = validate_pdf(staged_pdf)
            if not valid:
                return self._result(False, start, error_code=code or 'OUTPUT_INVALID',
                                    error_message='LibreOffice output is not a valid PDF',
                                    details={'font_preflight': preflight})

            font_audit = self._pdf_font_audit(staged_pdf)
            geometry = self._pdf_geometry(staged_pdf)
            if font_audit.get('not_embedded'):
                logger.warning('PDF contains non-embedded fonts: %s', font_audit['not_embedded'])
            logger.info('LibreOffice PDF output: pages=%s page_size=%s fonts=%s',
                        pages, geometry or 'unknown', len(font_audit.get('rows') or []))
            shutil.copy2(staged_pdf, output_file)
            return self._result(
                True, start, output_path=output_file, page_count=pages, version=self.version,
                details={
                    'font_preflight': preflight,
                    'pdf_fonts': font_audit,
                    'page_size': geometry,
                    'isolated_profile': True,
                })
        except subprocess.TimeoutExpired:
            return self._result(False, start, error_code='CONVERSION_FAILED',
                                error_message='LibreOffice conversion timeout',
                                details={'font_preflight': preflight})
        except Exception as exc:
            logger.exception('LibreOffice conversion failed')
            return self._result(False, start, error_code='CONVERSION_FAILED',
                                error_message=str(exc)[:600], details={'font_preflight': preflight})
        finally:
            shutil.rmtree(stage_dir, ignore_errors=True)
            shutil.rmtree(job_profile, ignore_errors=True)
            shutil.rmtree(job_home, ignore_errors=True)

    @staticmethod
    def _timeout(ext):
        return 300 if ext in {'.xls', '.xlsx', '.ppt', '.pptx'} else 180

    def _result(self, success, start, **kwargs):
        from .base import ConvertResult
        return ConvertResult(success=success, engine=self.name,
                             duration_ms=int((time.monotonic() - start) * 1000), **kwargs)

import logging
import os
import tempfile
import threading
from PIL import Image, ImageOps

from .base import ConvertOptions, ConvertResult
from .libreoffice import LibreOfficeConverter

logger = logging.getLogger(__name__)


class ConversionManager:
    """Single-engine conversion manager.

    LibreOffice is intentionally the only Office engine on fnOS. A process-level
    lock serializes Office conversions because LibreOffice user profiles are not
    safe for concurrent headless writers.
    """

    office_extensions = LibreOfficeConverter.office_extensions
    image_extensions = LibreOfficeConverter.image_extensions

    def __init__(self):
        self.libreoffice = LibreOfficeConverter()
        self.engine = 'LIBREOFFICE'
        self._office_lock = threading.Lock()

    def is_available(self):
        return self.libreoffice.is_available()

    def needs_conversion(self, path):
        return os.path.splitext(path)[1].lower() in self.office_extensions

    def is_image(self, path):
        return os.path.splitext(path)[1].lower() in self.image_extensions

    def convert(self, input_file, output_file=None, options=None):
        options = options or ConvertOptions()
        if self.is_image(input_file):
            return self._image_to_pdf(input_file, output_file)
        with self._office_lock:
            return self.libreoffice.convert(input_file, output_file, options)

    PAPER_MM = {
        'A3': (297.0, 420.0), 'A4': (210.0, 297.0), 'A5': (148.0, 210.0),
        'A6': (105.0, 148.0), 'B4': (250.0, 353.0), 'B5': (176.0, 250.0),
        'B6': (125.0, 176.0), 'Letter': (215.9, 279.4), 'Legal': (215.9, 355.6),
        'Executive': (184.15, 266.7), 'Statement': (139.7, 215.9),
        'Tabloid': (279.4, 431.8), 'Ledger': (431.8, 279.4),
        '4x6': (101.6, 152.4), '5x7': (127.0, 177.8), 'Envelope': (110.0, 220.0),
    }

    @staticmethod
    def _flatten_image(image):
        image = ImageOps.exif_transpose(image)
        if image.mode in ('RGBA', 'P', 'LA'):
            if image.mode == 'P':
                image = image.convert('RGBA')
            background = Image.new('RGB', image.size, 'white')
            alpha = image.split()[-1] if image.mode in ('RGBA', 'LA') else None
            background.paste(image, mask=alpha)
            return background
        if image.mode != 'RGB':
            return image.convert('RGB')
        return image

    def _image_to_pdf(self, input_file, output_file=None):
        """Generic image conversion used outside the Web print preview pipeline."""
        start = __import__('time').monotonic()
        output_file = output_file or os.path.join(
            tempfile.mkdtemp(prefix='easyprinter-image-'),
            os.path.splitext(os.path.basename(input_file))[0] + '.pdf')
        try:
            with Image.open(input_file) as source:
                image = self._flatten_image(source)
                image.save(output_file, 'PDF', resolution=300.0)
                image.close()
            from .pdf_validator import validate_pdf
            valid, pages, code = validate_pdf(output_file)
            if not valid:
                return ConvertResult(False, engine='IMAGE', error_code=code or 'OUTPUT_INVALID', error_message='Image PDF is invalid')
            return ConvertResult(True, output_path=output_file, engine='IMAGE', page_count=pages,
                                 duration_ms=int((__import__('time').monotonic() - start) * 1000))
        except Exception as exc:
            return ConvertResult(False, engine='IMAGE', error_code='CONVERSION_FAILED', error_message=str(exc)[:300])

    def image_to_print_pdf(self, input_file, output_file, paper_size='A4', orientation='auto', margin_mm=5.0):
        """Place an image on the selected physical paper and return the exact printable PDF.

        The browser previews this PDF and the print job reuses the same bytes, so a photo is
        shown as it will sit on A4/A5/etc rather than as a borderless raw image.  Auto
        orientation follows the EXIF-corrected image aspect ratio.
        """
        start = __import__('time').monotonic()
        paper_size = paper_size if paper_size in self.PAPER_MM else 'A4'
        orientation = str(orientation or 'auto').lower()
        try:
            with Image.open(input_file) as source:
                image = self._flatten_image(source)
                detected = 'landscape' if image.width > image.height else 'portrait'
                resolved = detected if orientation == 'auto' else orientation
                if resolved not in ('portrait', 'landscape'):
                    resolved = detected
                width_mm, height_mm = self.PAPER_MM[paper_size]
                if resolved == 'landscape' and height_mm > width_mm:
                    width_mm, height_mm = height_mm, width_mm
                elif resolved == 'portrait' and width_mm > height_mm:
                    width_mm, height_mm = height_mm, width_mm

                dpi = 300.0
                px_per_mm = dpi / 25.4
                page_w = max(1, int(round(width_mm * px_per_mm)))
                page_h = max(1, int(round(height_mm * px_per_mm)))
                margin_px = max(0, int(round(float(margin_mm) * px_per_mm)))
                inner_w = max(1, page_w - margin_px * 2)
                inner_h = max(1, page_h - margin_px * 2)
                ratio = min(inner_w / max(1, image.width), inner_h / max(1, image.height))
                target = (max(1, int(round(image.width * ratio))), max(1, int(round(image.height * ratio))))
                if target != image.size:
                    image = image.resize(target, Image.Resampling.LANCZOS)
                page = Image.new('RGB', (page_w, page_h), 'white')
                x = (page_w - image.width) // 2
                y = (page_h - image.height) // 2
                page.paste(image, (x, y))
                page.save(output_file, 'PDF', resolution=dpi)
                page.close()
                image.close()

            from .pdf_validator import validate_pdf
            valid, pages, code = validate_pdf(output_file)
            if not valid:
                return ConvertResult(False, engine='IMAGE_PRINT', error_code=code or 'OUTPUT_INVALID', error_message='Image print PDF is invalid')
            return ConvertResult(
                True, output_path=output_file, engine='IMAGE_PRINT', page_count=pages,
                duration_ms=int((__import__('time').monotonic() - start) * 1000),
                details={'paper_size': paper_size, 'orientation': resolved,
                         'source_orientation': detected, 'margin_mm': float(margin_mm)})
        except Exception as exc:
            return ConvertResult(False, engine='IMAGE_PRINT', error_code='CONVERSION_FAILED', error_message=str(exc)[:300])

    def convert_to_pdf(self, input_path, output_dir=None):
        ext = os.path.splitext(input_path)[1].lower()
        if ext == '.pdf':
            return input_path, None
        if not self.needs_conversion(input_path) and not self.is_image(input_path):
            return None, f'Unsupported file format: {ext}'
        work_dir = output_dir or tempfile.mkdtemp(prefix='easyprinter-convert-')
        output_file = os.path.join(work_dir, os.path.splitext(os.path.basename(input_path))[0] + '.pdf')
        result = self.convert(input_path, output_file)
        if result.success:
            logger.info('Conversion complete engine=%s duration_ms=%s pages=%s', result.engine, result.duration_ms, result.page_count)
            return result.output_path, None
        return None, result.error_code or result.error_message or 'Conversion failed'

    def prepare_for_printing(self, file_path):
        ext = os.path.splitext(file_path)[1].lower()
        if ext == '.pdf':
            return file_path, None, False
        if self.needs_conversion(file_path) or self.is_image(file_path):
            path, error = self.convert_to_pdf(file_path)
            return path, error, bool(path)
        return file_path, None, False

    def status(self):
        return {
            'engine': 'LIBREOFFICE',
            'libreoffice': {
                'available': self.libreoffice.is_available(),
                'version': self.libreoffice.version or '',
                'profile_path': self.libreoffice.profile_dir,
                'profile_mode': 'isolated-per-job',
                'pdf_export_mode': 'explicit-high-fidelity',
            },
        }

    def fonts(self):
        from font_preflight import installed_font_map
        return installed_font_map()

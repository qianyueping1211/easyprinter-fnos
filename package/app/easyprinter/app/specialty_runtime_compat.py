import logging
import os

from print_engine import PrintEngine
from specialty_processor import (
    SpecialtyProcessor,
    SpecialtyProcessingError,
    _a4_canvas,
    _mm,
    _resample,
    _rotate_quarter,
    _save_pages,
    _source_image,
    _transform_for_index,
)

logger = logging.getLogger(__name__)
_applied = False
_original_process = SpecialtyProcessor.process
_original_requires_processing = SpecialtyProcessor.requires_processing
_original_invoice = SpecialtyProcessor._invoice
_original_execute_file_job = PrintEngine.execute_file_job

_CERTIFICATE_TYPES = ('ID_CARD', 'DRIVER_LICENSE', 'HOUSEHOLD_REGISTER')
# Keep this protocol value for backward compatibility with already-released
# mini-program jobs. It is never shown in the fnOS user interface or logs.
_TERMINAL_PROVIDER = 'TEXTIN'


def _truthy(value):
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    return str(value or '').strip().lower() in ('1', 'true', 'yes', 'on')


def _processed_result_is_final(self, job):
    """Return True only when the downloaded source is explicitly marked final.

    The mini-program may send an already-processed result file together with
    provider metadata. In that case fnOS must not run local document/exam
    enhancement again; it should enter the normal image/PDF printing path.
    """
    options = self._job_options(job)
    provider = str(
        options.get('processingProvider')
        or options.get('processing_provider')
        or ''
    ).strip().upper()
    if provider != _TERMINAL_PROVIDER:
        return False

    source = self._source_type(job)
    processing_job_id = str(
        options.get('processingJobId')
        or options.get('processing_job_id')
        or ''
    ).strip()

    if source == 'DOCUMENT_COPY':
        return (
            _truthy(options.get('documentProcessed'))
            or _truthy(options.get('document_processed'))
            or bool(processing_job_id)
        )

    if source == 'EXAM':
        restore_mode = str(
            options.get('restoreMode')
            or options.get('restore_mode')
            or ''
        ).strip().upper()
        return (
            _truthy(options.get('examProcessed'))
            or _truthy(options.get('exam_processed'))
            or restore_mode == _TERMINAL_PROVIDER
        )

    return False


def _requires_processing_without_duplicate_enhancement(self, job):
    if _processed_result_is_final(self, job):
        return False
    return _original_requires_processing(self, job)


def _cover_paste(canvas, image, box):
    """Fill an exact physical target rectangle using the Windows cover-crop rule."""
    left, top, right, bottom = [int(value) for value in box]
    width = max(1, right - left)
    height = max(1, bottom - top)
    source = image.convert('RGB')
    source_aspect = float(source.width) / max(1, source.height)
    target_aspect = float(width) / max(1, height)

    if source_aspect > target_aspect:
        crop_width = max(1, int(round(source.height * target_aspect)))
        crop_left = max(0, (source.width - crop_width) // 2)
        crop = source.crop((crop_left, 0, min(source.width, crop_left + crop_width), source.height))
    else:
        crop_height = max(1, int(round(source.width / target_aspect)))
        crop_top = max(0, (source.height - crop_height) // 2)
        crop = source.crop((0, crop_top, source.width, min(source.height, crop_top + crop_height)))

    fitted = crop.resize((width, height), _resample()) if crop.size != (width, height) else crop
    canvas.paste(fitted, (left, top))


def _windows_compatible_certificate(self, job, paths, work_dir, certificate_type):
    """Match the released Windows certificate canvas sizes, crop rule and spacing."""
    if len(paths) != 2:
        raise SpecialtyProcessingError('CONVERT_FAILED', 'Certificate print requires exactly two images')

    options = self._job_options(job)
    images = []
    for index, path in enumerate(paths):
        image = _source_image(path, work_dir, index)
        image = _rotate_quarter(image, _transform_for_index(options, index).get('rotation', 0))
        images.append(image)

    canvas = _a4_canvas()
    if certificate_type == 'HOUSEHOLD_REGISTER':
        # Windows: landscape 143 x 105 mm pages, stacked on portrait A4, ~2 mm gap.
        target_w, target_h = _mm(143.0), _mm(105.0)
        gap = _mm(2.0)
    elif certificate_type == 'DRIVER_LICENSE':
        # Windows: 88 x 60 mm, main/supplement vertically, 20 mm gap.
        target_w, target_h = _mm(88.0), _mm(60.0)
        gap = _mm(20.0)
    else:
        # Windows: 85.6 x 54 mm ID card, ~25 mm gap.
        target_w, target_h = _mm(85.6), _mm(54.0)
        gap = _mm(25.0)

    total_h = target_h * 2 + gap
    top = max(0, (canvas.height - total_h) // 2)
    left = max(0, (canvas.width - target_w) // 2)
    for index, image in enumerate(images):
        y = top + index * (target_h + gap)
        _cover_paste(canvas, image, (left, y, left + target_w, y + target_h))

    return _save_pages([canvas], os.path.join(work_dir, 'certificate-layout.pdf'))


def _invoice_with_rotations(self, job, paths, work_dir):
    """Honor mini-program invoice rotation before the existing A4 layout step."""
    options = self._job_options(job)
    layout = str(
        options.get('layout')
        or ('TWO_PER_A4' if self._print_mode(job) == 'INVOICE_2UP' else 'ONE_PER_A4')
    ).upper()
    if layout == 'TWO_PER_A4' and len(paths) != 2:
        raise SpecialtyProcessingError('CONVERT_FAILED', 'Two-up invoice print requires exactly two files')

    rotations = [
        int(_transform_for_index(options, index).get('rotation', 0) or 0) % 360
        for index in range(len(paths))
    ]
    if not any(rotations):
        return _original_invoice(self, job, paths, work_dir)

    rotated_paths = []
    for index, path in enumerate(paths):
        image = _source_image(path, work_dir, index)
        image = _rotate_quarter(image, rotations[index])
        rotated_path = os.path.join(work_dir, f'invoice-rotated-{index + 1:02d}.png')
        image.convert('RGB').save(rotated_path, 'PNG')
        rotated_paths.append(rotated_path)
    return _original_invoice(self, job, rotated_paths, work_dir)


def _process_with_real_certificate_type(self, job, source_paths, work_dir):
    # Defense in depth: requires_processing() normally bypasses this method for
    # an explicitly completed upstream result. If another caller invokes
    # process() directly, return the already-processed bytes instead of applying
    # enhancement a second time.
    if _processed_result_is_final(self, job):
        logger.info(
            'Skipping duplicate fnOS enhancement for completed upstream result job=%s source=%s',
            str(job.get('job_id') or ''),
            self._source_type(job),
        )
        return source_paths[0]

    # The mini-program intentionally keeps print_mode=ID_CARD for all released
    # certificate workflows. The physical document type lives in
    # processing_options.certificateType/certificate_type, so it must win over
    # print_mode and old submitted jobs stay compatible.
    options = self._job_options(job)
    certificate_type = str(
        options.get('certificateType')
        or options.get('certificate_type')
        or ''
    ).upper()
    if certificate_type in _CERTIFICATE_TYPES:
        if len(source_paths) != 2:
            raise SpecialtyProcessingError('CONVERT_FAILED', 'Certificate print requires exactly two images')
        return self._certificate(job, source_paths, work_dir, certificate_type)
    return _original_process(self, job, source_paths, work_dir)


def _execute_processed_pdf_at_actual_size(self, printer_name, file_name, file_path,
                                          options=None, submitted_by='cloud',
                                          cloud_job_id='', on_submitted=None):
    effective = dict(options or {})
    # SpecialtyProcessor has already composed a complete physical A4 page.
    # Re-fitting that PDF would shrink ID-card/driver-license dimensions.
    if str(file_name or '').lower().endswith('-processed.pdf'):
        effective['scale_mode'] = 'actual'
        effective['margin'] = 'none'
    return _original_execute_file_job(
        self, printer_name, file_name, file_path, effective,
        submitted_by=submitted_by, cloud_job_id=cloud_job_id,
        on_submitted=on_submitted)


def apply_specialty_compat():
    global _applied
    if _applied:
        return
    SpecialtyProcessor.requires_processing = _requires_processing_without_duplicate_enhancement
    SpecialtyProcessor._certificate = _windows_compatible_certificate
    SpecialtyProcessor._invoice = _invoice_with_rotations
    SpecialtyProcessor.process = _process_with_real_certificate_type
    PrintEngine.execute_file_job = _execute_processed_pdf_at_actual_size
    _applied = True
    logger.info(
        'fnOS specialty compatibility enabled: upstream-result passthrough + '
        'Windows certificate geometry + invoice rotation + actual-size output'
    )

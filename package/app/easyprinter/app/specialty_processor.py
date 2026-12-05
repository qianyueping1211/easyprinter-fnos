import json
import logging
import math
import os
import subprocess

from PIL import Image, ImageEnhance, ImageFilter, ImageOps
from pypdf import PdfReader, PdfWriter

logger = logging.getLogger(__name__)

A4_MM = (210.0, 297.0)
DEFAULT_DPI = 300

try:
    import cv2
    import numpy as np
except Exception:
    cv2 = None
    np = None


class SpecialtyProcessingError(RuntimeError):
    def __init__(self, code, message=''):
        super().__init__(message or code)
        self.code = code or 'CONVERT_FAILED'


def _json_object(value):
    if isinstance(value, dict):
        return dict(value)
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
            return parsed if isinstance(parsed, dict) else {}
        except Exception:
            return {}
    return {}


def _mm(value, dpi=DEFAULT_DPI):
    return max(1, int(round(float(value) * dpi / 25.4)))


def _a4_canvas(dpi=DEFAULT_DPI):
    return Image.new('RGB', (_mm(A4_MM[0], dpi), _mm(A4_MM[1], dpi)), 'white')


def _resample():
    return getattr(Image, 'Resampling', Image).LANCZOS


def _open_image(path):
    try:
        with Image.open(path) as image:
            return ImageOps.exif_transpose(image).convert('RGB')
    except Exception as exc:
        raise SpecialtyProcessingError('CONVERT_FAILED', f'Unable to open image: {exc}')


def _rotate_quarter(image, degrees):
    value = int(degrees or 0) % 360
    if value not in (0, 90, 180, 270):
        value = int(round(value / 90.0) * 90) % 360
    return image.rotate(-value, expand=True, fillcolor='white') if value else image


def _fit_paste(canvas, image, box, allow_upscale=True):
    left, top, right, bottom = [int(v) for v in box]
    width = max(1, right - left)
    height = max(1, bottom - top)
    source = image.convert('RGB')
    scale = min(width / source.width, height / source.height)
    if not allow_upscale:
        scale = min(1.0, scale)
    target = (max(1, int(round(source.width * scale))), max(1, int(round(source.height * scale))))
    fitted = source.resize(target, _resample()) if target != source.size else source
    x = left + (width - fitted.width) // 2
    y = top + (height - fitted.height) // 2
    canvas.paste(fitted, (x, y))


def _save_pages(pages, output_path, dpi=DEFAULT_DPI):
    if not pages:
        raise SpecialtyProcessingError('CONVERT_FAILED', 'No printable pages were generated')
    writer = PdfWriter()
    temp_paths = []
    try:
        for index, page in enumerate(pages):
            tmp = os.path.join(os.path.dirname(output_path), f'.page-{index + 1}.pdf')
            page.convert('RGB').save(tmp, 'PDF', resolution=float(dpi))
            temp_paths.append(tmp)
            reader = PdfReader(tmp)
            if not reader.pages:
                raise SpecialtyProcessingError('CONVERT_FAILED', 'Generated PDF page is empty')
            writer.add_page(reader.pages[0])
        with open(output_path, 'wb') as handle:
            writer.write(handle)
        return output_path
    finally:
        for tmp in temp_paths:
            try:
                os.remove(tmp)
            except Exception:
                pass


def _render_pdf_first_page(path, work_dir, index, dpi=DEFAULT_DPI):
    stem = os.path.join(work_dir, f'render-{index:02d}')
    result = subprocess.run(
        ['pdftoppm', '-f', '1', '-singlefile', '-png', '-r', str(int(dpi)), path, stem],
        capture_output=True, text=True, timeout=120)
    rendered = stem + '.png'
    if result.returncode != 0 or not os.path.exists(rendered):
        raise SpecialtyProcessingError('CONVERT_FAILED',
                                       (result.stderr or result.stdout or 'Unable to render PDF')[:300])
    return _open_image(rendered)


def _source_image(path, work_dir, index, dpi=DEFAULT_DPI):
    if os.path.splitext(path)[1].lower() == '.pdf':
        return _render_pdf_first_page(path, work_dir, index, dpi)
    return _open_image(path)


def _transform_for_index(options, index):
    transforms = options.get('image_transforms')
    if not isinstance(transforms, list) or index >= len(transforms) or not isinstance(transforms[index], dict):
        return {}
    return transforms[index]


def _cv_read(path):
    if cv2 is None or np is None:
        return None
    try:
        data = np.fromfile(path, dtype=np.uint8)
        return cv2.imdecode(data, cv2.IMREAD_COLOR)
    except Exception:
        return None


def _cv_rotate_quarter(image, degrees):
    value = int(degrees or 0) % 360
    if value == 90:
        return cv2.rotate(image, cv2.ROTATE_90_CLOCKWISE)
    if value == 180:
        return cv2.rotate(image, cv2.ROTATE_180)
    if value == 270:
        return cv2.rotate(image, cv2.ROTATE_90_COUNTERCLOCKWISE)
    return image


def _order_quad(points):
    rect = np.zeros((4, 2), dtype='float32')
    sums = points.sum(axis=1)
    diffs = np.diff(points, axis=1).reshape(-1)
    rect[0] = points[np.argmin(sums)]
    rect[2] = points[np.argmax(sums)]
    rect[1] = points[np.argmin(diffs)]
    rect[3] = points[np.argmax(diffs)]
    return rect


def _document_warp(image):
    if cv2 is None or np is None or image is None:
        return image
    height, width = image.shape[:2]
    scale = min(1.0, 1600.0 / max(height, width))
    small = cv2.resize(image, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA) if scale < 1 else image.copy()
    gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
    gray = cv2.GaussianBlur(gray, (5, 5), 0)
    edges = cv2.Canny(gray, 50, 150)
    edges = cv2.dilate(edges, np.ones((3, 3), np.uint8), iterations=1)
    contours, _ = cv2.findContours(edges, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
    image_area = float(small.shape[0] * small.shape[1])
    best = None
    best_area = 0.0
    for contour in sorted(contours, key=cv2.contourArea, reverse=True)[:20]:
        perimeter = cv2.arcLength(contour, True)
        approx = cv2.approxPolyDP(contour, 0.02 * perimeter, True)
        area = cv2.contourArea(approx)
        if len(approx) == 4 and area > image_area * 0.18 and area > best_area:
            best = approx.reshape(4, 2).astype('float32')
            best_area = area
    if best is None:
        return image
    best /= scale
    rect = _order_quad(best)
    tl, tr, br, bl = rect
    max_width = int(max(np.linalg.norm(br - bl), np.linalg.norm(tr - tl)))
    max_height = int(max(np.linalg.norm(tr - br), np.linalg.norm(tl - bl)))
    if max_width < 100 or max_height < 100:
        return image
    destination = np.array([[0, 0], [max_width - 1, 0],
                            [max_width - 1, max_height - 1], [0, max_height - 1]], dtype='float32')
    matrix = cv2.getPerspectiveTransform(rect, destination)
    return cv2.warpPerspective(image, matrix, (max_width, max_height),
                               flags=cv2.INTER_CUBIC, borderMode=cv2.BORDER_CONSTANT,
                               borderValue=(255, 255, 255))


def _deskew(image):
    if cv2 is None or np is None or image is None:
        return image
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    edges = cv2.Canny(gray, 60, 180)
    lines = cv2.HoughLinesP(edges, 1, np.pi / 180.0, 120,
                            minLineLength=max(80, image.shape[1] // 5), maxLineGap=20)
    if lines is None:
        return image
    angles = []
    for line in lines[:100]:
        x1, y1, x2, y2 = line[0]
        angle = math.degrees(math.atan2(y2 - y1, x2 - x1))
        while angle <= -90:
            angle += 180
        while angle > 90:
            angle -= 180
        if -15 <= angle <= 15:
            angles.append(angle)
    if not angles:
        return image
    angle = float(np.median(np.array(angles)))
    if abs(angle) < 0.35:
        return image
    height, width = image.shape[:2]
    matrix = cv2.getRotationMatrix2D((width / 2.0, height / 2.0), angle, 1.0)
    return cv2.warpAffine(image, matrix, (width, height), flags=cv2.INTER_CUBIC,
                          borderMode=cv2.BORDER_CONSTANT, borderValue=(255, 255, 255))


def _normalize_background(gray):
    if cv2 is None:
        return gray
    background = cv2.GaussianBlur(gray, (0, 0), 25)
    return cv2.divide(gray, background, scale=255)


def _cv_to_pil(image):
    if image is None:
        raise SpecialtyProcessingError('CONVERT_FAILED', 'Image processing failed')
    if len(image.shape) == 2:
        return Image.fromarray(image).convert('RGB')
    return Image.fromarray(cv2.cvtColor(image, cv2.COLOR_BGR2RGB)).convert('RGB')


def _pillow_document_fallback(path, mode, rotation=0):
    image = _rotate_quarter(_open_image(path), rotation)
    if mode == 'ORIGINAL':
        return image
    gray = ImageOps.grayscale(image)
    gray = ImageOps.autocontrast(gray, cutoff=1)
    if mode == 'BLACK_WHITE':
        gray = gray.filter(ImageFilter.MedianFilter(3))
        return gray.point(lambda value: 255 if value > 172 else 0).convert('RGB')
    gray = ImageEnhance.Contrast(gray).enhance(1.22)
    gray = ImageEnhance.Sharpness(gray).enhance(1.45)
    return gray.convert('RGB')


def _process_document_image(path, options, index):
    transform = _transform_for_index(options, index)
    rotation = transform.get('rotation', 0)
    mode = str(options.get('mode') or 'DOCUMENT').upper()
    image = _cv_read(path)
    if image is None:
        return _pillow_document_fallback(path, mode, rotation)
    image = _cv_rotate_quarter(image, rotation)
    if options.get('autoCrop', True) or options.get('perspectiveCorrection', True):
        image = _document_warp(image)
    if mode == 'ORIGINAL':
        return _cv_to_pil(image)

    if mode == 'BLACK_WHITE':
        gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
        if options.get('removeShadow', True):
            gray = _normalize_background(gray)
        gray = cv2.GaussianBlur(gray, (3, 3), 0)
        binary = cv2.adaptiveThreshold(gray, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C,
                                       cv2.THRESH_BINARY, 31, 13)
        return _cv_to_pil(binary)

    lab = cv2.cvtColor(image, cv2.COLOR_BGR2LAB)
    l_channel, a_channel, b_channel = cv2.split(lab)
    if options.get('removeShadow', True):
        l_channel = _normalize_background(l_channel)
    l_channel = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8)).apply(l_channel)
    enhanced = cv2.cvtColor(cv2.merge((l_channel, a_channel, b_channel)), cv2.COLOR_LAB2BGR)
    sharp = float(options.get('sharpness', 50) or 50) / 100.0
    if sharp > 0:
        blurred = cv2.GaussianBlur(enhanced, (0, 0), 1.0)
        enhanced = cv2.addWeighted(enhanced, 1.0 + min(1.2, sharp), blurred, -min(1.2, sharp), 0)
    return _cv_to_pil(enhanced)


def _process_exam_image(path, options, index):
    transform = _transform_for_index(options, index)
    rotation = transform.get('rotation', 0)
    mode = str(options.get('examMode') or 'STANDARD').upper()
    image = _cv_read(path)
    if image is None:
        fallback = _rotate_quarter(_open_image(path), rotation)
        if mode == 'ORIGINAL':
            return fallback
        gray = ImageOps.autocontrast(ImageOps.grayscale(fallback), cutoff=1)
        if mode == 'PENCIL':
            return ImageEnhance.Contrast(gray).enhance(1.08).convert('RGB')
        return gray.point(lambda value: 255 if value > 185 else value).convert('RGB')

    image = _cv_rotate_quarter(image, rotation)
    if mode != 'ORIGINAL' and options.get('autoDeskew', True):
        image = _deskew(image)
    if mode == 'ORIGINAL':
        return _cv_to_pil(image)
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    if options.get('removeBackground', True):
        gray = _normalize_background(gray)
    if mode == 'PENCIL':
        gray = cv2.createCLAHE(clipLimit=1.35, tileGridSize=(8, 8)).apply(gray)
        gray = cv2.convertScaleAbs(gray, alpha=1.04, beta=-3)
        return _cv_to_pil(gray)
    gray = cv2.createCLAHE(clipLimit=2.2, tileGridSize=(8, 8)).apply(gray)
    binary = cv2.adaptiveThreshold(gray, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C,
                                   cv2.THRESH_BINARY, 35, 11)
    return _cv_to_pil(binary)


class SpecialtyProcessor:
    def _job_options(self, job):
        return _json_object(job.get('processing_options') or
                            job.get('processingOptions') or
                            job.get('processing_options_json'))

    def _source_type(self, job):
        return str(job.get('source_type') or job.get('content_source_type') or 'FILE').upper()

    def _print_mode(self, job):
        return str(job.get('print_mode') or 'STANDARD').upper()

    def requires_processing(self, job):
        source = self._source_type(job)
        mode = self._print_mode(job)
        options = self._job_options(job)
        if source in ('PHOTO', 'DOCUMENT_COPY', 'EXAM', 'INVOICE'):
            return True
        if mode in ('INVOICE_2UP', 'ID_CARD', 'DRIVER_LICENSE', 'HOUSEHOLD_REGISTER', 'COLLAGE'):
            return True
        if str(options.get('certificateType') or '').upper() in ('ID_CARD', 'DRIVER_LICENSE', 'HOUSEHOLD_REGISTER'):
            return len(job.get('source_files') or []) >= 2
        return False

    def process(self, job, source_paths, work_dir):
        if not source_paths:
            raise SpecialtyProcessingError('CONVERT_FAILED', 'No source files')
        source = self._source_type(job)
        mode = self._print_mode(job)
        if source == 'A3_SPLIT':
            raise SpecialtyProcessingError('PROCESSOR_UNAVAILABLE', 'A3 split remains disabled on fnOS')
        if mode in ('ID_CARD', 'DRIVER_LICENSE', 'HOUSEHOLD_REGISTER'):
            return self._certificate(job, source_paths, work_dir, mode)
        options = self._job_options(job)
        certificate = str(options.get('certificateType') or '').upper()
        if certificate in ('ID_CARD', 'DRIVER_LICENSE', 'HOUSEHOLD_REGISTER') and len(source_paths) >= 2:
            return self._certificate(job, source_paths, work_dir, certificate)
        if source == 'INVOICE' or mode == 'INVOICE_2UP':
            return self._invoice(job, source_paths, work_dir)
        if source == 'PHOTO' or mode == 'COLLAGE':
            return self._photo(job, source_paths, work_dir)
        if source == 'DOCUMENT_COPY':
            return self._document_copy(job, source_paths, work_dir)
        if source == 'EXAM':
            return self._exam(job, source_paths, work_dir)
        return source_paths[0]

    def _photo(self, job, paths, work_dir):
        options = self._job_options(job)
        layout = str(options.get('layout') or 'ONE_PER_PAGE').upper()
        if self._print_mode(job) == 'COLLAGE':
            layout = 'FOUR_PER_PAGE'
        rows, cols = {
            'ONE_PER_PAGE': (1, 1),
            'TWO_PER_PAGE': (2, 1),
            'FOUR_PER_PAGE': (2, 2),
            'SIX_PER_PAGE': (3, 2),
            'NINE_PER_PAGE': (3, 3),
        }.get(layout, (1, 1))
        capacity = rows * cols
        margin = _mm(10)
        gap = _mm(4)
        pages = []
        for offset in range(0, len(paths), capacity):
            canvas = _a4_canvas()
            usable_w = canvas.width - margin * 2 - gap * (cols - 1)
            usable_h = canvas.height - margin * 2 - gap * (rows - 1)
            cell_w = usable_w // cols
            cell_h = usable_h // rows
            for local_index, path in enumerate(paths[offset:offset + capacity]):
                global_index = offset + local_index
                image = _source_image(path, work_dir, global_index)
                image = _rotate_quarter(image, _transform_for_index(options, global_index).get('rotation', 0))
                row = local_index // cols
                col = local_index % cols
                left = margin + col * (cell_w + gap)
                top = margin + row * (cell_h + gap)
                _fit_paste(canvas, image, (left, top, left + cell_w, top + cell_h), True)
            pages.append(canvas)
        return _save_pages(pages, os.path.join(work_dir, 'photo-layout.pdf'))

    def _document_copy(self, job, paths, work_dir):
        options = self._job_options(job)
        margin = _mm(7)
        pages = []
        for index, path in enumerate(paths):
            image = _process_document_image(path, options, index)
            canvas = _a4_canvas()
            _fit_paste(canvas, image, (margin, margin, canvas.width - margin, canvas.height - margin), True)
            pages.append(canvas)
        return _save_pages(pages, os.path.join(work_dir, 'document-copy.pdf'))

    def _exam(self, job, paths, work_dir):
        options = self._job_options(job)
        margin = _mm(6)
        pages = []
        for index, path in enumerate(paths):
            image = _process_exam_image(path, options, index)
            canvas = _a4_canvas()
            _fit_paste(canvas, image, (margin, margin, canvas.width - margin, canvas.height - margin), True)
            pages.append(canvas)
        return _save_pages(pages, os.path.join(work_dir, 'exam-enhanced.pdf'))

    def _certificate(self, job, paths, work_dir, certificate_type):
        if len(paths) < 2:
            raise SpecialtyProcessingError('CONVERT_FAILED', 'Certificate print requires two images')
        options = self._job_options(job)
        width_mm, height_mm = {
            'ID_CARD': (85.6, 54.0),
            'DRIVER_LICENSE': (88.0, 60.0),
            'HOUSEHOLD_REGISTER': (105.0, 143.0),
        }.get(certificate_type, (85.6, 54.0))
        images = []
        for index, path in enumerate(paths[:2]):
            image = _source_image(path, work_dir, index)
            image = _rotate_quarter(image, _transform_for_index(options, index).get('rotation', 0))
            images.append(image)
        pages = []
        target_w, target_h = _mm(width_mm), _mm(height_mm)
        if certificate_type == 'HOUSEHOLD_REGISTER':
            for image in images:
                canvas = _a4_canvas()
                left = (canvas.width - target_w) // 2
                top = (canvas.height - target_h) // 2
                _fit_paste(canvas, image, (left, top, left + target_w, top + target_h), True)
                pages.append(canvas)
        else:
            canvas = _a4_canvas()
            gap = _mm(10)
            total_h = target_h * 2 + gap
            top = max(_mm(12), (canvas.height - total_h) // 2)
            left = (canvas.width - target_w) // 2
            for index, image in enumerate(images):
                y = top + index * (target_h + gap)
                _fit_paste(canvas, image, (left, y, left + target_w, y + target_h), True)
            pages.append(canvas)
        return _save_pages(pages, os.path.join(work_dir, 'certificate-layout.pdf'))

    def _invoice(self, job, paths, work_dir):
        options = self._job_options(job)
        layout = str(options.get('layout') or ('TWO_PER_A4' if self._print_mode(job) == 'INVOICE_2UP' else 'ONE_PER_A4')).upper()
        if layout == 'TWO_PER_A4' and len(paths) != 2:
            raise SpecialtyProcessingError('CONVERT_FAILED', 'Two-up invoice print requires two files')
        images = [_source_image(path, work_dir, index) for index, path in enumerate(paths)]
        margin = _mm(8)
        gap = _mm(5)
        pages = []
        if layout == 'TWO_PER_A4':
            canvas = _a4_canvas()
            half_h = (canvas.height - margin * 2 - gap) // 2
            _fit_paste(canvas, images[0], (margin, margin, canvas.width - margin, margin + half_h), True)
            top2 = margin + half_h + gap
            _fit_paste(canvas, images[1], (margin, top2, canvas.width - margin, canvas.height - margin), True)
            pages.append(canvas)
        else:
            for image in images:
                canvas = _a4_canvas()
                _fit_paste(canvas, image, (margin, margin, canvas.width - margin, canvas.height - margin), True)
                pages.append(canvas)
        return _save_pages(pages, os.path.join(work_dir, 'invoice-layout.pdf'))


specialty_processor = SpecialtyProcessor()

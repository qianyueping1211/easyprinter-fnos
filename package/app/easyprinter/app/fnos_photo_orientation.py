"""Keep mini-program photo printing orientation consistent with local Web print.

Local Web image preview already applies EXIF transpose and resolves `auto` from
the corrected image aspect ratio.  The specialty PHOTO path historically built
a portrait A4 canvas unconditionally.  This adapter keeps existing grid layouts
but gives ONE_PER_PAGE the same automatic A4 portrait/landscape behavior.
"""

import os

from specialty_processor import (
    A4_MM,
    DEFAULT_DPI,
    SpecialtyProcessor,
    _fit_paste,
    _mm,
    _rotate_quarter,
    _save_pages,
    _source_image,
    _transform_for_index,
)
from PIL import Image


_applied = False


def _a4_canvas(orientation='portrait', dpi=DEFAULT_DPI):
    width_mm, height_mm = A4_MM
    if str(orientation or '').lower() == 'landscape':
        width_mm, height_mm = height_mm, width_mm
    return Image.new('RGB', (_mm(width_mm, dpi), _mm(height_mm, dpi)), 'white')


def _requested_orientation(job, options):
    print_options = job.get('print_options') or job.get('printOptions') or {}
    if not isinstance(print_options, dict):
        print_options = {}
    value = (
        job.get('orientation')
        or print_options.get('orientation')
        or options.get('orientation')
        or 'auto'
    )
    value = str(value or 'auto').strip().lower()
    return value if value in ('auto', 'portrait', 'landscape') else 'auto'


def _photo_with_auto_orientation(self, job, paths, work_dir):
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
    requested = _requested_orientation(job, options)
    margin = _mm(10)
    gap = _mm(4)
    pages = []

    for offset in range(0, len(paths), capacity):
        batch = paths[offset:offset + capacity]
        prepared = []
        for local_index, path in enumerate(batch):
            global_index = offset + local_index
            image = _source_image(path, work_dir, global_index)
            image = _rotate_quarter(
                image,
                _transform_for_index(options, global_index).get('rotation', 0),
            )
            prepared.append(image)

        # A single photo follows its EXIF-corrected, user-rotated aspect ratio.
        # Multi-photo grids keep the existing portrait composition unless the
        # request explicitly asks for landscape, avoiding unexpected grid flips.
        if capacity == 1 and prepared:
            if requested == 'auto':
                page_orientation = (
                    'landscape' if prepared[0].width > prepared[0].height else 'portrait'
                )
            else:
                page_orientation = requested
        else:
            page_orientation = 'landscape' if requested == 'landscape' else 'portrait'

        canvas = _a4_canvas(page_orientation)
        usable_w = canvas.width - margin * 2 - gap * (cols - 1)
        usable_h = canvas.height - margin * 2 - gap * (rows - 1)
        cell_w = usable_w // cols
        cell_h = usable_h // rows
        for local_index, image in enumerate(prepared):
            row = local_index // cols
            col = local_index % cols
            left = margin + col * (cell_w + gap)
            top = margin + row * (cell_h + gap)
            _fit_paste(
                canvas,
                image,
                (left, top, left + cell_w, top + cell_h),
                True,
            )
        pages.append(canvas)

    return _save_pages(pages, os.path.join(work_dir, 'photo-layout.pdf'))


def apply_photo_auto_orientation():
    global _applied
    if _applied:
        return
    SpecialtyProcessor._photo = _photo_with_auto_orientation
    _applied = True

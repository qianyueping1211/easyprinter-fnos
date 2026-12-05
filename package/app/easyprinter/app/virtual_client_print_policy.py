"""Small fnOS policy adapter for Virtual Client V2 print jobs.

The existing Windows Virtual Client protocol sends a rendered PDF/XPS payload,
but it does not send an independent paper-size option. The rendered payload
already contains its physical media box. Therefore fnOS must not force A4 when
submitting a virtual-client job to CUPS, otherwise A3/Letter/custom-page jobs
can be scaled or clipped.
"""

from functools import wraps


_VIRTUAL_SOURCE_MEDIA = '__SOURCE_MEDIA__'


def apply_virtual_client_print_policy(base_app):
    engine = getattr(base_app, 'print_engine', None)
    if engine is None or getattr(engine, '_virtual_client_media_policy_applied', False):
        return engine

    original_submit_job = engine.submit_job

    @wraps(original_submit_job)
    def submit_job_with_virtual_media(*args, **kwargs):
        if str(kwargs.get('submitted_by') or '').lower() == 'virtual_client':
            # cups_manager falls back to A4 when paper_size is empty. Use a
            # truthy value that is intentionally outside PAPER_SIZES instead;
            # this makes cups_manager omit the media= option and preserve the
            # rendered PDF/XPS media box.
            if str(kwargs.get('paper_size') or '').upper() == 'A4':
                kwargs['paper_size'] = _VIRTUAL_SOURCE_MEDIA
        return original_submit_job(*args, **kwargs)

    engine.submit_job = submit_job_with_virtual_media
    engine._virtual_client_media_policy_applied = True
    return engine

import logging
import os
import re
import subprocess

logger = logging.getLogger(__name__)


def validate_pdf(path):
    if not path or not os.path.isfile(path):
        return False, 0, 'OUTPUT_INVALID'
    try:
        if os.path.getsize(path) < 64:
            return False, 0, 'OUTPUT_INVALID'
        with open(path, 'rb') as handle:
            if handle.read(5) != b'%PDF-':
                return False, 0, 'OUTPUT_INVALID'
        try:
            from pypdf import PdfReader
            reader = PdfReader(path)
            pages = len(reader.pages)
        except Exception as exc:
            # The image/container runtime normally has pypdf. Keep a small
            # poppler fallback for minimal development environments.
            try:
                probe = subprocess.run(['pdfinfo', path], capture_output=True, text=True, timeout=10)
                match = re.search(r'^Pages:\s+(\d+)', probe.stdout or '', re.MULTILINE)
                pages = int(match.group(1)) if match else 0
            except Exception:
                try:
                    with open(path, 'rb') as handle:
                        payload = handle.read()
                    pages = len(re.findall(rb'/Type\s*/Page\b', payload))
                    if b'%%EOF' not in payload:
                        pages = 0
                except Exception:
                    logger.warning('PDF parser validation failed: %s', exc)
                    return False, 0, 'OUTPUT_INVALID'
        return (pages > 0), pages, None if pages > 0 else 'OUTPUT_INVALID'
    except OSError:
        return False, 0, 'OUTPUT_INVALID'

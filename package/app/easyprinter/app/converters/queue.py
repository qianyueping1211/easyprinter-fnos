import os
import threading


class ConversionQueue:
    """Small process-level gate for WPS, which is not a high-concurrency server."""
    def __init__(self, maximum=None):
        try:
            maximum = int(maximum or os.environ.get('WPS_MAX_CONCURRENT', '1'))
        except (TypeError, ValueError):
            maximum = 1
        self.maximum = max(1, min(maximum, 4))
        self._semaphore = threading.BoundedSemaphore(self.maximum)

    def __enter__(self):
        self._semaphore.acquire()
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self._semaphore.release()

"""Process-safe serialization for every EasyPrinter apt/dpkg driver operation."""
import fcntl
import os
import time
from contextlib import contextmanager

LOCK_PATH = os.environ.get('EASYPRINTER_DRIVER_INSTALL_LOCK', '/data/drivers/.install.lock')

class DriverInstallBusy(RuntimeError):
    pass

@contextmanager
def driver_install_lock(timeout=300, poll_interval=0.1):
    path = LOCK_PATH
    os.makedirs(os.path.dirname(path) or '.', exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    deadline = time.monotonic() + max(0.0, float(timeout))
    locked = False
    try:
        while not locked:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise DriverInstallBusy('Another driver/package installation is in progress')
                time.sleep(max(0.02, float(poll_interval)))
        yield
    finally:
        if locked:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        os.close(fd)

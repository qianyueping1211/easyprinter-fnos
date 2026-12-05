"""Terminate only EasyPrinter-owned apt/dpkg descendants during driver reset."""

import os
import signal
import subprocess

import driver_packages

_PATCHED = False


def _spawn_apt_in_own_group(self, command):
    """Start apt as a new session leader so its dpkg children share an isolated group."""
    process = subprocess.Popen(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
        start_new_session=True,
    )
    with self._lock:
        self._active_process = process
    return process


def _terminate_owned_group(process, term_timeout=8):
    """Stop only the process group created by _spawn_apt_in_own_group()."""
    if not process or process.poll() is not None:
        return False
    pid = int(getattr(process, 'pid', 0) or 0)
    if pid <= 1:
        return False
    try:
        pgid = os.getpgid(pid)
    except (ProcessLookupError, OSError):
        return False

    # start_new_session=True makes the apt process its own process-group leader.
    # Refuse to signal any group unless this invariant still holds; this is the
    # guard that prevents accidentally targeting the web process or another
    # system package-management transaction.
    if pgid != pid:
        return False

    try:
        os.killpg(pgid, signal.SIGTERM)
    except ProcessLookupError:
        return True
    process.wait(timeout=term_timeout)
    return True


def _force_reset_owned_group(self):
    self._log('⚠ 正在取消 EasyPrinter 当前驱动安装...')
    self._cancel_event.set()
    with self._lock:
        process = self._active_process

    if process and process.poll() is None:
        try:
            if not _terminate_owned_group(process, term_timeout=8):
                # Safety fallback: if the expected process-group invariant is
                # missing, terminate only the tracked apt parent, never by name.
                process.terminate()
                process.wait(timeout=8)
        except subprocess.TimeoutExpired:
            pid = int(getattr(process, 'pid', 0) or 0)
            try:
                pgid = os.getpgid(pid) if pid > 1 else -1
                if pgid == pid:
                    os.killpg(pgid, signal.SIGKILL)
                elif process.poll() is None:
                    process.kill()
            except (ProcessLookupError, OSError):
                pass
        except (ProcessLookupError, OSError):
            pass
        return True, 'EasyPrinter installation process group cancellation requested'

    if not self._installing:
        self._finish()
    return True, 'No EasyPrinter apt/dpkg subprocess is running'


def apply_driver_package_reset_hardening():
    global _PATCHED
    if _PATCHED:
        return
    driver_packages.DriverPackageManager._spawn_apt = _spawn_apt_in_own_group
    driver_packages.DriverPackageManager.force_reset = _force_reset_owned_group
    _PATCHED = True

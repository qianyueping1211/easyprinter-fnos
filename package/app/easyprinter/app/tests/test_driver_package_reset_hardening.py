import os
import signal
import sys
import threading
import unittest
from unittest import mock

APP_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

import driver_packages
import fnos_driver_package_reset_hardening as reset_hardening


class FakeProcess:
    def __init__(self, pid=43210, running=True, timeout=False):
        self.pid = pid
        self._running = running
        self._timeout = timeout
        self.terminated = False
        self.killed = False

    def poll(self):
        return None if self._running else 0

    def wait(self, timeout=None):
        if self._timeout:
            import subprocess
            raise subprocess.TimeoutExpired('apt-get', timeout)
        self._running = False
        return 0

    def terminate(self):
        self.terminated = True
        self._running = False

    def kill(self):
        self.killed = True
        self._running = False


class DriverPackageResetHardeningTests(unittest.TestCase):
    def test_spawn_apt_uses_new_session(self):
        manager = object.__new__(driver_packages.DriverPackageManager)
        manager._lock = threading.RLock()
        manager._active_process = None
        fake = FakeProcess()
        with mock.patch.object(reset_hardening.subprocess, 'Popen', return_value=fake) as popen:
            result = reset_hardening._spawn_apt_in_own_group(manager, ['apt-get', 'update'])
        self.assertIs(result, fake)
        self.assertIs(manager._active_process, fake)
        self.assertTrue(popen.call_args.kwargs.get('start_new_session'))

    def test_terminate_owned_group_only_when_pgid_matches_pid(self):
        process = FakeProcess(pid=43210)
        with mock.patch.object(reset_hardening.os, 'getpgid', return_value=43210), \
             mock.patch.object(reset_hardening.os, 'killpg') as killpg:
            self.assertTrue(reset_hardening._terminate_owned_group(process))
        killpg.assert_called_once_with(43210, signal.SIGTERM)

        other = FakeProcess(pid=54321)
        with mock.patch.object(reset_hardening.os, 'getpgid', return_value=999), \
             mock.patch.object(reset_hardening.os, 'killpg') as killpg:
            self.assertFalse(reset_hardening._terminate_owned_group(other))
        killpg.assert_not_called()

    def test_force_reset_never_targets_unrelated_process_group(self):
        manager = object.__new__(driver_packages.DriverPackageManager)
        manager._lock = threading.RLock()
        manager._install_log = []
        manager._cancel_event = threading.Event()
        manager._installing = True
        manager._active_process = FakeProcess(pid=22222)
        manager._log = lambda message: manager._install_log.append(message)
        manager._finish = lambda: None

        # The tracked process is unexpectedly not its own group leader. The
        # safety fallback must terminate only that tracked parent, not killpg.
        with mock.patch.object(reset_hardening.os, 'getpgid', return_value=11111), \
             mock.patch.object(reset_hardening.os, 'killpg') as killpg:
            ok, message = reset_hardening._force_reset_owned_group(manager)
        self.assertTrue(ok)
        self.assertIn('cancellation requested', message)
        killpg.assert_not_called()
        self.assertTrue(manager._active_process.terminated)
        self.assertTrue(manager._cancel_event.is_set())


if __name__ == '__main__':
    unittest.main(verbosity=2)

import importlib.util
import os
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

APP_DIR = Path(__file__).resolve().parents[1]
RELIABILITY_PATH = APP_DIR / 'fnos_startup_reliability.py'
AIRPRINT_PATH = APP_DIR / 'airprint.py'


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


if 'flask' not in sys.modules:
    flask_stub = types.ModuleType('flask')
    flask_stub.jsonify = lambda value: value
    flask_stub.request = types.SimpleNamespace(path='/')
    sys.modules['flask'] = flask_stub

reliability = _load('ep_airprint_retry_readiness_reliability', RELIABILITY_PATH)
airprint_module = _load('ep_airprint_retry_readiness_airprint', AIRPRINT_PATH)


class FakeCupsMgr:
    def __init__(self, ready, printers):
        self.ready = ready
        self.printers = list(printers)

    def is_cups_ready(self):
        return self.ready

    def get_printers(self):
        return list(self.printers)


class ImmediateThread:
    def __init__(self, target=None, args=(), kwargs=None, **_ignored):
        self.target = target
        self.args = args
        self.kwargs = kwargs or {}

    def start(self):
        if self.target:
            self.target(*self.args, **self.kwargs)


class LivePublishProcess:
    def __init__(self):
        self.pid = 70001

    def wait(self, timeout=None):
        raise subprocess.TimeoutExpired('avahi-publish-service', timeout or 3)

    def poll(self):
        return None

    def terminate(self):
        pass


class AirPrintRetryReadinessTests(unittest.TestCase):
    def test_publish_waits_through_transient_cups_unready(self):
        with tempfile.TemporaryDirectory() as tmp:
            reliability.PORT_PATH = Path(tmp) / 'cups-port'
            reliability.PORT_PATH.write_text('10631\n', encoding='utf-8')
            os.environ['CUPS_PORT'] = '10631'

            printers = [{
                'name': 'PrinterA',
                'display_name': 'Printer A',
                'location': 'Office',
                'state_code': 3,
            }]
            manager = airprint_module.AirPrintManager()
            manager._ensure_printer_ready = lambda _name: None
            manager._get_local_ip = lambda: '192.0.2.10'
            cups_mgr = FakeCupsMgr(False, printers)
            base = types.SimpleNamespace(
                cups_mgr=cups_mgr,
                airprint_mgr=manager,
            )
            reliability._patch_airprint_port(base)

            waits = {'count': 0}
            commands = []
            stable = LivePublishProcess()

            def recover_after_third_wait(_delay):
                waits['count'] += 1
                if waits['count'] == 3:
                    cups_mgr.ready = True

            def fake_popen(cmd, **_kwargs):
                commands.append(list(cmd))
                return stable

            class RetryThread(ImmediateThread):
                def start(self):
                    if getattr(self.target, '__name__', '') == '_monitor_publisher':
                        return
                    super().start()

            with mock.patch.object(reliability.threading, 'Thread', RetryThread), \
                 mock.patch.object(reliability.time, 'sleep', side_effect=recover_after_third_wait), \
                 mock.patch.object(reliability.subprocess, 'Popen', side_effect=fake_popen):
                manager.publish_printer('PrinterA', 'Printer A', 'Office')

            self.assertEqual(waits['count'], 3)
            self.assertEqual(len(commands), 1)
            self.assertEqual(commands[0][:5], [
                'avahi-publish-service', '-s', 'Printer A', '_ipp._tcp', '10631'
            ])
            self.assertIs(manager._processes.get('PrinterA'), stable)


if __name__ == '__main__':
    unittest.main()

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

APP_DIR = Path(os.environ.get('EASYPRINTER_TEST_APP_DIR') or Path(__file__).resolve().parents[1])
FAST_PATH = APP_DIR / 'fast_entrypoint.py'
RELIABILITY_PATH = APP_DIR / 'fnos_startup_reliability.py'
AIRPRINT_PATH = APP_DIR / 'airprint.py'
DOCKER_DIR = APP_DIR.parent
DOCKERFILE_PATH = DOCKER_DIR / 'Dockerfile'
COMPOSE_PATH = DOCKER_DIR / 'docker-compose.yaml'


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# CI may not install Flask for this narrow unit test; the module only needs
# importable names because route registration itself is not exercised here.
if 'flask' not in sys.modules:
    flask_stub = types.ModuleType('flask')
    flask_stub.jsonify = lambda value: value
    flask_stub.request = types.SimpleNamespace(path='/')
    sys.modules['flask'] = flask_stub

fast = _load('ep_fast_entrypoint_test', FAST_PATH)
reliability = _load('ep_startup_reliability_test', RELIABILITY_PATH)
airprint_module = _load('ep_airprint_test', AIRPRINT_PATH)
ORIGINAL_FONT_SIGNATURE = fast.FONT_SIGNATURE


class Result:
    def __init__(self, returncode=0):
        self.returncode = returncode
        self.stdout = ''


class FakeCupsMgr:
    def __init__(self, ready=False, printers=None):
        self.ready = ready
        self.printers = printers or []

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


class OldPublishProcess:
    def __init__(self):
        self.pid = 43210
        self.terminated = False
        self.killed = False

    def terminate(self):
        self.terminated = True

    def kill(self):
        self.killed = True

    def wait(self, timeout=None):
        return 0


class LivePublishProcess:
    def __init__(self):
        self.pid = 54321
        self.terminated = False
        self.killed = False

    def terminate(self):
        self.terminated = True

    def kill(self):
        self.killed = True

    def wait(self, timeout=None):
        raise subprocess.TimeoutExpired('avahi-publish-service', timeout or 3)

    def poll(self):
        return None


class EarlyExitPublishProcess:
    def __init__(self, pid=65430):
        self.pid = pid

    def wait(self, timeout=None):
        return 1

    def poll(self):
        return 1


class CrashAfterPublishProcess:
    def __init__(self):
        self.pid = 65431

    def wait(self, timeout=None):
        if timeout is not None:
            raise subprocess.TimeoutExpired('avahi-publish-service', timeout)
        return -9

    def poll(self):
        return -9


class StartupReliabilityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        fast.RUNTIME_DIR = root / 'runtime'
        fast.STATUS_PATH = fast.RUNTIME_DIR / 'startup-status.json'
        fast.PORT_PATH = fast.RUNTIME_DIR / 'cups-port'
        fast.REPAIR_REQUEST = fast.RUNTIME_DIR / 'cups-repair.request'
        fast.FONT_SIGNATURE = root / 'container-cache' / 'font-cache.signature'
        reliability.RUNTIME_DIR = root / 'runtime'
        reliability.STATUS_PATH = reliability.RUNTIME_DIR / 'startup-status.json'
        reliability.PORT_PATH = reliability.RUNTIME_DIR / 'cups-port'
        reliability.REPAIR_REQUEST = reliability.RUNTIME_DIR / 'cups-repair.request'
        fast._stop_event.clear()
        os.environ['CUPS_PORT'] = '631'

    def tearDown(self):
        self.tmp.cleanup()

    def _real_airprint_base(self, printers):
        manager = airprint_module.AirPrintManager()
        manager._ensure_printer_ready = lambda _name: None
        manager._get_local_ip = lambda: '192.0.2.10'
        base = types.SimpleNamespace(
            cups_mgr=FakeCupsMgr(True, printers),
            airprint_mgr=manager,
        )
        reliability._patch_airprint_port(base)
        return base, manager

    def test_01_631_free_uses_631(self):
        with mock.patch.object(fast, '_port_is_free', side_effect=lambda p: p == 631):
            self.assertEqual(fast._select_cups_port(), 631)

    def test_02_631_busy_uses_8631(self):
        with mock.patch.object(fast, '_port_is_free', side_effect=lambda p: p == 8631):
            self.assertEqual(fast._select_cups_port(), 8631)

    def test_03_631_and_8631_busy_uses_10631(self):
        with mock.patch.object(fast, '_port_is_free', side_effect=lambda p: p == 10631):
            self.assertEqual(fast._select_cups_port(), 10631)

    def test_04_all_ports_busy_is_degraded_without_fallback_to_631(self):
        with mock.patch.object(fast, '_configure_apt_sources'), \
             mock.patch.object(fast, '_fix_usb_permissions'), \
             mock.patch.object(fast, '_refresh_font_cache_if_needed'), \
             mock.patch.object(fast, '_ensure_dbus'), \
             mock.patch.object(fast, '_ensure_avahi', return_value=True), \
             mock.patch.object(fast, '_ensure_ipp_usb', return_value=True), \
             mock.patch.object(fast, '_select_and_start_cups', side_effect=fast.NoCupsPortAvailable('busy')), \
             mock.patch.object(fast._stop_event, 'wait', return_value=True):
            fast._initialize_print_stack()
        status = json.loads(fast.STATUS_PATH.read_text(encoding='utf-8'))
        self.assertEqual(status['phase'], 'degraded')
        self.assertTrue(status['web_ready'])
        self.assertFalse(status['cups_ready'])
        self.assertEqual(status['cups_port'], 0)
        self.assertFalse(fast.PORT_PATH.exists())

    def test_05_port_stolen_between_selection_and_bind_retries_next(self):
        selected = iter([631, 8631])
        started = []

        def start(port, stop_existing=False):
            started.append(port)
            if port == 631:
                raise RuntimeError('bind failed')
            return True

        with mock.patch.object(fast, '_stop_container_cups'), \
             mock.patch.object(fast, '_select_cups_port', side_effect=lambda exclude=(): next(selected)), \
             mock.patch.object(fast, '_start_cups', side_effect=start), \
             mock.patch.object(fast, '_port_is_free', side_effect=lambda p: p != 631):
            port = fast._select_and_start_cups()
        self.assertEqual(port, 8631)
        self.assertEqual(started, [631, 8631])
        self.assertEqual(fast.PORT_PATH.read_text().strip(), '8631')

    def test_06_repair_reselects_when_old_fallback_becomes_busy(self):
        fast.PORT_PATH.parent.mkdir(parents=True, exist_ok=True)
        fast.PORT_PATH.write_text('8631\n', encoding='utf-8')
        free = {631: False, 8631: False, 10631: True, 16310: True}
        with mock.patch.object(fast, '_stop_container_cups'), \
             mock.patch.object(fast, '_port_is_free', side_effect=lambda p: free[p]), \
             mock.patch.object(fast, '_start_cups', return_value=True):
            port = fast._select_and_start_cups()
        self.assertEqual(port, 10631)
        self.assertEqual(fast.PORT_PATH.read_text().strip(), '10631')

    def test_07_real_airprint_force_republish_after_port_change(self):
        reliability.PORT_PATH.parent.mkdir(parents=True, exist_ok=True)
        reliability.PORT_PATH.write_text('10631\n', encoding='utf-8')

        printers = [{
            'name': 'PrinterA',
            'display_name': 'Printer A',
            'location': 'Office',
            'state_code': 3,
        }]
        base, manager = self._real_airprint_base(printers)
        old_proc = OldPublishProcess()
        new_proc = LivePublishProcess()
        manager._processes['PrinterA'] = old_proc
        published_commands = []

        def fake_popen(cmd, **_kwargs):
            published_commands.append(list(cmd))
            return new_proc

        class SkipMonitorThread(ImmediateThread):
            def start(self):
                if getattr(self.target, '__name__', '') == '_monitor_publisher':
                    return
                super().start()

        with mock.patch.object(reliability.threading, 'Thread', SkipMonitorThread), \
             mock.patch.object(reliability.subprocess, 'Popen', side_effect=fake_popen), \
             mock.patch.object(airprint_module.os, 'getpgid', side_effect=OSError('no process group')):
            new_port = reliability._sync_airprint_for_port_change(base, 8631)

        self.assertEqual(new_port, 10631)
        self.assertTrue(old_proc.terminated, 'old 8631 advertisement must be terminated')
        self.assertIs(manager._processes.get('PrinterA'), new_proc)
        self.assertEqual(len(published_commands), 1)
        cmd = published_commands[0]
        self.assertEqual(cmd[:5], [
            'avahi-publish-service', '-s', 'Printer A', '_ipp._tcp', '10631'
        ])
        self.assertIn('adminurl=http://easyprinter.local:10631/', cmd)

    def test_08_tcp_connectable_but_http_error_is_not_healthy(self):
        with mock.patch.object(reliability, '_cups_port', return_value=631), \
             mock.patch.object(reliability, '_process_running', return_value=True), \
             mock.patch.object(reliability.os.path, 'exists', return_value=True), \
             mock.patch.object(reliability.subprocess, 'run', return_value=Result(22)) as run:
            self.assertFalse(reliability._strict_cups_ready())
            self.assertFalse(reliability._http_ready(631))
        curl_cmd = run.call_args_list[-1].args[0]
        self.assertIn('-fsS', curl_cmd)
        self.assertIn('http://127.0.0.1:631/', curl_cmd)

    def test_09_api_health_remains_503_until_cups_ready(self):
        base = types.SimpleNamespace(cups_mgr=FakeCupsMgr(False))
        self.assertEqual(reliability.health_gate_status(base, 200), 503)
        base.cups_mgr.ready = True
        self.assertEqual(reliability.health_gate_status(base, 200), 200)

    def test_10_fresh_container_runs_font_cache_even_for_same_fonts(self):
        self.assertTrue(str(fast.FONT_SIGNATURE).startswith(self.tmp.name))
        self.assertEqual(str(ORIGINAL_FONT_SIGNATURE), '/var/cache/easyprinter/font-cache.signature')
        with mock.patch.object(fast, '_font_tree_signature', return_value='same-fonts'), \
             mock.patch.object(fast.shutil, 'which', return_value='/usr/bin/fc-cache'), \
             mock.patch.object(fast.subprocess, 'run', return_value=Result(0)) as run:
            self.assertTrue(fast._refresh_font_cache_if_needed())
        self.assertTrue(fast.FONT_SIGNATURE.exists())
        self.assertEqual(run.call_args.args[0], ['fc-cache', '-f'])

    def test_11_fc_cache_failure_does_not_write_signature(self):
        with mock.patch.object(fast, '_font_tree_signature', return_value='fonts-v2'), \
             mock.patch.object(fast.shutil, 'which', return_value='/usr/bin/fc-cache'), \
             mock.patch.object(fast.subprocess, 'run', return_value=Result(1)):
            self.assertFalse(fast._refresh_font_cache_if_needed())
        self.assertFalse(fast.FONT_SIGNATURE.exists())

    def test_12_cups_crash_overrides_stored_ready_status_to_degraded(self):
        reliability.STATUS_PATH.parent.mkdir(parents=True, exist_ok=True)
        reliability.STATUS_PATH.write_text(json.dumps({
            'phase': 'ready', 'message': '打印服务已就绪',
            'cups_port': 631, 'preferred_cups_port': 631,
        }), encoding='utf-8')
        reliability.PORT_PATH.write_text('631\n', encoding='utf-8')
        base = types.SimpleNamespace(cups_mgr=FakeCupsMgr(False))
        with mock.patch.object(reliability, '_process_running', return_value=False):
            payload = reliability._status_payload(base)
        self.assertEqual(payload['phase'], 'degraded')
        self.assertFalse(payload['cups_ready'])
        self.assertIn('健康检查失败', payload['message'])

    def test_13_cli_is_pinned_to_easyprinter_unix_socket(self):
        class Proc:
            def wait(self): return 0
            def poll(self): return 0
            def terminate(self): pass

        with mock.patch.object(fast, '_ensure_dirs'), \
             mock.patch.object(fast, '_clear_runtime_port'), \
             mock.patch.object(fast, '_write_status'), \
             mock.patch.object(fast.subprocess, 'Popen', return_value=Proc()), \
             mock.patch.object(fast.threading, 'Thread') as thread_cls, \
             mock.patch.object(fast.signal, 'signal'):
            thread_cls.return_value.start.return_value = None
            fast.main()
        self.assertEqual(os.environ['CUPS_SERVER'], fast.CUPS_SOCKET)

    def test_14_dockerfile_and_compose_share_fast_startup_health_contract(self):
        dockerfile = DOCKERFILE_PATH.read_text(encoding='utf-8')
        compose = COMPOSE_PATH.read_text(encoding='utf-8')

        self.assertIn(
            'ENTRYPOINT ["python3", "-u", "/app/fast_entrypoint.py"]',
            dockerfile,
        )
        self.assertIn(
            'entrypoint: ["python3", "-u", "/app/fast_entrypoint.py"]',
            compose,
        )
        self.assertIn('/data/runtime/cups-port', dockerfile)
        self.assertIn('/data/runtime/cups-port', compose)
        self.assertIn('curl -fsS --max-time 3 http://127.0.0.1:6310/api/health', dockerfile)
        self.assertIn('curl -fsS --max-time 3 http://127.0.0.1:6310/api/health', compose)
        self.assertIn('curl -fsS --max-time 3 "http://127.0.0.1:${PORT}/"', dockerfile)
        self.assertIn('curl -fsS --max-time 3 http://127.0.0.1:$${PORT}/', compose)
        self.assertNotIn('http://127.0.0.1:631/', dockerfile)
        self.assertNotIn('http://127.0.0.1:631/', compose)
        self.assertNotIn('ENTRYPOINT ["/entrypoint.sh"]', dockerfile)

    def test_15_runtime_enable_overrides_startup_disabled_snapshot_on_repair(self):
        reliability.PORT_PATH.parent.mkdir(parents=True, exist_ok=True)
        reliability.PORT_PATH.write_text('10631\n', encoding='utf-8')
        printers = [{
            'name': 'PrinterA',
            'display_name': 'Printer A',
            'location': 'Office',
            'state_code': 3,
        }]
        base, manager = self._real_airprint_base(printers)
        manager.set_enabled(False)
        self.assertFalse(manager.is_enabled())
        manager.set_enabled(True)
        self.assertTrue(manager.is_enabled())
        old_proc = OldPublishProcess()
        new_proc = LivePublishProcess()
        manager._processes['PrinterA'] = old_proc
        published_commands = []

        def fake_popen(cmd, **_kwargs):
            published_commands.append(list(cmd))
            return new_proc

        class SkipMonitorThread(ImmediateThread):
            def start(self):
                if getattr(self.target, '__name__', '') == '_monitor_publisher':
                    return
                super().start()

        with mock.patch.object(reliability.threading, 'Thread', SkipMonitorThread), \
             mock.patch.object(reliability.subprocess, 'Popen', side_effect=fake_popen), \
             mock.patch.object(airprint_module.os, 'getpgid', side_effect=OSError('no process group')):
            new_port = reliability._sync_airprint_for_port_change(base, 8631)

        self.assertEqual(new_port, 10631)
        self.assertTrue(old_proc.terminated)
        self.assertIs(manager._processes.get('PrinterA'), new_proc)
        self.assertEqual(published_commands[0][4], '10631')

    def test_16_empty_printer_snapshot_still_withdraws_old_advertisements(self):
        reliability.PORT_PATH.parent.mkdir(parents=True, exist_ok=True)
        reliability.PORT_PATH.write_text('10631\n', encoding='utf-8')
        base, manager = self._real_airprint_base([])
        old_proc = OldPublishProcess()
        manager._processes['PrinterA'] = old_proc

        with mock.patch.object(airprint_module.os, 'getpgid', side_effect=OSError('no process group')), \
             mock.patch.object(reliability.subprocess, 'Popen') as popen:
            new_port = reliability._sync_airprint_for_port_change(base, 8631)

        self.assertEqual(new_port, 10631)
        self.assertTrue(old_proc.terminated)
        self.assertEqual(manager._processes, {})
        popen.assert_not_called()

    def test_17_cups_port_loss_withdraws_all_airprint_advertisements(self):
        os.environ['CUPS_PORT'] = '0'
        base, manager = self._real_airprint_base([{'name': 'PrinterA', 'state_code': 3}])
        old_proc = OldPublishProcess()
        manager._processes['PrinterA'] = old_proc

        with mock.patch.object(airprint_module.os, 'getpgid', side_effect=OSError('no process group')):
            new_port = reliability._sync_airprint_for_port_change(base, 8631)

        self.assertEqual(new_port, 0)
        self.assertTrue(old_proc.terminated)
        self.assertEqual(manager._processes, {})

    def test_18_first_recovery_uses_live_airprint_state(self):
        os.environ['CUPS_PORT'] = '0'
        printers = [{
            'name': 'PrinterA',
            'display_name': 'Printer A',
            'location': 'Office',
            'state_code': 3,
        }]
        base, manager = self._real_airprint_base(printers)
        base.cups_mgr.ready = False
        base.models = types.SimpleNamespace(init_db=lambda: None)
        base.get_app_config = lambda: {'airprint_enabled': False}
        base.driver_installer = types.SimpleNamespace(
            restore_persistent_drivers=lambda: {'ppd': 0}
        )

        runtime_cfg_seen = []

        def start_background(initial_printers, runtime_cfg):
            runtime_cfg_seen.append(dict(runtime_cfg))
            if runtime_cfg.get('airprint_enabled', True) and initial_printers:
                manager.sync_printers(initial_printers)

        base._start_background_services = start_background
        published_commands = []
        new_proc = LivePublishProcess()
        recovered = {'done': False}

        def recover_on_wait(_delay):
            if recovered['done']:
                return
            self.assertFalse(manager.is_enabled())
            manager.set_enabled(True)
            reliability.PORT_PATH.parent.mkdir(parents=True, exist_ok=True)
            reliability.PORT_PATH.write_text('10631\n', encoding='utf-8')
            base.cups_mgr.ready = True
            recovered['done'] = True

        def fake_popen(cmd, **_kwargs):
            published_commands.append(list(cmd))
            return new_proc

        class SkipMonitorThread(ImmediateThread):
            def start(self):
                if getattr(self.target, '__name__', '') == '_monitor_publisher':
                    return
                super().start()

        with mock.patch.object(reliability.threading, 'Thread', SkipMonitorThread), \
             mock.patch.object(reliability.time, 'sleep', side_effect=recover_on_wait), \
             mock.patch.object(reliability, '_watch_cups_port', return_value=None), \
             mock.patch.object(reliability.subprocess, 'Popen', side_effect=fake_popen):
            reliability._start_fast_application_services(base)

        self.assertTrue(recovered['done'])
        self.assertTrue(manager.is_enabled())
        self.assertEqual(len(runtime_cfg_seen), 1)
        self.assertTrue(runtime_cfg_seen[0]['airprint_enabled'])
        self.assertIs(manager._processes.get('PrinterA'), new_proc)
        self.assertEqual(len(published_commands), 1)
        cmd = published_commands[0]
        self.assertEqual(cmd[:5], [
            'avahi-publish-service', '-s', 'Printer A', '_ipp._tcp', '10631'
        ])
        self.assertIn('adminurl=http://easyprinter.local:10631/', cmd)

    def test_19_unexpected_cups_failure_clears_runtime_port(self):
        def select_and_start():
            fast._set_runtime_port(10631)
            return 10631

        with mock.patch.object(fast, '_configure_apt_sources'), \
             mock.patch.object(fast, '_fix_usb_permissions'), \
             mock.patch.object(fast, '_refresh_font_cache_if_needed'), \
             mock.patch.object(fast, '_ensure_dbus'), \
             mock.patch.object(fast, '_ensure_avahi', return_value=True), \
             mock.patch.object(fast, '_ensure_ipp_usb', return_value=False), \
             mock.patch.object(fast, '_select_and_start_cups', side_effect=select_and_start), \
             mock.patch.object(fast, '_repair_requested', return_value=False), \
             mock.patch.object(fast, '_cups_http_ready', return_value=False), \
             mock.patch.object(fast._stop_event, 'wait', side_effect=[False, True]):
            fast._initialize_print_stack()

        status = json.loads(fast.STATUS_PATH.read_text(encoding='utf-8'))
        self.assertEqual(status['phase'], 'degraded')
        self.assertFalse(status['cups_ready'])
        self.assertEqual(status['cups_port'], 0)
        self.assertFalse(fast.PORT_PATH.exists())
        self.assertEqual(os.environ['CUPS_PORT'], '0')

    def test_20_airprint_retries_repeated_early_exits_until_stable(self):
        reliability.PORT_PATH.parent.mkdir(parents=True, exist_ok=True)
        reliability.PORT_PATH.write_text('10631\n', encoding='utf-8')
        printers = [{
            'name': 'PrinterA',
            'display_name': 'Printer A',
            'location': 'Office',
            'state_code': 3,
        }]
        _base, manager = self._real_airprint_base(printers)
        early1 = EarlyExitPublishProcess(65430)
        early2 = EarlyExitPublishProcess(65432)
        stable = LivePublishProcess()
        commands = []

        def fake_popen(cmd, **_kwargs):
            commands.append(list(cmd))
            if len(commands) == 1:
                return early1
            if len(commands) == 2:
                return early2
            return stable

        class RetryThread(ImmediateThread):
            def start(self):
                if getattr(self.target, '__name__', '') == '_monitor_publisher':
                    return
                super().start()

        with mock.patch.object(reliability.threading, 'Thread', RetryThread), \
             mock.patch.object(reliability.time, 'sleep', return_value=None), \
             mock.patch.object(reliability.subprocess, 'Popen', side_effect=fake_popen):
            manager.publish_printer('PrinterA', 'Printer A', 'Office')

        self.assertEqual(len(commands), 3)
        self.assertTrue(all(cmd[4] == '10631' for cmd in commands))
        self.assertIs(manager._processes.get('PrinterA'), stable)

    def test_21_airprint_tracked_publisher_crash_retries(self):
        reliability.PORT_PATH.parent.mkdir(parents=True, exist_ok=True)
        reliability.PORT_PATH.write_text('10631\n', encoding='utf-8')
        printers = [{
            'name': 'PrinterA',
            'display_name': 'Printer A',
            'location': 'Office',
            'state_code': 3,
        }]
        _base, manager = self._real_airprint_base(printers)
        crashed = CrashAfterPublishProcess()
        stable = LivePublishProcess()
        commands = []
        monitor_runs = {'count': 0}

        def fake_popen(cmd, **_kwargs):
            commands.append(list(cmd))
            return crashed if len(commands) == 1 else stable

        class CrashRecoveryThread(ImmediateThread):
            def start(self):
                if getattr(self.target, '__name__', '') == '_monitor_publisher':
                    monitor_runs['count'] += 1
                    if monitor_runs['count'] > 1:
                        return
                super().start()

        with mock.patch.object(reliability.threading, 'Thread', CrashRecoveryThread), \
             mock.patch.object(reliability.time, 'sleep', return_value=None), \
             mock.patch.object(reliability.subprocess, 'Popen', side_effect=fake_popen):
            manager.publish_printer('PrinterA', 'Printer A', 'Office')

        self.assertEqual(len(commands), 2)
        self.assertEqual(monitor_runs['count'], 2)
        self.assertIs(manager._processes.get('PrinterA'), stable)
        self.assertIsNot(manager._processes.get('PrinterA'), crashed)


if __name__ == '__main__':
    unittest.main()

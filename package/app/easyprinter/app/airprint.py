import subprocess
import os
import time
import logging
import threading
import uuid
import signal

logger = logging.getLogger(__name__)

AIRPRINT_SERVICE_TYPE = '_ipp._tcp'


class AirPrintManager:
    def __init__(self):
        self._processes = {}
        self._lock = threading.Lock()
        self._enabled = True

    def _get_local_ip(self):
        try:
            result = subprocess.run(['hostname', '-I'], capture_output=True, text=True, timeout=5)
            ips = result.stdout.strip().split()
            for ip in ips:
                if not ip.startswith('127.') and ':' not in ip:
                    return ip
        except Exception:
            pass
        try:
            import socket
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.settimeout(2)
            try:
                s.connect(('8.8.8.8', 80))
                ip = s.getsockname()[0]
                return ip
            except Exception:
                pass
            finally:
                s.close()
        except Exception:
            pass
        return '127.0.0.1'

    def _ensure_printer_ready(self, printer_name):
        try:
            subprocess.run(['lpadmin', '-p', printer_name,
                           '-o', 'printer-is-shared=true',
                           '-o', 'auth-info-required=none'],
                          capture_output=True, timeout=10)
            subprocess.run(['cupsaccept', printer_name], capture_output=True, timeout=5)
            subprocess.run(['cupsenable', printer_name], capture_output=True, timeout=5)
            time.sleep(0.5)
        except Exception as e:
            logger.warning(f"ensure_printer_ready error for {printer_name}: {e}")

    def _build_service_record(self, printer_name, display_name, location=''):
        rp = f'printers/{printer_name}'
        txt_records = []
        txt_records.append(('txtvers', '1'))
        txt_records.append(('qtotal', '1'))
        txt_records.append(('rp', rp))
        txt_records.append(('ty', display_name))
        txt_records.append(('product', '(EasyPrinter CUPS)'))
        txt_records.append(('note', 'EasyPrinter shared printer'))
        txt_records.append(('adminurl', 'http://easyprinter.local:631/'))
        txt_records.append(('priority', '0'))
        txt_records.append(('pdl', 'application/pdf,application/postscript,image/jpeg,image/png,image/pwg-raster,image/urf'))
        txt_records.append(('URF', 'W8,CP1,RS600,DM1,OB9'))
        txt_records.append(('UUID', str(uuid.uuid5(uuid.NAMESPACE_URL, f'ipp://easyprinter/{printer_name}'))))
        txt_records.append(('TLS', '0'))
        txt_records.append(('Color', 'T'))
        txt_records.append(('Duplex', 'T'))
        txt_records.append(('kind', 'document,photo'))
        txt_records.append(('paper-max', 'iso_a4_210x297mm'))
        if location:
            txt_records.append(('note', location))
        return txt_records

    def publish_printer(self, printer_name, display_name=None, location='', is_color=True, is_duplex=True):
        if not self._enabled:
            return False

        def _do_publish():
            try:
                self._ensure_printer_ready(printer_name)

                # unpublish_printer acquires the same lock; calling it while
                # holding that lock deadlocks the publish worker and can make
                # the web delete request appear to spin forever.
                self.unpublish_printer(printer_name)

                name = display_name or printer_name
                port = 631
                txt_records = self._build_service_record(printer_name, name, location)
                ip = self._get_local_ip()
                logger.info(f"Publishing AirPrint for '{name}' at {ip}:{port}/printers/{printer_name}")

                cmd = [
                    'avahi-publish-service',
                    '-s', name,
                    AIRPRINT_SERVICE_TYPE,
                    str(port),
                    '_universal._sub._ipp._tcp'
                ]
                for k, v in txt_records:
                    cmd.append(f'{k}={v}')

                proc = subprocess.Popen(
                    cmd,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True
                )

                try:
                    rc = proc.wait(timeout=3)
                    logger.warning(f"avahi-publish for '{name}' exited early rc={rc}")
                    return
                except subprocess.TimeoutExpired:
                    pass

                with self._lock:
                    old = self._processes.pop(printer_name, None)
                    self._processes[printer_name] = proc
                if old:
                    try:
                        old.terminate()
                        try:
                            old.wait(timeout=1)
                        except subprocess.TimeoutExpired:
                            old.kill()
                            old.wait(timeout=1)
                    except Exception:
                        pass
                logger.info(f"AirPrint service published: '{name}' at {ip}:{port}")
            except Exception as e:
                logger.error(f"publish_printer error: {e}")

        threading.Thread(target=_do_publish, daemon=True).start()
        return True

    def unpublish_printer(self, printer_name):
        proc = None
        with self._lock:
            proc = self._processes.pop(printer_name, None)
        if proc:
            try:
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
                except Exception:
                    proc.terminate()
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    try:
                        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                    except Exception:
                        proc.kill()
                    try:
                        proc.wait(timeout=2)
                    except Exception:
                        pass
            except Exception:
                pass
            logger.info(f"AirPrint unpublished for printer: {printer_name}")
            return True
        return False

    def unpublish_all(self):
        with self._lock:
            names = list(self._processes.keys())
        for name in names:
            self.unpublish_printer(name)

    def sync_printers(self, printers_list, force_republish=False):
        """Synchronize AirPrint advertisements with current CUPS queues.

        Normal synchronization preserves already-running advertisements.  When
        the externally published CUPS/IPP port changes, callers must pass
        ``force_republish=True`` so every existing avahi-publish-service process
        is terminated before the queues are published again on the new port.
        """
        if not self._enabled:
            self.unpublish_all()
            return

        with self._lock:
            current_names = set(self._processes.keys())
        new_names = {p['name'] for p in printers_list if p.get('state_code', 3) != 5}

        if force_republish:
            logger.info(
                'Force-republishing AirPrint advertisements for %s printer(s)',
                len(new_names),
            )
            self.unpublish_all()
            current_names = set()
        else:
            for name in current_names - new_names:
                self.unpublish_printer(name)

        for p in printers_list:
            if p.get('state_code', 3) == 5:
                continue
            if p['name'] not in current_names:
                self.publish_printer(
                    p['name'],
                    p.get('display_name', p['name']),
                    p.get('location', ''),
                    is_color=True,
                    is_duplex=True
                )

    def set_enabled(self, enabled):
        self._enabled = enabled
        if not enabled:
            self.unpublish_all()

    def is_enabled(self):
        return self._enabled

    def check_avahi(self):
        try:
            result = subprocess.run(['pgrep', '-x', 'avahi-daemon'], capture_output=True, timeout=5)
            return result.returncode == 0
        except Exception:
            return False


airprint_mgr = AirPrintManager()

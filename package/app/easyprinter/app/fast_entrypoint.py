import hashlib
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

RUNTIME_DIR = Path(os.environ.get('EASYPRINTER_RUNTIME_DIR', '/data/runtime'))
STATUS_PATH = RUNTIME_DIR / 'startup-status.json'
PORT_PATH = RUNTIME_DIR / 'cups-port'
REPAIR_REQUEST = RUNTIME_DIR / 'cups-repair.request'
# This file must be container-local. /data survives Docker recreate while
# fontconfig's cache does not, so persisting the signature would incorrectly
# skip the first fc-cache run in a fresh container.
FONT_SIGNATURE = Path('/var/cache/easyprinter/font-cache.signature')
CUPS_LOG = Path('/var/log/cups/cupsd.log')
CUPS_START_LOG = Path('/var/log/cups/cupsd-start.log')
CUPS_SOCKET = '/var/run/cups/cups.sock'

PREFERRED_CUPS_PORT = int(os.environ.get('CUPS_PORT', '631') or 631)
FALLBACK_PORTS = tuple(
    int(p.strip())
    for p in os.environ.get('CUPS_FALLBACK_PORTS', '8631,10631,16310').split(',')
    if p.strip().isdigit()
)

_web_process = None
_cups_process = None
_stop_event = threading.Event()
_selected_port = None


class NoCupsPortAvailable(RuntimeError):
    pass


def _candidate_ports():
    values = []
    for port in (PREFERRED_CUPS_PORT,) + FALLBACK_PORTS:
        if 1 <= int(port) <= 65535 and int(port) not in values:
            values.append(int(port))
    return tuple(values)


def _atomic_json(path: Path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + '.tmp')
    with tmp.open('w', encoding='utf-8') as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)


def _read_status():
    try:
        with STATUS_PATH.open('r', encoding='utf-8') as handle:
            data = json.load(handle)
            return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _write_status(**changes):
    data = _read_status()
    data.update(changes)
    data['updated_at'] = int(time.time())
    _atomic_json(STATUS_PATH, data)


def _clear_runtime_port():
    global _selected_port
    _selected_port = None
    try:
        PORT_PATH.unlink()
    except OSError:
        pass
    # 0 is an explicit "no externally selected CUPS port" sentinel.
    os.environ['CUPS_PORT'] = '0'


def _set_runtime_port(port):
    global _selected_port
    port = int(port)
    _selected_port = port
    PORT_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = PORT_PATH.with_name(PORT_PATH.name + '.tmp')
    tmp.write_text(str(port) + '\n', encoding='utf-8')
    os.replace(tmp, PORT_PATH)
    os.environ['CUPS_PORT'] = str(port)


def _port_is_free(port):
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        probe.bind(('0.0.0.0', int(port)))
        return True
    except OSError:
        return False
    finally:
        probe.close()


def _select_cups_port(exclude=()):
    excluded = {int(value) for value in exclude}
    for port in _candidate_ports():
        if port in excluded:
            continue
        if _port_is_free(port):
            return port
    raise NoCupsPortAvailable(
        '所有 EasyPrinter CUPS/IPP 候选端口均被占用：'
        + ', '.join(str(port) for port in _candidate_ports())
    )


def _ensure_dirs():
    paths = (
        '/data/uploads', '/data/db', '/data/drivers', '/data/cloud',
        '/data/libreoffice-profile', '/data/libreoffice-home', str(RUNTIME_DIR),
        '/var/run/dbus', '/var/run/cups', '/var/spool/cups/tmp', '/var/log/cups',
        '/var/cache/cups', '/var/cache/easyprinter', '/var/run/avahi-daemon',
        '/etc/avahi/services', '/usr/share/fonts/easyprinter', '/etc/cups/ppd',
        '/etc/cups/ssl', '/etc/cups/interfaces', '/var/log/ipp-usb',
        '/var/ipp-usb/lock', '/var/ipp-usb/dev',
    )
    for path in paths:
        os.makedirs(path, exist_ok=True)
    try:
        os.chmod('/var/spool/cups/tmp', 0o1777)
    except OSError:
        pass
    for path in (
        '/var/run/cups', '/var/log/cups', '/var/cache/cups',
        '/var/cache/easyprinter', '/usr/share/fonts/easyprinter',
    ):
        try:
            os.chmod(path, 0o755)
        except OSError:
            pass


def _configure_apt_sources():
    sources = 'deb http://mirrors.aliyun.com/debian/ bookworm main contrib non-free non-free-firmware\n'
    sources += 'deb http://mirrors.aliyun.com/debian/ bookworm-updates main contrib non-free non-free-firmware\n'
    sources += 'deb http://mirrors.aliyun.com/debian-security bookworm-security main contrib non-free non-free-firmware\n'
    sources += 'deb http://mirrors.aliyun.com/debian/ bookworm-backports main contrib non-free non-free-firmware\n'
    try:
        Path('/etc/apt/sources.list').write_text(sources, encoding='utf-8')
        Path('/etc/apt/apt.conf.d/99-easyprinter-network').write_text(
            'Acquire::Retries "2";\nAcquire::http::Timeout "20";\n'
            'Acquire::https::Timeout "20";\nAcquire::ForceIPv4 "true";\n',
            encoding='utf-8',
        )
    except Exception as exc:
        print(f'[EasyPrinter] apt source setup warning: {exc}', file=sys.stderr)


def _fix_usb_permissions():
    if os.path.isdir('/dev/bus/usb'):
        subprocess.run(
            ['chmod', '-R', 'a+rw', '/dev/bus/usb'],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
        )


def _font_tree_signature():
    root = Path('/usr/share/fonts/easyprinter')
    digest = hashlib.sha256()
    if not root.exists():
        return 'missing'
    for path in sorted(p for p in root.rglob('*') if p.is_file()):
        try:
            stat = path.stat()
            digest.update(str(path.relative_to(root)).encode('utf-8', 'ignore'))
            digest.update(str(stat.st_size).encode('ascii'))
            digest.update(str(stat.st_mtime_ns).encode('ascii'))
        except OSError:
            continue
    return digest.hexdigest()


def _refresh_font_cache_if_needed():
    signature = _font_tree_signature()
    try:
        old = FONT_SIGNATURE.read_text(encoding='utf-8').strip()
    except Exception:
        old = ''
    if signature == old:
        print('[EasyPrinter] customer font set unchanged in this container; skip fc-cache -f')
        return True

    if not shutil.which('fc-cache'):
        print('[EasyPrinter] fc-cache unavailable; font cache signature not recorded', file=sys.stderr)
        return False

    print('[EasyPrinter] customer font cache missing/changed; refreshing font cache')
    result = subprocess.run(
        ['fc-cache', '-f'],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
    )
    if result.returncode != 0:
        print(
            f'[EasyPrinter] fc-cache failed rc={result.returncode}; will retry next startup',
            file=sys.stderr,
        )
        return False

    try:
        FONT_SIGNATURE.parent.mkdir(parents=True, exist_ok=True)
        FONT_SIGNATURE.write_text(signature + '\n', encoding='utf-8')
    except Exception as exc:
        print(f'[EasyPrinter] font cache signature write warning: {exc}', file=sys.stderr)
    return True


def _process_running(name):
    try:
        return subprocess.run(
            ['pgrep', '-x', name],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=2, check=False,
        ).returncode == 0
    except Exception:
        return False


def _stop_container_cups():
    subprocess.run(
        ['pkill', '-TERM', '-x', 'cupsd'],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
    )
    deadline = time.time() + 1.5
    while time.time() < deadline:
        if not _process_running('cupsd'):
            break
        time.sleep(0.1)
    subprocess.run(
        ['pkill', '-KILL', '-x', 'cupsd'],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
    )
    for path in ('/var/run/cups/cupsd.pid', CUPS_SOCKET, '/var/run/cups/cupsd.port'):
        try:
            os.remove(path)
        except OSError:
            pass


def _write_cups_config(port):
    src = Path('/app/security/cupsd.conf')
    if src.is_file():
        text = src.read_text(encoding='utf-8')
        text = text.replace('Listen 0.0.0.0:631', f'Listen 0.0.0.0:{int(port)}', 1)
        Path('/etc/cups/cupsd.conf').write_text(text, encoding='utf-8')
    files_src = Path('/app/security/cups-files.conf')
    if files_src.is_file():
        shutil.copyfile(files_src, '/etc/cups/cups-files.conf')
    for name in ('printers.conf', 'classes.conf', 'printers.conf.O', 'subscriptions.conf'):
        Path('/etc/cups', name).touch(exist_ok=True)


def _ensure_certificate():
    cert = Path('/etc/cups/ssl/server.crt')
    key = Path('/etc/cups/ssl/server.key')
    if cert.is_file() and key.is_file():
        return
    ip_addr = '127.0.0.1'
    try:
        output = subprocess.check_output(
            ['hostname', '-I'], text=True, timeout=3
        ).strip().split()
        if output:
            ip_addr = output[0]
    except Exception:
        pass
    cmd = [
        'openssl', 'req', '-new', '-x509', '-keyout', str(key), '-out', str(cert),
        '-days', '3650', '-nodes', '-subj', '/CN=EasyPrinter/O=EasyPrinter',
        '-addext', f'subjectAltName=IP:{ip_addr},DNS:EasyPrinter,DNS:EasyPrinter.local',
    ]
    subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
    try:
        os.chmod(key, 0o600)
        os.chmod(cert, 0o644)
    except OSError:
        pass


def _fix_cups_permissions():
    subprocess.run(
        ['chown', '-R', 'root:lp', '/etc/cups', '/var/spool/cups', '/var/log/cups', '/var/cache/cups'],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
    )
    for path in ('/etc/cups/ppd', '/etc/cups/ssl'):
        try:
            os.chmod(path, 0o755)
        except OSError:
            pass
    for path in Path('/etc/cups/ppd').glob('*.ppd'):
        try:
            os.chmod(path, 0o644)
            shutil.chown(path, user='root', group='lp')
        except Exception:
            pass


def _ensure_dbus():
    if os.path.exists('/var/run/dbus/system_bus_socket'):
        return
    subprocess.run(
        ['dbus-uuidgen', '--ensure'],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
    )
    with CUPS_START_LOG.open('ab') as log:
        subprocess.run(
            ['dbus-daemon', '--system', '--fork'],
            stdout=log, stderr=subprocess.STDOUT, check=False,
        )


def _ensure_avahi():
    if _process_running('avahi-daemon'):
        return True
    for path in ('/var/run/avahi-daemon/pid', '/run/avahi-daemon/pid'):
        try:
            os.remove(path)
        except OSError:
            pass
    conf = (
        '[server]\n'
        'host-name=EasyPrinter\n'
        'domain-name=local\n'
        'use-ipv4=yes\n'
        'use-ipv6=no\n'
        'enable-dbus=no\n'
        'disallow-other-stacks=no\n'
        '[publish]\n'
        'disable-publishing=no\n'
        'publish-addresses=yes\n'
        'publish-hinfo=yes\n'
        'publish-workstation=yes\n'
        'publish-domain=yes\n'
        '[reflector]\n'
        'enable-reflector=no\n'
        '[rlimits]\n'
        'rlimit-core=0\n'
        'rlimit-data=4194304\n'
        'rlimit-fsize=0\n'
        'rlimit-nofile=768\n'
        'rlimit-stack=4194304\n'
        'rlimit-nproc=32\n'
    )
    Path('/etc/avahi').mkdir(parents=True, exist_ok=True)
    Path('/etc/avahi/avahi-daemon.conf').write_text(conf, encoding='utf-8')
    with CUPS_START_LOG.open('ab') as log:
        subprocess.run(
            ['avahi-daemon', '-D', '--no-drop-root', '--no-chroot'],
            stdout=log, stderr=subprocess.STDOUT, check=False,
        )
    return _process_running('avahi-daemon')


def _ensure_ipp_usb():
    if not shutil.which('ipp-usb'):
        return False
    if not _process_running('ipp-usb'):
        subprocess.run(
            [
                'ipp-usb', 'standalone', '-bg',
                '-path-log-dir', '/var/log/ipp-usb',
                '-path-lock-file', '/var/ipp-usb/lock/ipp-usb.lock',
                '-path-dev-state-dir', '/var/ipp-usb/dev',
            ],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
        )
    return _process_running('ipp-usb')


def _cups_http_ready(port):
    if not port:
        return False
    if not _process_running('cupsd'):
        return False
    if not os.path.exists(CUPS_SOCKET):
        return False
    try:
        result = subprocess.run(
            [
                'curl', '-fsS', '--max-time', '2',
                f'http://127.0.0.1:{int(port)}/',
            ],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=3, check=False,
        )
        return result.returncode == 0
    except Exception:
        return False


def _start_cups(port, stop_existing=True):
    global _cups_process
    if stop_existing:
        _stop_container_cups()
    _write_cups_config(port)
    _ensure_certificate()
    _fix_cups_permissions()

    test = subprocess.run(
        ['cupsd', '-t'],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, check=False,
    )
    if test.returncode != 0:
        raise RuntimeError('CUPS 配置检查失败: ' + (test.stdout or '').strip()[:400])

    os.environ['CUPS_DISABLE_COLORMD'] = '1'
    os.environ['COLORD_DISABLE'] = '1'
    CUPS_LOG.parent.mkdir(parents=True, exist_ok=True)
    log = CUPS_LOG.open('ab', buffering=0)
    _cups_process = subprocess.Popen(['cupsd', '-f'], stdout=log, stderr=subprocess.STDOUT)

    deadline = time.time() + 8.0
    while time.time() < deadline:
        if _cups_process.poll() is not None:
            raise RuntimeError(f'CUPS 进程提前退出，code={_cups_process.returncode}')
        if _cups_http_ready(port):
            return True
        time.sleep(0.2)
    raise RuntimeError('CUPS 严格健康检查超时')


def _repair_requested():
    if not REPAIR_REQUEST.exists():
        return False
    try:
        REPAIR_REQUEST.unlink()
    except OSError:
        pass
    return True


def _select_and_start_cups():
    """Stop only this container's cupsd, reselect a safe port, then start it.

    A port can be stolen after selection but before cupsd bind. If that happens,
    stop the failed EasyPrinter cupsd and retry the next candidate. We never
    fall back to an occupied preferred port.
    """
    _stop_container_cups()
    attempted = set()

    while True:
        port = _select_cups_port(exclude=attempted)
        _set_runtime_port(port)
        _write_status(
            phase='print_stack_starting',
            web_ready=True,
            cups_ready=False,
            cups_port=port,
            preferred_cups_port=PREFERRED_CUPS_PORT,
            port_conflict=(port != PREFERRED_CUPS_PORT),
            error='',
            message='正在启动打印服务',
        )
        try:
            _start_cups(port, stop_existing=False)
            return port
        except Exception:
            _stop_container_cups()
            # If the selected port is now occupied, another process won the
            # selection/bind race. Exclude it and continue to the next port.
            if not _port_is_free(port):
                attempted.add(port)
                if len(attempted) >= len(_candidate_ports()):
                    _clear_runtime_port()
                    raise NoCupsPortAvailable(
                        'CUPS 启动前候选端口被其他进程占用，且已无安全备用端口'
                    )
                continue
            _clear_runtime_port()
            raise


def _initialize_print_stack():
    _write_status(
        phase='print_stack_starting',
        web_ready=True,
        cups_ready=False,
        cups_port=0,
        preferred_cups_port=PREFERRED_CUPS_PORT,
        port_conflict=False,
        error='',
        message='打印服务正在初始化',
    )
    _configure_apt_sources()
    _fix_usb_permissions()
    _refresh_font_cache_if_needed()
    _ensure_dbus()
    avahi_ok = _ensure_avahi()
    ipp_usb_ok = _ensure_ipp_usb()

    try:
        port = _select_and_start_cups()
        _write_status(
            phase='ready',
            cups_ready=True,
            cups_port=port,
            preferred_cups_port=PREFERRED_CUPS_PORT,
            port_conflict=(port != PREFERRED_CUPS_PORT),
            avahi_ready=avahi_ok,
            ipp_usb_ready=ipp_usb_ok,
            error='',
            message=(
                f'端口 {PREFERRED_CUPS_PORT} 已被占用，EasyPrinter 已自动使用 {port}'
                if port != PREFERRED_CUPS_PORT else '打印服务已就绪'
            ),
        )
    except Exception as exc:
        _clear_runtime_port()
        _write_status(
            phase='degraded',
            cups_ready=False,
            cups_port=0,
            preferred_cups_port=PREFERRED_CUPS_PORT,
            port_conflict=True,
            avahi_ready=avahi_ok,
            ipp_usb_ready=ipp_usb_ok,
            error=str(exc)[:500],
            message='Web 管理已就绪，但没有安全可用的打印端口；不会连接或接管 NAS 上已有 CUPS',
        )

    last_usb_refresh = 0
    while not _stop_event.wait(1.0):
        if _repair_requested():
            _write_status(
                phase='repairing',
                cups_ready=False,
                error='',
                message='正在重新检测端口并初始化 EasyPrinter 打印服务',
            )
            try:
                port = _select_and_start_cups()
                _write_status(
                    phase='ready',
                    cups_ready=True,
                    cups_port=port,
                    preferred_cups_port=PREFERRED_CUPS_PORT,
                    port_conflict=(port != PREFERRED_CUPS_PORT),
                    avahi_ready=_process_running('avahi-daemon'),
                    ipp_usb_ready=_process_running('ipp-usb'),
                    error='',
                    message=(
                        f'打印服务修复完成，当前使用备用端口 {port}'
                        if port != PREFERRED_CUPS_PORT else '打印服务修复完成'
                    ),
                )
            except Exception as exc:
                _clear_runtime_port()
                _write_status(
                    phase='degraded',
                    cups_ready=False,
                    cups_port=0,
                    preferred_cups_port=PREFERRED_CUPS_PORT,
                    port_conflict=True,
                    error=str(exc)[:500],
                    message='修复未完成：没有安全可用端口；NAS 上已有 CUPS/其他服务未被停止',
                )

        status = _read_status()
        port = int(status.get('cups_port') or 0)
        if status.get('phase') == 'ready' and not _cups_http_ready(port):
            _clear_runtime_port()
            _write_status(
                phase='degraded',
                cups_ready=False,
                cups_port=0,
                error='EasyPrinter CUPS 已停止或严格健康检查失败',
                message='打印服务已停止，可在后台执行一键修复',
            )

        now = int(time.time())
        if now - last_usb_refresh >= 60:
            last_usb_refresh = now
            _fix_usb_permissions()


def _terminate(signum=None, frame=None):
    _stop_event.set()
    for proc in (_cups_process, _web_process):
        if proc and proc.poll() is None:
            try:
                proc.terminate()
            except Exception:
                pass


def main():
    global _web_process
    print('=== EasyPrinter fnOS fast startup ===')
    _ensure_dirs()

    # Clear a persisted port from an earlier container before the new process
    # proves ownership. The Web child always talks to EasyPrinter CUPS through
    # the private Unix socket, never through TCP, so it cannot accidentally
    # connect to a customer's existing CUPS on 631.
    _clear_runtime_port()
    os.environ['CUPS_SERVER'] = CUPS_SOCKET
    os.environ['EASYPRINTER_FAST_BOOT'] = '1'

    _write_status(
        phase='web_starting',
        web_ready=False,
        cups_ready=False,
        cups_port=0,
        preferred_cups_port=PREFERRED_CUPS_PORT,
        port_conflict=False,
        error='',
        message='管理后台正在启动',
    )

    _web_process = subprocess.Popen(
        [sys.executable, '-u', '/app/runtime_entry.py'],
        env=os.environ.copy(),
    )
    threading.Thread(
        target=_initialize_print_stack,
        name='easyprinter-print-stack',
        daemon=True,
    ).start()

    signal.signal(signal.SIGTERM, _terminate)
    signal.signal(signal.SIGINT, _terminate)
    rc = _web_process.wait()
    _terminate()
    return rc


if __name__ == '__main__':
    raise SystemExit(main())

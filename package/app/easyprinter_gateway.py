#!/usr/bin/env python3
"""fnOS same-origin gateway for the existing EasyPrinter HTTP service."""
import argparse
import fcntl
import json
import http.client
import http.server
import os
from pathlib import Path
import re
import signal
import socket
import socketserver
import subprocess
import sys
import threading
import time
from urllib.parse import urlsplit

PREFIX = '/app/easyprinter'
ROOT = Path(__file__).resolve().parent
SOCKET = ROOT / 'easyprinter.sock'
STATE = Path('/var/apps/easyprinter/var')
HOP = {'connection', 'keep-alive', 'proxy-authenticate', 'proxy-authorization',
       'te', 'trailer', 'transfer-encoding', 'upgrade'}
LEGACY_UNIT = Path('/etc/systemd/system/easyprinter-embedded-gateway.service')


def retire_legacy_service():
    if LEGACY_UNIT.exists():
        subprocess.run(['systemctl', 'disable', '--now', LEGACY_UNIT.name], check=True)
        LEGACY_UNIT.unlink()
        subprocess.run(['systemctl', 'daemon-reload'], check=True)


def native_pid():
    try:
        pid = int((STATE / 'embedded-gateway.pid').read_text())
        cmdline = Path('/proc/%d/cmdline' % pid).read_bytes().split(b'\0')
        if (pid > 1 and str(Path(__file__).resolve()).encode() in cmdline
                and b'--serve' in cmdline and os.getpgid(pid) == pid):
            return pid
    except (OSError, ValueError):
        pass
    return None


def gateway_ready():
    if native_pid() is None:
        return False
    class UnixHTTP(http.client.HTTPConnection):
        def connect(self):
            self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.sock.settimeout(3)
            self.sock.connect(str(SOCKET))
    connection = UnixHTTP('localhost', timeout=3)
    try:
        connection.request('GET', PREFIX + '/api/health')
        response = connection.getresponse()
        body = response.read(16384)
        return response.status == 200 and json.loads(body).get('status') == 'ok'
    except (OSError, ValueError, http.client.HTTPException):
        return False
    finally:
        connection.close()


def start_native():
    retire_legacy_service()
    if gateway_ready():
        return
    if native_pid() is not None:
        stop()
    STATE.mkdir(parents=True, exist_ok=True)
    with (STATE / 'embedded-gateway.log').open('ab') as log:
        process = subprocess.Popen(
            [sys.executable, str(Path(__file__).resolve()), '--serve'],
            stdin=subprocess.DEVNULL, stdout=log, stderr=log,
            start_new_session=True, close_fds=True)
    for _ in range(40):
        if gateway_ready():
            return
        if process.poll() is not None:
            raise RuntimeError('Embedded gateway exited; check embedded-gateway.log')
        time.sleep(0.5)
    stop()
    raise RuntimeError('Embedded gateway did not become ready within startup budget')


def gateway_host(host, origin):
    """Restore a stripped port only for this device's configured fnOS origin.

    The fnOS Unix-socket proxy uses a hostname-only Host. Do not trust arbitrary
    Origin/forwarding headers: require the same hostname and a scheme/port pair
    read from the root-managed fnOS gateway configuration. Keep Origin intact.
    """
    try:
        source = urlsplit(str(origin or ''))
        target = urlsplit('//' + str(host or ''))
        if (source.scheme not in ('http', 'https')
                or source.username is not None or source.password is not None
                or source.path not in ('', '/') or source.query or source.fragment
                or not source.hostname or not target.hostname
                or source.hostname.lower() != target.hostname.lower()
                or target.port is not None or source.port is None):
            return host
        configuration = json.loads(
            Path('/usr/trim/etc/network_gateway_setting.conf').read_text())
        configured = configuration['schema'][source.scheme]['port']
        if type(configured) is int and 1 <= configured <= 65535 and source.port == configured:
            return source.netloc
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass
    return host


def prefixed(value):
    if value.startswith('/') and not value.startswith('//') and not (
            value == PREFIX or value.startswith(PREFIX + '/')):
        return PREFIX + value
    return value


def rewrite_preview_json(data):
    """Keep dynamically assigned preview image/PDF URLs inside this gateway."""
    try:
        payload = json.loads(data)
        if not isinstance(payload, dict):
            return data
        changed = False
        for key in ('preview_url', 'preview_page_url', 'preview_page_template'):
            value = payload.get(key)
            if isinstance(value, str):
                rewritten = prefixed(value)
                if rewritten != value:
                    payload[key] = rewritten
                    changed = True
        if changed:
            return json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    except (ValueError, TypeError):
        pass
    return data


BOOTSTRAP = r'''<script>(function(){
const p='/app/easyprinter';
function fix(u){return typeof u==='string'&&u[0]==='/'&&u[1]!=='/'&&u!==p&&!u.startsWith(p+'/')?p+u:u;}
const fetch0=window.fetch;
window.fetch=function(u,o){if(typeof u==='string')u=fix(u);else if(u instanceof Request){let v=new URL(u.url);if(v.origin===location.origin&&!v.pathname.startsWith(p+'/'))u=new Request(v.origin+fix(v.pathname)+v.search,u);}return fetch0.call(this,u,o);};
const open0=XMLHttpRequest.prototype.open;
XMLHttpRequest.prototype.open=function(m,u){let a=Array.from(arguments);a[1]=fix(u);return open0.apply(this,a);};
function attrs(root){root.querySelectorAll('[href],[src],form[action]').forEach(el=>{for(let k of ['href','src','action'])if(el.hasAttribute(k))el.setAttribute(k,fix(el.getAttribute(k)));});}
document.addEventListener('DOMContentLoaded',()=>{attrs(document);new MutationObserver(ms=>ms.forEach(m=>m.addedNodes.forEach(n=>{if(n.nodeType===1){attrs(n);for(let k of ['href','src','action'])if(n.hasAttribute(k))n.setAttribute(k,fix(n.getAttribute(k)));}}))).observe(document.body,{childList:true,subtree:true});});
})();</script>'''


def rewrite(data, content_type):
    if not any(x in content_type for x in ('text/html', 'javascript', 'text/css')):
        return data
    text = data.decode('utf-8')
    # Root-relative HTML attributes and CSS resources must stay on the gateway.
    text = re.sub(r'''(\b(?:href|src|action)\s*=\s*["'])(/(?!/)[^"']*)''',
                  lambda m: m[1] + prefixed(m[2]), text)
    text = re.sub(r'''(url\(\s*["']?)(/(?!/)[^\s)'";]+)''',
                  lambda m: m[1] + prefixed(m[2]), text)
    # Hard-coded first-party URLs in the application JavaScript.
    routes = r'api|preview|static|login|logout|upload|printers|scanner|queue|settings|about|logs|drivers|fonts|cloud-print|virtual-clients|connection-guide|supplies|change-password'
    text = re.sub(r'''(["'])(/(?:''' + routes + r''')(?:[/?#][^"'\n]*)?)(\1)''',
                  lambda m: m[1] + prefixed(m[2]) + m[3], text)
    text = re.sub(r'''((?:location\.href|location)\s*=\s*)(["'])(/[^"'\n]*)(\2)''',
                  lambda m: m[1] + m[2] + prefixed(m[3]) + m[4], text)
    if 'text/html' in content_type:
        if re.search(r'<head\b[^>]*>', text, re.I):
            text = re.sub(r'(<head\b[^>]*>)', lambda m: m[0] + BOOTSTRAP,
                          text, count=1, flags=re.I)
        else:
            text = BOOTSTRAP + text
    return text.encode('utf-8')


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def log_message(self, fmt, *args):
        print(fmt % args, file=sys.stderr, flush=True)

    def proxy(self):
        path = self.path
        if path == PREFIX or path.startswith(PREFIX + '/') or path.startswith(PREFIX + '?'):
            path = path[len(PREFIX):] or '/'
        if path.startswith('?'):
            path = '/' + path
        if not path.startswith('/') or path.startswith('//'):
            self.send_error(400)
            return
        if self.headers.get('Transfer-Encoding'):
            self.send_error(411, 'Content-Length required')
            return
        connection = http.client.HTTPConnection('127.0.0.1', 6310, timeout=300)
        response_started = False
        try:
            headers = {k: v for k, v in self.headers.items()
                       if k.lower() not in HOP | {'accept-encoding', 'expect'}}
            # Preserve Origin and repair only a verified fnOS hostname-only Host.
            headers['Host'] = gateway_host(self.headers.get('Host', 'localhost'),
                                           self.headers.get('Origin', ''))
            headers['Accept-Encoding'] = 'identity'
            headers['Connection'] = 'close'
            connection.putrequest(self.command, path, skip_host=True,
                                  skip_accept_encoding=True)
            for k, v in headers.items():
                connection.putheader(k, v)
            connection.endheaders()
            remaining = int(self.headers.get('Content-Length', '0'))
            while remaining:
                chunk = self.rfile.read(min(65536, remaining))
                if not chunk:
                    raise ConnectionError('Truncated request body')
                connection.send(chunk)
                remaining -= len(chunk)
            response = connection.getresponse()
            content_type = response.getheader('Content-Type', '')
            transformed = self.command != 'HEAD' and any(
                x in content_type for x in ('text/html', 'javascript', 'text/css'))
            preview_json = (self.command == 'POST' and response.status == 200
                            and path.split('?', 1)[0] == '/api/preview'
                            and 'application/json' in content_type)
            if preview_json:
                body = rewrite_preview_json(response.read())
                transformed = True
            else:
                body = rewrite(response.read(), content_type) if transformed else None
            self.send_response(response.status)
            for k, v in response.getheaders():
                if k.lower() in HOP or (transformed and k.lower() in {
                        'content-length', 'etag', 'content-md5'}):
                    continue
                if k.lower() == 'location':
                    parsed = urlsplit(v)
                    if parsed.netloc == headers['Host']:
                        v = prefixed(parsed.path or '/') + (
                            '?' + parsed.query if parsed.query else '')
                    else:
                        v = prefixed(v)
                if k.lower() == 'set-cookie':
                    v = re.sub(r'(?i)(;\s*Path=)/(?=;|$)',
                               lambda m: m[1] + PREFIX + '/', v)
                self.send_header(k, v)
            if transformed:
                self.send_header('Content-Length', str(len(body)))
            self.send_header('Connection', 'close')
            self.end_headers()
            response_started = True
            if self.command != 'HEAD':
                if body is not None:
                    self.wfile.write(body)
                else:
                    while True:
                        chunk = response.read(65536)
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        self.wfile.flush()
        except (ConnectionError, OSError, http.client.HTTPException, ValueError) as exc:
            self.log_error('Upstream request failed: %s', exc)
            if not response_started:
                self.send_error(502, 'EasyPrinter service is not ready')
            self.close_connection = True
        finally:
            connection.close()
            self.close_connection = True

    do_GET = do_HEAD = do_POST = do_PUT = do_PATCH = do_DELETE = do_OPTIONS = proxy


class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


def stop():
    pidfile = STATE / 'embedded-gateway.pid'
    try:
        pid = int(pidfile.read_text())
        cmdline = Path('/proc/%d/cmdline' % pid).read_bytes().split(b'\0')
        if str(Path(__file__).resolve()).encode() in cmdline and b'--serve' in cmdline:
            if os.getpgid(pid) != pid:
                raise RuntimeError('Gateway PID is not the expected process-group leader')
            os.killpg(pid, signal.SIGTERM)
            # Lifecycle callbacks may call start again immediately after stop.
            # Wait until the old process releases its lock before launching it.
            for _ in range(60):
                try:
                    current = Path('/proc/%d/cmdline' % pid).read_bytes().split(b'\0')
                    if str(Path(__file__).resolve()).encode() not in current:
                        break
                except OSError:
                    break
                time.sleep(0.1)
            else:
                raise RuntimeError('Gateway did not finish stopping')
    except (OSError, ValueError):
        pass


def serve():
    STATE.mkdir(parents=True, exist_ok=True)
    lock = (STATE / 'embedded-gateway.lock').open('w')
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return
    SOCKET.unlink(missing_ok=True)
    server = Server(str(SOCKET), Handler)
    # The socket is used by the fnOS gateway; upstream authentication remains on.
    os.chmod(SOCKET, 0o666)
    (STATE / 'embedded-gateway.pid').write_text(str(os.getpid()))
    def shutdown(*_):
        threading.Thread(target=server.shutdown, daemon=True).start()
    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    try:
        server.serve_forever()
    finally:
        server.server_close()
        SOCKET.unlink(missing_ok=True)
        (STATE / 'embedded-gateway.pid').unlink(missing_ok=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--serve', action='store_true')
    parser.add_argument('--stop', action='store_true')
    parser.add_argument('--status', action='store_true')
    args = parser.parse_args()
    if args.stop:
        retire_legacy_service()
        stop()
    elif args.status:
        sys.exit(0 if gateway_ready() else 3)
    elif args.serve:
        serve()
    else:
        start_native()

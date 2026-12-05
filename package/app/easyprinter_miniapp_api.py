#!/usr/bin/env python3
"""Token-protected LAN print API for the WeChat mini program (port 36310).

Port 6310 stays the anonymous LAN print page. This service listens on its own
port, requires a bearer token on every request, forwards only the preview and
print endpoints to 127.0.0.1:6310, and never forwards cookies, so it can never
reach the admin UI.
"""
import argparse
import fcntl
import hmac
import http.client
import http.server
import json
import os
from pathlib import Path
import re
import secrets
import signal
import socketserver
import subprocess
import sys
import threading
import time

PORT = int(os.environ.get('EASYPRINTER_MINIAPP_PORT', '36310'))
UPSTREAM = ('127.0.0.1', int(os.environ.get('EASYPRINTER_MINIAPP_UPSTREAM_PORT', '6310')))
STATE = Path(os.environ.get('EASYPRINTER_MINIAPP_STATE', '/var/apps/easyprinter/var'))
# Kept in the app's data share so the admin can read it from fnOS file manager.
TOKEN_FILE = Path(os.environ.get(
    'EASYPRINTER_MINIAPP_TOKEN_FILE',
    '/var/apps/easyprinter/shares/easyprinter/data/miniapp-api-token.txt'))
PIDFILE = STATE / 'miniapp-api.pid'
LOCKFILE = STATE / 'miniapp-api.lock'
LOGFILE = STATE / 'miniapp-api.log'
MAX_BODY = 100 * 1024 * 1024 + 1024 * 1024

ROUTES = [
    ('POST', re.compile(r'^/api/preview$')),
    ('GET', re.compile(r'^/preview/[0-9a-f]{32}/page/\d{1,5}\.png$')),
    ('GET', re.compile(r'^/preview/[0-9a-f]{32}\.pdf$')),
    ('POST', re.compile(r'^/upload$')),
    ('POST', re.compile(r'^/api/print$')),
]
FORWARD_HEADERS = {'content-type', 'content-length', 'user-agent', 'accept', 'accept-language'}
HOP = {'connection', 'keep-alive', 'proxy-authenticate', 'proxy-authorization',
       'te', 'trailer', 'transfer-encoding', 'upgrade', 'set-cookie'}

_fail_lock = threading.Lock()
_failures = {}

# Asynchronous previews: the upload returns at once with a task id, the slow
# Office/image conversion runs here in the background, and the client polls.
# This keeps every HTTP request short (Cloudflare and similar proxies cut
# requests that wait longer than ~100 s for a response).
ASYNC_DIR = STATE / 'miniapp-async'
TASK_TTL = 3600
MAX_PENDING = 8
_tasks_lock = threading.Lock()
_tasks = {}


def _prune_tasks():
    now = time.time()
    with _tasks_lock:
        for task_id in [k for k, v in _tasks.items() if now - v['updated'] > TASK_TTL]:
            _tasks.pop(task_id, None)


def _set_task(task_id, **fields):
    with _tasks_lock:
        task = _tasks.setdefault(task_id, {'created': time.time()})
        task.update(fields)
        task['updated'] = time.time()


def _run_preview_task(task_id, body_path, headers):
    conn = http.client.HTTPConnection(*UPSTREAM, timeout=1800)
    try:
        size = os.path.getsize(body_path)
        conn.putrequest('POST', '/api/preview', skip_host=True, skip_accept_encoding=True)
        conn.putheader('Host', '127.0.0.1:%d' % UPSTREAM[1])
        for k, v in headers.items():
            conn.putheader(k, v)
        conn.putheader('Content-Length', str(size))
        conn.putheader('Accept-Encoding', 'identity')
        conn.putheader('X-Requested-With', 'XMLHttpRequest')
        conn.putheader('Connection', 'close')
        conn.endheaders()
        with open(body_path, 'rb') as handle:
            while True:
                chunk = handle.read(65536)
                if not chunk:
                    break
                conn.send(chunk)
        resp = conn.getresponse()
        raw = resp.read()
        try:
            data = json.loads(raw.decode('utf-8'))
        except ValueError:
            data = {}
        if 200 <= resp.status < 300 and isinstance(data, dict) and data.get('success'):
            _set_task(task_id, status='done', result=data)
        else:
            message = (data.get('message') or data.get('error')) if isinstance(data, dict) else None
            _set_task(task_id, status='failed', http_status=resp.status,
                      message=message or ('预览生成失败（HTTP %d）' % resp.status))
    except (OSError, http.client.HTTPException) as exc:
        print('async preview %s failed: %s' % (task_id, exc), file=sys.stderr, flush=True)
        _set_task(task_id, status='failed', message='打印服务未就绪或预览超时')
    finally:
        conn.close()
        try:
            os.unlink(body_path)
        except OSError:
            pass


def load_token(create=True):
    try:
        token = TOKEN_FILE.read_text(encoding='utf-8').strip()
        if len(token) >= 32:
            return token
    except OSError:
        pass
    if not create:
        return ''
    return rotate_token()


def rotate_token():
    token = secrets.token_urlsafe(32)
    TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = TOKEN_FILE.with_suffix('.tmp')
    tmp.write_text(token + '\n', encoding='utf-8')
    os.chmod(tmp, 0o644)
    os.replace(tmp, TOKEN_FILE)
    return token


def _blocked(ip):
    now = time.time()
    with _fail_lock:
        recent = [t for t in _failures.get(ip, []) if now - t < 300]
        if recent:
            _failures[ip] = recent
        else:
            _failures.pop(ip, None)
        return len(recent) >= 20


def _record_failure(ip):
    with _fail_lock:
        _failures.setdefault(ip, []).append(time.time())
        _failures[ip] = _failures[ip][-40:]


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'
    server_version = 'EasyPrinterMiniApp/1'
    sys_version = ''

    def log_message(self, fmt, *args):
        print('%s %s' % (self.client_address[0], fmt % args), file=sys.stderr, flush=True)

    def _json(self, status, payload):
        body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Connection', 'close')
        self.end_headers()
        if self.command != 'HEAD':
            self.wfile.write(body)
        self.close_connection = True

    def _authorized(self):
        ip = self.client_address[0]
        if _blocked(ip):
            self._json(429, {'success': False, 'error': '令牌错误次数过多，请 5 分钟后再试'})
            return False
        supplied = ''
        auth = self.headers.get('Authorization', '')
        if auth[:7].lower() == 'bearer ':
            supplied = auth[7:].strip()
        if not supplied:
            supplied = self.headers.get('X-EasyPrinter-Token', '').strip()
        expected = load_token(create=False)
        if not expected or not supplied or not hmac.compare_digest(supplied.encode(), expected.encode()):
            _record_failure(ip)
            self._json(401, {'success': False, 'error': '缺少或无效的访问令牌'})
            return False
        return True

    def handle_request(self):
        path = self.path.split('?', 1)[0]
        if not self._authorized():
            return
        if self.command == 'GET' and path == '/api/ping':
            self._json(200, {'success': True, 'message': 'ok'})
            return
        if self.command == 'GET' and path == '/api/printers':
            self._printers()
            return
        if self.command == 'POST' and path == '/api/preview/async':
            self._preview_async()
            return
        match = re.match(r'^/api/preview/status/([0-9a-f]{32})$', path)
        if self.command == 'GET' and match:
            self._preview_status(match.group(1))
            return
        if not any(self.command == m and r.match(path) for m, r in ROUTES):
            self._json(404, {'success': False, 'error': '接口不存在'})
            return
        if self.headers.get('Transfer-Encoding'):
            self._json(411, {'success': False, 'error': '需要 Content-Length'})
            return
        try:
            length = int(self.headers.get('Content-Length', '0') or 0)
        except ValueError:
            self._json(400, {'success': False, 'error': 'Content-Length 无效'})
            return
        if length > MAX_BODY:
            self._json(413, {'success': False, 'error': '文件太大，最大支持 100MB'})
            return
        self._forward(path, length)

    def _preview_async(self):
        _prune_tasks()
        if self.headers.get('Transfer-Encoding'):
            self._json(411, {'success': False, 'error': '需要 Content-Length'})
            return
        ctype = self.headers.get('Content-Type', '')
        if not ctype.lower().startswith('multipart/form-data'):
            self._json(400, {'success': False, 'error': '请使用 multipart/form-data 上传，文件字段名为 file'})
            return
        try:
            length = int(self.headers.get('Content-Length', '0') or 0)
        except ValueError:
            length = -1
        if length <= 0:
            self._json(400, {'success': False, 'error': '请选择文件'})
            return
        if length > MAX_BODY:
            self._json(413, {'success': False, 'error': '文件太大，最大支持 100MB'})
            return
        with _tasks_lock:
            pending = sum(1 for t in _tasks.values() if t.get('status') == 'pending')
        if pending >= MAX_PENDING:
            self._json(429, {'success': False, 'error': '正在处理的预览太多，请稍后再试'})
            return
        task_id = secrets.token_hex(16)
        ASYNC_DIR.mkdir(parents=True, exist_ok=True)
        body_path = ASYNC_DIR / (task_id + '.upload')
        try:
            remaining = length
            with open(body_path, 'wb') as handle:
                while remaining:
                    chunk = self.rfile.read(min(65536, remaining))
                    if not chunk:
                        raise ConnectionError('Truncated request body')
                    handle.write(chunk)
                    remaining -= len(chunk)
        except (OSError, ConnectionError) as exc:
            self.log_error('async upload failed: %s', exc)
            try:
                os.unlink(body_path)
            except OSError:
                pass
            self.close_connection = True
            return
        headers = {k: v for k, v in self.headers.items()
                   if k.lower() in FORWARD_HEADERS and k.lower() != 'content-length'}
        _set_task(task_id, status='pending')
        threading.Thread(target=_run_preview_task, args=(task_id, str(body_path), headers),
                         daemon=True).start()
        self._json(202, {'success': True, 'task_id': task_id, 'status': 'pending',
                         'status_url': '/api/preview/status/' + task_id})

    def _preview_status(self, task_id):
        with _tasks_lock:
            task = dict(_tasks.get(task_id) or {})
        if not task:
            self._json(404, {'success': False, 'status': 'not_found', 'error': '任务不存在或已过期'})
            return
        status = task.get('status')
        if status == 'done':
            payload = dict(task.get('result') or {})
            payload.update({'success': True, 'status': 'done', 'task_id': task_id})
            self._json(200, payload)
        elif status == 'failed':
            self._json(200, {'success': False, 'status': 'failed', 'task_id': task_id,
                             'error': task.get('message'), 'message': task.get('message')})
        else:
            self._json(200, {'success': True, 'status': 'pending', 'task_id': task_id,
                             'elapsed_seconds': int(time.time() - task.get('created', time.time()))})

    def _printers(self):
        conn = http.client.HTTPConnection(*UPSTREAM, timeout=30)
        try:
            conn.request('GET', '/upload', headers={'Accept': 'text/html'})
            resp = conn.getresponse()
            html = resp.read().decode('utf-8', 'replace')
        except (OSError, http.client.HTTPException) as exc:
            self.log_error('printers upstream failed: %s', exc)
            self._json(502, {'success': False, 'error': '打印服务未就绪'})
            return
        finally:
            conn.close()
        match = re.search(r'const PRINTERS=(\[.*?\]);\s*$', html, re.M)
        try:
            printers = json.loads(match.group(1)) if match else []
        except ValueError:
            printers = []
        result = []
        for p in printers:
            caps = p.get('capabilities') or {}
            result.append({
                'name': p.get('name'),
                'display_name': p.get('display_name') or p.get('name'),
                'state': p.get('state'),
                'is_default': bool(p.get('is_default')),
                'color': caps.get('color') if caps.get('color_known') else None,
                'duplex': bool(caps.get('duplex')) if caps.get('known') else None,
                'paper_sizes': caps.get('paper_sizes') or ['A4'],
            })
        self._json(200, {'success': True, 'printers': result})

    def _forward(self, path, length):
        conn = http.client.HTTPConnection(*UPSTREAM, timeout=600)
        started = False
        try:
            conn.putrequest(self.command, self.path, skip_host=True, skip_accept_encoding=True)
            conn.putheader('Host', '127.0.0.1:%d' % UPSTREAM[1])
            for k, v in self.headers.items():
                if k.lower() in FORWARD_HEADERS:
                    conn.putheader(k, v)
            conn.putheader('Accept-Encoding', 'identity')
            # Always get JSON from /upload, never an HTML redirect.
            conn.putheader('X-Requested-With', 'XMLHttpRequest')
            conn.putheader('Connection', 'close')
            conn.endheaders()
            remaining = length
            while remaining:
                chunk = self.rfile.read(min(65536, remaining))
                if not chunk:
                    raise ConnectionError('Truncated request body')
                conn.send(chunk)
                remaining -= len(chunk)
            resp = conn.getresponse()
            ctype = resp.getheader('Content-Type', '')
            if resp.status >= 500 and 'json' not in ctype:
                resp.read()
                self._json(resp.status, {'success': False, 'error': '打印服务内部错误（HTTP %d）' % resp.status})
                return
            if resp.status in (301, 302, 303, 307, 308):
                resp.read()
                self._json(400, {'success': False, 'error': '请求被拒绝，请检查参数'})
                return
            self.send_response(resp.status)
            for k, v in resp.getheaders():
                if k.lower() not in HOP and k.lower() != 'location':
                    self.send_header(k, v)
            self.send_header('Connection', 'close')
            self.end_headers()
            started = True
            if self.command != 'HEAD':
                while True:
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
        except (ConnectionError, OSError, http.client.HTTPException) as exc:
            self.log_error('Upstream request failed: %s', exc)
            if not started:
                self._json(502, {'success': False, 'error': '打印服务未就绪'})
        finally:
            conn.close()
            self.close_connection = True

    do_GET = do_POST = do_HEAD = do_PUT = do_PATCH = do_DELETE = do_OPTIONS = handle_request


class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def native_pid():
    try:
        pid = int(PIDFILE.read_text())
        cmdline = Path('/proc/%d/cmdline' % pid).read_bytes().split(b'\0')
        if pid > 1 and str(Path(__file__).resolve()).encode() in cmdline and b'--serve' in cmdline:
            return pid
    except (OSError, ValueError):
        pass
    return None


def ready():
    if native_pid() is None:
        return False
    conn = http.client.HTTPConnection('127.0.0.1', PORT, timeout=3)
    try:
        conn.request('GET', '/api/ping', headers={'Authorization': 'Bearer ' + load_token(create=False)})
        return conn.getresponse().status == 200
    except (OSError, http.client.HTTPException):
        return False
    finally:
        conn.close()


def start():
    load_token(create=True)
    if ready():
        return
    if native_pid() is not None:
        stop()
    STATE.mkdir(parents=True, exist_ok=True)
    with LOGFILE.open('ab') as log:
        process = subprocess.Popen(
            [sys.executable, str(Path(__file__).resolve()), '--serve'],
            stdin=subprocess.DEVNULL, stdout=log, stderr=log,
            start_new_session=True, close_fds=True)
    for _ in range(20):
        if ready():
            return
        if process.poll() is not None:
            raise RuntimeError('Mini program API exited; check %s' % LOGFILE)
        time.sleep(0.5)
    stop()
    raise RuntimeError('Mini program API did not start')


def stop():
    pid = native_pid()
    if pid is None:
        return
    try:
        os.killpg(pid, signal.SIGTERM)
    except OSError:
        return
    for _ in range(60):
        if native_pid() is None:
            return
        time.sleep(0.1)


def serve():
    STATE.mkdir(parents=True, exist_ok=True)
    lock = LOCKFILE.open('w')
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return
    load_token(create=True)
    server = Server(('0.0.0.0', PORT), Handler)
    PIDFILE.write_text(str(os.getpid()))

    def shutdown(*_):
        threading.Thread(target=server.shutdown, daemon=True).start()
    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    try:
        server.serve_forever()
    finally:
        server.server_close()
        PIDFILE.unlink(missing_ok=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    group = parser.add_mutually_exclusive_group()
    group.add_argument('--serve', action='store_true')
    group.add_argument('--stop', action='store_true')
    group.add_argument('--status', action='store_true')
    group.add_argument('--show-token', action='store_true')
    group.add_argument('--rotate-token', action='store_true')
    args = parser.parse_args()
    if args.serve:
        serve()
    elif args.stop:
        stop()
    elif args.status:
        sys.exit(0 if ready() else 3)
    elif args.show_token:
        print(load_token(create=True))
    elif args.rotate_token:
        print(rotate_token())
    else:
        start()

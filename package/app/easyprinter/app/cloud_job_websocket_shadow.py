import base64
import hashlib
import json
import logging
import os
import random
import socket
import ssl
import struct
import threading
import time
from urllib.parse import urlparse

logger = logging.getLogger(__name__)


class CloudJobWebSocketShadow:
    """Dependency-free RFC6455 client for best-effort cloud job wake hints.

    This class never downloads or claims a print job. ``on_wake`` must only wake
    the released HTTP ``GET /api/v1/client/jobs`` loop. Failure to connect,
    authenticate or receive a frame is therefore non-authoritative.

    Stage 2A adds a bidirectional application ping/pong health probe. Stage 2B
    consumes only health transitions to adapt the existing authoritative HTTP
    fallback; the socket itself remains wake-only and never claims a print job.
    """

    HEALTH_PING_INTERVAL_SECONDS = 20.0
    HEALTH_PONG_TIMEOUT_SECONDS = 12.0
    AUTH_TIMEOUT_SECONDS = 12.0
    SOCKET_TICK_SECONDS = 2.0

    def __init__(self, device_id, client_token, on_wake, version='', ws_url=None,
                 client_session_id='', on_health_change=None, on_preview_wake=None):
        self.device_id = str(device_id or '').strip()
        self.client_token = str(client_token or '').strip()
        self.client_session_id = str(client_session_id or '').strip()
        self.on_wake = on_wake
        self.on_health_change = on_health_change
        self.on_preview_wake = on_preview_wake
        self.version = str(version or '').strip()
        self.ws_url = (ws_url or os.environ.get(
            'EASYPRINTER_CLOUD_WS_URL', 'wss://api.ccwl.net.cn/ws/v1/jobs'
        )).strip()
        self._running = False
        self._thread = None
        self._socket = None
        self._socket_lock = threading.Lock()
        self._authenticated = False
        self._healthy = False
        self._health_ping_outstanding = False
        self._health_pong_deadline = 0.0
        self._next_health_ping_at = 0.0

    @property
    def authenticated(self):
        return self._authenticated

    @property
    def healthy(self):
        return self._authenticated and self._healthy

    def start(self):
        if self._running or not self.device_id or not self.client_token:
            return
        self._running = True
        self._thread = threading.Thread(
            target=self._run, name='fnos-cloud-ws-shadow', daemon=True
        )
        self._thread.start()

    def is_alive(self):
        return bool(self._thread and self._thread.is_alive())

    def stop(self, wait=True):
        self._running = False
        self._reset_health_state()
        self._authenticated = False
        with self._socket_lock:
            sock = self._socket
            self._socket = None
        if sock:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except Exception:
                pass
            try:
                sock.close()
            except Exception:
                pass
        thread = self._thread
        if wait and thread and thread is not threading.current_thread():
            thread.join(timeout=3)
        if not self.is_alive():
            self._thread = None

    def _set_health_state(self, healthy):
        healthy = bool(healthy)
        if self._healthy == healthy:
            return
        self._healthy = healthy
        callback = self.on_health_change
        if callback:
            try:
                callback(healthy)
            except Exception as exc:
                logger.warning('Cloud WebSocket health callback failed: %s', exc)

    def _reset_health_state(self):
        self._set_health_state(False)
        self._health_ping_outstanding = False
        self._health_pong_deadline = 0.0
        self._next_health_ping_at = 0.0

    def _run(self):
        try:
            self._run_connections()
        finally:
            self._running = False
            self._thread = None
            if self.on_wake:
                self.on_wake()

    def _run_connections(self):
        backoff = 2.0
        while self._running:
            authenticated_this_connection = False
            try:
                authenticated_this_connection = self._connect_and_read()
                if authenticated_this_connection:
                    backoff = 2.0
            except Exception as exc:
                if self._running:
                    logger.info(
                        'Cloud WebSocket shadow unavailable; HTTP polling remains active: %s',
                        exc,
                    )
            finally:
                was_authenticated = self._authenticated or authenticated_this_connection
                self._authenticated = False
                self._reset_health_state()
                with self._socket_lock:
                    sock = self._socket
                    self._socket = None
                if sock:
                    try:
                        sock.close()
                    except Exception:
                        pass
                if was_authenticated:
                    # A previously authenticated connection should recover from
                    # the shortest backoff rather than inheriting old failures.
                    backoff = 2.0
            if not self._running:
                return
            deadline = time.monotonic() + backoff + random.random() * 0.5
            while self._running and time.monotonic() < deadline:
                time.sleep(min(0.25, max(0.0, deadline - time.monotonic())))
            backoff = min(60.0, backoff * 2.0)

    def _connect_and_read(self):
        parsed = urlparse(self.ws_url)
        if parsed.scheme.lower() != 'wss' or not parsed.hostname:
            raise RuntimeError('WebSocket URL must use wss')
        host = parsed.hostname
        port = parsed.port or 443
        path = parsed.path or '/'
        if parsed.query:
            # Credentials are never allowed in the URL; this client does not need
            # any query string for the wake protocol.
            path += '?' + parsed.query

        raw = socket.create_connection((host, port), timeout=10)
        raw.settimeout(10)
        context = ssl.create_default_context()
        sock = context.wrap_socket(raw, server_hostname=host)
        with self._socket_lock:
            if not self._running:
                sock.close()
                return False
            self._socket = sock

        key = base64.b64encode(os.urandom(16)).decode('ascii')
        request = (
            f'GET {path} HTTP/1.1\r\n'
            f'Host: {host}\r\n'
            'Upgrade: websocket\r\n'
            'Connection: Upgrade\r\n'
            'Sec-WebSocket-Version: 13\r\n'
            f'Sec-WebSocket-Key: {key}\r\n'
            f'User-Agent: EasyPrinter-fnOS-Shadow/{self.version or "unknown"}\r\n'
            '\r\n'
        ).encode('ascii')
        sock.sendall(request)
        header, remainder = self._read_http_header(sock)
        self._validate_handshake(header, key)

        auth = {
            'type': 'auth',
            'device_id': self.device_id,
            'client_token': self.client_token,
            'client': 'fnos',
            'version': self.version,
        }
        if self.client_session_id:
            auth['client_session_id'] = self.client_session_id
        self._send_frame(sock, 0x1, json.dumps(
            auth, separators=(',', ':'), ensure_ascii=False
        ).encode('utf-8'))

        buffer = bytearray(remainder)
        auth_deadline = time.monotonic() + self.AUTH_TIMEOUT_SECONDS
        authenticated_this_connection = False
        sock.settimeout(self.SOCKET_TICK_SECONDS)

        while self._running:
            now = time.monotonic()
            if not self._authenticated and now >= auth_deadline:
                raise RuntimeError('WebSocket authentication health timeout')
            self._tick_health(sock, now)

            try:
                frame = self._read_frame(sock, buffer)
            except socket.timeout:
                continue
            if frame is None:
                return authenticated_this_connection

            opcode, payload = frame
            if opcode == 0x8:
                return authenticated_this_connection
            if opcode == 0x9:
                # Gateway control ping proves the downstream path is alive; the
                # application-level ping below verifies the return path too.
                self._send_frame(sock, 0xA, payload[:125])
                continue
            if opcode == 0xA:
                continue
            if opcode != 0x1:
                continue

            try:
                message = json.loads(payload.decode('utf-8'))
            except Exception:
                continue
            if not isinstance(message, dict):
                continue
            protocol = str(message.get('protocol') or '')
            if protocol and protocol != 'job-wakeup-v1':
                continue
            message_type = str(message.get('type') or '')

            if message_type == 'auth_ok':
                self._authenticated = True
                self._set_health_state(False)
                authenticated_this_connection = True
                self._health_ping_outstanding = False
                self._health_pong_deadline = 0.0
                self._next_health_ping_at = time.monotonic()
                logger.info(
                    'Cloud WebSocket shadow authenticated; Stage2A health probe pending; '
                    'HTTP polling remains active'
                )
                self._tick_health(sock)
            elif message_type == 'auth_error':
                raise RuntimeError('WebSocket authentication rejected')
            elif message_type == 'pong' and self._authenticated:
                self._accept_health_pong()
            elif message_type == 'ping' and self._authenticated:
                self._send_json_control(sock, 'pong')
            elif message_type == 'job_available' and self._authenticated:
                try:
                    self.on_wake()
                except Exception as exc:
                    logger.warning('Cloud WebSocket wake callback failed: %s', exc)
            elif message_type == 'preview_available' and self._authenticated:
                # Hint only: no payload, URL, ownership or state is interpreted.
                if self.on_preview_wake:
                    try:
                        self.on_preview_wake()
                    except Exception as exc:
                        logger.warning('Cloud WebSocket preview wake callback failed: %s', exc)

            self._tick_health(sock)

        return authenticated_this_connection

    def _tick_health(self, sock, now=None):
        if not self._authenticated:
            return
        now = time.monotonic() if now is None else now
        if self._health_ping_outstanding:
            if now >= self._health_pong_deadline:
                self._set_health_state(False)
                raise RuntimeError('WebSocket health pong timeout')
            return
        if now < self._next_health_ping_at:
            return

        self._send_json_control(sock, 'ping')
        self._health_ping_outstanding = True
        self._health_pong_deadline = now + self.HEALTH_PONG_TIMEOUT_SECONDS
        self._next_health_ping_at = now + self.HEALTH_PING_INTERVAL_SECONDS

    def _accept_health_pong(self):
        if not self._health_ping_outstanding:
            return
        self._health_ping_outstanding = False
        self._health_pong_deadline = 0.0
        self._next_health_ping_at = time.monotonic() + self.HEALTH_PING_INTERVAL_SECONDS
        first_healthy = not self._healthy
        self._set_health_state(True)
        if first_healthy:
            logger.info(
                'Cloud WebSocket Stage2A health confirmed; '
                'Stage2B adaptive HTTP fallback eligible'
            )

    def _send_json_control(self, sock, message_type):
        payload = json.dumps({
            'type': str(message_type),
            'protocol': 'job-wakeup-v1',
        }, separators=(',', ':')).encode('utf-8')
        self._send_frame(sock, 0x1, payload)

    @staticmethod
    def _read_http_header(sock):
        data = bytearray()
        while b'\r\n\r\n' not in data:
            chunk = sock.recv(4096)
            if not chunk:
                raise RuntimeError('WebSocket handshake closed')
            data.extend(chunk)
            if len(data) > 16384:
                raise RuntimeError('WebSocket handshake too large')
        marker = data.index(b'\r\n\r\n') + 4
        return bytes(data[:marker]), bytes(data[marker:])

    @staticmethod
    def _validate_handshake(header, key):
        lines = header.decode('iso-8859-1').split('\r\n')
        if not lines or ' 101 ' not in lines[0]:
            raise RuntimeError('WebSocket upgrade rejected')
        headers = {}
        for line in lines[1:]:
            if ':' not in line:
                continue
            name, value = line.split(':', 1)
            headers[name.strip().lower()] = value.strip()
        expected = base64.b64encode(hashlib.sha1(
            (key + '258EAFA5-E914-47DA-95CA-C5AB0DC85B11').encode('ascii')
        ).digest()).decode('ascii')
        if headers.get('upgrade', '').lower() != 'websocket':
            raise RuntimeError('Invalid WebSocket Upgrade header')
        if 'upgrade' not in headers.get('connection', '').lower():
            raise RuntimeError('Invalid WebSocket Connection header')
        if headers.get('sec-websocket-accept', '') != expected:
            raise RuntimeError('Invalid WebSocket accept hash')

    @classmethod
    def _read_frame(cls, sock, buffer):
        cls._fill(sock, buffer, 2)
        b0, b1 = buffer[0], buffer[1]
        fin = bool(b0 & 0x80)
        opcode = b0 & 0x0F
        masked = bool(b1 & 0x80)
        length = b1 & 0x7F
        pos = 2
        if masked:
            raise RuntimeError('Server sent masked WebSocket frame')
        if length == 126:
            cls._fill(sock, buffer, pos + 2)
            length = struct.unpack('!H', bytes(buffer[pos:pos + 2]))[0]
            pos += 2
        elif length == 127:
            cls._fill(sock, buffer, pos + 8)
            length = struct.unpack('!Q', bytes(buffer[pos:pos + 8]))[0]
            pos += 8
        if length > 64 * 1024:
            raise RuntimeError('WebSocket frame too large')
        cls._fill(sock, buffer, pos + length)
        payload = bytes(buffer[pos:pos + length])
        del buffer[:pos + length]
        if not fin and opcode != 0x0:
            raise RuntimeError('Fragmented gateway frame not supported')
        return opcode, payload

    @staticmethod
    def _fill(sock, buffer, required):
        while len(buffer) < required:
            chunk = sock.recv(max(4096, required - len(buffer)))
            if not chunk:
                raise RuntimeError('WebSocket connection closed')
            buffer.extend(chunk)
            if len(buffer) > 256 * 1024:
                raise RuntimeError('WebSocket receive buffer too large')

    @staticmethod
    def _send_frame(sock, opcode, payload):
        payload = bytes(payload or b'')
        if len(payload) > 64 * 1024:
            raise RuntimeError('WebSocket client frame too large')
        first = 0x80 | (opcode & 0x0F)
        size = len(payload)
        if size <= 125:
            header = bytes((first, 0x80 | size))
        elif size <= 0xFFFF:
            header = bytes((first, 0x80 | 126)) + struct.pack('!H', size)
        else:
            header = bytes((first, 0x80 | 127)) + struct.pack('!Q', size)
        mask = os.urandom(4)
        masked = bytes(value ^ mask[index % 4] for index, value in enumerate(payload))
        sock.sendall(header + mask + masked)

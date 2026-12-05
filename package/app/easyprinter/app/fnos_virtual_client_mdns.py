"""Reliable fnOS discovery responder for EasyPrinter Virtual Client V2.

This is a narrow compatibility responder for ``_easyprinter-share._tcp.local``.
It supplements (does not replace) the existing Avahi publication.  It never
handles pairing, tokens, uploads, CUPS or printing.  The reply deliberately
puts PTR + SRV + TXT + A into one packet because the released Windows client
accepts that complete form reliably even when an Avahi answer is split.
"""

import atexit
import logging
import os
import re
import socket
import struct
import subprocess
import threading
import time

import config
from cloud_identity import cloud_identity


logger = logging.getLogger('easyprinter.virtual-client-mdns')
_SERVICE_NAME = '_easyprinter-share._tcp.local'
_GROUP = '224.0.0.251'
_MDNS_PORT = 5353
_TTL = 120


def _safe_label(value, fallback='easyprinter'):
    text = re.sub(r'[^A-Za-z0-9-]+', '-', str(value or '')).strip('-').lower()
    return text[:50] or fallback


def _encode_name(name):
    output = bytearray()
    for label in str(name or '').strip('.').split('.'):
        raw = label.encode('utf-8')[:63]
        if raw:
            output.append(len(raw))
            output.extend(raw)
    output.append(0)
    return bytes(output)


def _decode_name(packet, offset):
    if offset < 0 or offset >= len(packet):
        raise ValueError('invalid DNS name offset')
    labels = []
    cursor = offset
    return_offset = None
    jumps = 0
    while cursor < len(packet):
        length = packet[cursor]
        if length == 0:
            cursor += 1
            if return_offset is None:
                return_offset = cursor
            break
        if length & 0xC0 == 0xC0:
            if cursor + 1 >= len(packet) or jumps >= 20:
                raise ValueError('invalid DNS compression pointer')
            pointer = ((length & 0x3F) << 8) | packet[cursor + 1]
            if pointer >= len(packet):
                raise ValueError('DNS compression pointer out of range')
            if return_offset is None:
                return_offset = cursor + 2
            cursor = pointer
            jumps += 1
            continue
        if length & 0xC0:
            raise ValueError('unsupported DNS label encoding')
        cursor += 1
        if cursor + length > len(packet):
            raise ValueError('truncated DNS label')
        labels.append(packet[cursor:cursor + length].decode('utf-8', 'replace'))
        cursor += length
    return '.'.join(labels), (return_offset if return_offset is not None else cursor)


def _is_easyprinter_query(packet):
    if len(packet) < 12:
        return False
    try:
        flags = struct.unpack_from('!H', packet, 2)[0]
        if flags & 0x8000:  # never answer another mDNS response
            return False
        question_count = struct.unpack_from('!H', packet, 4)[0]
        offset = 12
        for _ in range(question_count):
            name, offset = _decode_name(packet, offset)
            if offset + 4 > len(packet):
                return False
            qtype, _qclass = struct.unpack_from('!HH', packet, offset)
            offset += 4
            if name.rstrip('.').lower() == _SERVICE_NAME and qtype in (12, 255):
                return True
    except Exception:
        return False
    return False


def _txt_rdata(items):
    output = bytearray()
    for item in items:
        raw = str(item or '').encode('utf-8')[:255]
        output.append(len(raw))
        output.extend(raw)
    return bytes(output)


def _rr(name, record_type, record_class, ttl, rdata):
    return (
        _encode_name(name)
        + struct.pack('!HHIH', int(record_type), int(record_class), int(ttl), len(rdata))
        + rdata
    )


def _local_ipv4s():
    values = []
    try:
        result = subprocess.run(
            ['hostname', '-I'], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, timeout=3, check=False)
        for token in (result.stdout or '').split():
            if ':' in token or token.startswith('127.') or token.startswith('169.254.'):
                continue
            try:
                socket.inet_aton(token)
            except OSError:
                continue
            if token not in values:
                values.append(token)
    except Exception:
        pass
    if values:
        return values
    try:
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            probe.connect(('8.8.8.8', 53))
            value = probe.getsockname()[0]
            if value and not value.startswith('127.'):
                values.append(value)
        finally:
            probe.close()
    except Exception:
        pass
    return values or ['127.0.0.1']


def _build_discovery_response(service, address):
    device_id = str(cloud_identity.device_id or '').strip()
    suffix = re.sub(r'[^A-Za-z0-9]+', '', device_id)[-8:] or 'FNOS'
    instance = 'EasyPrinter-fnOS-{}.{}'.format(suffix, _SERVICE_NAME)
    host = '{}.local'.format(_safe_label('easyprinter-' + suffix, 'easyprinter-fnos'))
    port = int(getattr(config, 'WEB_PORT', 6310) or 6310)
    device_name = str(service.device_name() or 'EasyPrinter fnOS')[:100]

    records = [
        _rr(_SERVICE_NAME, 12, 1, _TTL, _encode_name(instance)),
        _rr(instance, 33, 0x8001, _TTL,
            struct.pack('!HHH', 0, 0, port) + _encode_name(host)),
        _rr(instance, 16, 0x8001, _TTL, _txt_rdata([
            'txtvers=1',
            'protocol=2',
            'device_id=' + device_id,
            'device_name=' + device_name,
            'api=/api/virtual-client',
            'pairing=required',
            'product=EasyPrinter-fnOS',
        ])),
        _rr(host, 1, 0x8001, _TTL, socket.inet_aton(address)),
    ]
    # QR=1, AA=1. qd=0, all four records live in the answer section.
    return struct.pack('!HHHHHH', 0, 0x8400, 0, len(records), 0, 0) + b''.join(records)


class VirtualClientMdnsResponder:
    def __init__(self, service):
        self.service = service
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = None
        self._socket = None
        self._running = False
        self._bind_ok = False
        self._last_error = ''
        self._queries_seen = 0
        self._replies_sent = 0
        self._last_reply_at = 0.0
        self._started_at = 0.0

    def _open_socket(self):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if hasattr(socket, 'SO_REUSEPORT'):
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
            except OSError:
                pass
        sock.settimeout(1.0)
        sock.bind(('', _MDNS_PORT))

        joined = False
        for ip in _local_ipv4s():
            if ip.startswith('127.'):
                continue
            try:
                membership = socket.inet_aton(_GROUP) + socket.inet_aton(ip)
                sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, membership)
                joined = True
            except OSError:
                continue
        if not joined:
            membership = socket.inet_aton(_GROUP) + socket.inet_aton('0.0.0.0')
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, membership)
        return sock

    def _send_complete_reply(self, sock, peer):
        addresses = [ip for ip in _local_ipv4s() if not ip.startswith('127.')]
        if not addresses:
            addresses = ['127.0.0.1']

        # Unicast first.  This is especially useful with strict host firewalls
        # because it is a reply to the Windows client's own discovery query.
        unicast_address = addresses[0]
        response = _build_discovery_response(self.service, unicast_address)
        sent = False
        try:
            sock.sendto(response, (peer[0], int(peer[1])))
            sent = True
        except OSError as exc:
            logger.debug('Virtual Client mDNS unicast reply failed for %s: %s', peer, exc)

        # Also send a standards-compatible multicast response.  On Windows,
        # several applications may share UDP 5353; multicast delivery reaches
        # every socket that joined the group whereas a shared-port unicast can
        # be consumed by another mDNS stack.  The Windows client already
        # deduplicates by device_id, so dual delivery cannot create two devices.
        for ip in addresses:
            if ip.startswith('127.'):
                continue
            try:
                sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(ip))
                response = _build_discovery_response(self.service, ip)
                sock.sendto(response, (_GROUP, _MDNS_PORT))
                sent = True
            except OSError as exc:
                logger.debug('Virtual Client mDNS multicast reply failed on %s: %s', ip, exc)
        return sent

    def _run(self):
        try:
            sock = self._open_socket()
            with self._lock:
                self._socket = sock
                self._bind_ok = True
                self._running = True
                self._last_error = ''
                self._started_at = time.time()
            logger.info('Virtual Client native mDNS responder listening on UDP %s', _MDNS_PORT)
        except Exception as exc:
            with self._lock:
                self._socket = None
                self._bind_ok = False
                self._running = False
                self._last_error = str(exc)[:300]
            # Avahi remains active even when the compatibility listener cannot
            # share port 5353, so this failure must never stop the print service.
            logger.warning('Virtual Client native mDNS responder could not bind UDP %s: %s',
                           _MDNS_PORT, exc)
            return

        try:
            while not self._stop.is_set():
                try:
                    packet, peer = sock.recvfrom(9000)
                except socket.timeout:
                    continue
                except OSError as exc:
                    if self._stop.is_set():
                        break
                    with self._lock:
                        self._last_error = str(exc)[:300]
                    continue
                if not _is_easyprinter_query(packet):
                    continue
                with self._lock:
                    self._queries_seen += 1
                try:
                    if self._send_complete_reply(sock, peer):
                        with self._lock:
                            self._replies_sent += 1
                            self._last_reply_at = time.time()
                            self._last_error = ''
                except Exception as exc:
                    with self._lock:
                        self._last_error = str(exc)[:300]
                    logger.warning('Virtual Client mDNS response failed for %s: %s', peer, exc)
        finally:
            try:
                sock.close()
            except Exception:
                pass
            with self._lock:
                self._socket = None
                self._running = False

    def start(self):
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return True
            self._stop.clear()
            thread = threading.Thread(
                target=self._run,
                name='easyprinter-virtual-client-mdns',
                daemon=True,
            )
            self._thread = thread
            thread.start()
        return True

    def stop(self):
        self._stop.set()
        with self._lock:
            sock = self._socket
            thread = self._thread
        if sock is not None:
            try:
                sock.close()
            except Exception:
                pass
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.5)
        with self._lock:
            self._thread = None
            self._socket = None
            self._running = False

    def restart(self):
        self.stop()
        time.sleep(0.05)
        return self.start()

    def status(self):
        with self._lock:
            return {
                'running': bool(self._running),
                'bind_ok': bool(self._bind_ok),
                'service_type': _SERVICE_NAME,
                'udp_port': _MDNS_PORT,
                'api_port': int(getattr(config, 'WEB_PORT', 6310) or 6310),
                'addresses': [ip for ip in _local_ipv4s() if not ip.startswith('127.')],
                'queries_seen': int(self._queries_seen),
                'replies_sent': int(self._replies_sent),
                'last_reply_at': float(self._last_reply_at or 0),
                'started_at': float(self._started_at or 0),
                'last_error': str(self._last_error or ''),
                'avahi_service_file': os.path.exists('/etc/avahi/services/easyprinter-virtual-client.service'),
            }


def attach_virtual_client_mdns(service):
    responder = VirtualClientMdnsResponder(service)
    service.mdns_responder = responder
    atexit.register(responder.stop)
    return responder

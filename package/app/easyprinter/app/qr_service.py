import qrcode
from io import BytesIO
import socket
import logging
import os

logger = logging.getLogger(__name__)


def get_local_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(1)
        s.connect(('8.8.8.8', 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        try:
            result = os.popen('hostname -I 2>/dev/null').read().strip()
            ips = result.split()
            for ip in ips:
                if not ip.startswith('127.') and ':' not in ip:
                    return ip
        except Exception:
            pass
        return '127.0.0.1'


def generate_qr_image(data, size=8):
    qr = qrcode.QRCode(
        version=1,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=size,
        border=2,
    )
    qr.add_data(data)
    qr.make(fit=True)
    img = qr.make_image(fill_color='#1A1A2E', back_color='white')
    buf = BytesIO()
    img.save(buf, format='PNG')
    buf.seek(0)
    return buf.getvalue()


def get_mobile_upload_url(port=6310):
    ip = get_local_ip()
    return f'http://{ip}:{port}/upload'


def get_admin_url(port=6310):
    ip = get_local_ip()
    return f'http://{ip}:{port}/'

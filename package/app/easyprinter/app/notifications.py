import logging
import threading
import json
import urllib.parse
import requests

logger = logging.getLogger(__name__)


class NotificationManager:
    def __init__(self):
        self._lock = threading.Lock()

    def _get_config(self):
        try:
            import config
            return config.load_config()
        except Exception:
            return {}

    def _send_bark(self, title, body, config):
        server = config.get('bark_server', 'https://api.day.app').rstrip('/')
        key = config.get('bark_key', '').strip()
        if not key:
            return False, 'Bark key not configured'
        sound = config.get('bark_sound', 'alarm')
        group = config.get('bark_group', 'EasyPrinter')
        url = f"{server}/{key}/{urllib.parse.quote(title)}/{urllib.parse.quote(body)}"
        params = {
            'sound': sound,
            'group': group,
            'level': 'active',
        }
        try:
            r = requests.get(url, params=params, timeout=10)
            if r.status_code == 200:
                try:
                    data = r.json()
                    if data.get('code') == 200:
                        return True, 'sent'
                    return False, f"Bark returned code {data.get('code')}"
                except Exception:
                    return True, 'sent'
            return False, f"HTTP {r.status_code}"
        except Exception as e:
            return False, str(e)

    def _send_pushdeer(self, title, body, config):
        server = config.get('pushdeer_server', 'https://api2.pushdeer.com').rstrip('/')
        key = config.get('pushdeer_key', '').strip()
        if not key:
            return False, 'PushDeer key not configured'
        url = f"{server}/message/push"
        data = {
            'pushkey': key,
            'text': title,
            'desp': body,
            'type': 'text',
        }
        try:
            r = requests.post(url, data=data, timeout=10)
            if r.status_code == 200:
                try:
                    res = r.json()
                    if res.get('code') == 0:
                        return True, 'sent'
                    return False, f"PushDeer error: {res.get('error', 'unknown')}"
                except Exception:
                    return True, 'sent'
            return False, f"HTTP {r.status_code}"
        except Exception as e:
            return False, str(e)

    def _send_serverchan(self, title, body, config):
        key = config.get('serverchan_key', '').strip()
        if not key:
            return False, 'ServerChan key not configured'
        url = f"https://sctapi.ftqq.com/{key}.send"
        data = {
            'title': title,
            'desp': body,
        }
        try:
            r = requests.post(url, data=data, timeout=10)
            if r.status_code == 200:
                try:
                    res = r.json()
                    if res.get('code') == 0:
                        return True, 'sent'
                    return False, f"ServerChan error: {res.get('message', 'unknown')}"
                except Exception:
                    return True, 'sent'
            return False, f"HTTP {r.status_code}"
        except Exception as e:
            return False, str(e)

    def send(self, title, body, channels=None):
        config = self._get_config()
        results = {}
        if channels is None:
            channels = []
            if config.get('bark_enabled', False):
                channels.append('bark')
            if config.get('pushdeer_enabled', False):
                channels.append('pushdeer')
            if config.get('serverchan_enabled', False):
                channels.append('serverchan')

        if not channels:
            return {'sent': False, 'results': results, 'reason': 'no channels enabled'}

        for ch in channels:
            try:
                if ch == 'bark':
                    ok, msg = self._send_bark(title, body, config)
                elif ch == 'pushdeer':
                    ok, msg = self._send_pushdeer(title, body, config)
                elif ch == 'serverchan':
                    ok, msg = self._send_serverchan(title, body, config)
                else:
                    ok, msg = False, f'unknown channel {ch}'
                results[ch] = {'success': ok, 'message': msg}
                logger.info(f"Notification via {ch}: {'OK' if ok else 'FAIL'} - {msg}")
            except Exception as e:
                results[ch] = {'success': False, 'message': str(e)}
                logger.error(f"Notification {ch} exception: {e}")

        any_ok = any(r.get('success') for r in results.values())
        return {'sent': any_ok, 'results': results}

    def test_channel(self, channel):
        title = 'EasyPrinter 测试通知'
        body = '这是一条来自易打印服务器的测试消息。如果您收到此消息，说明通知推送配置正确。'
        return self.send(title, body, channels=[channel])


notification_mgr = NotificationManager()

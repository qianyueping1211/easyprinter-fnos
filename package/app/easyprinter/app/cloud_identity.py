import json
import os
import secrets
import threading
import uuid

import config


class CloudIdentity:
    """Persistent fnOS cloud identity.

    device_id and client_token live under /data so container/image upgrades keep
    the same cloud device. client_session_id is process-scoped on purpose: the
    cloud API uses it to recover jobs abandoned by a crashed/restarted client.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self.directory = os.path.join(config.DATA_DIR, 'cloud')
        self.path = os.path.join(self.directory, 'identity.json')
        self.data = self._load_or_create()
        self.client_session_id = str(uuid.uuid4())

    def _new_identity(self):
        raw_uuid = uuid.uuid4()
        token = secrets.token_urlsafe(32)
        while len(token) < 43:
            token += secrets.token_urlsafe(8)
        return {
            'device_uuid': str(raw_uuid),
            'device_id': 'DEV-FNOS-' + raw_uuid.hex[:16].upper(),
            'client_token': token,
            'registered': False,
        }

    def _load_or_create(self):
        os.makedirs(self.directory, mode=0o700, exist_ok=True)
        try:
            with open(self.path, 'r', encoding='utf-8') as handle:
                data = json.load(handle)
            if (isinstance(data, dict) and data.get('device_id')
                    and data.get('device_uuid') and len(str(data.get('client_token', ''))) >= 43):
                return data
        except Exception:
            pass
        data = self._new_identity()
        self._save(data)
        return data

    def _save(self, data=None):
        with self._lock:
            if data is not None:
                self.data = data
            os.makedirs(self.directory, mode=0o700, exist_ok=True)
            tmp = self.path + '.tmp'
            with open(tmp, 'w', encoding='utf-8') as handle:
                json.dump(self.data, handle, ensure_ascii=False, indent=2)
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.path)

    @property
    def device_id(self):
        return str(self.data['device_id'])

    @property
    def device_uuid(self):
        return str(self.data['device_uuid'])

    @property
    def client_token(self):
        return str(self.data['client_token'])

    @property
    def registered(self):
        return bool(self.data.get('registered'))

    def mark_registered(self):
        if not self.registered:
            self.data['registered'] = True
            self._save()


cloud_identity = CloudIdentity()

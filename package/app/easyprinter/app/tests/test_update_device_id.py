import json
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from unittest import mock

APP_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP_DIR))

# Keep this regression suite runnable on a bare setup-python runner.  The
# production module only needs these imports to exist at import time; network
# access is replaced by fakes in the tests below.
if 'flask' not in sys.modules:
    flask_stub = types.ModuleType('flask')
    flask_stub.jsonify = lambda value: value
    sys.modules['flask'] = flask_stub

if 'requests' not in sys.modules:
    requests_stub = types.ModuleType('requests')

    def _unexpected_get(*_args, **_kwargs):
        raise AssertionError('device_id regression tests must not perform network I/O')

    requests_stub.get = _unexpected_get
    sys.modules['requests'] = requests_stub

import fnos_update_manager as update


TARGET_DEVICE = 'DEV-FNOS-93BB4644745F4B2D'


class DeviceIdUrlTests(unittest.TestCase):
    def test_stable_url_appends_device_id(self):
        url = 'https://api.ccwl.net.cn/api/v1/fnos/updates/latest?channel=stable'
        out = update._append_device_id_to_url(url, TARGET_DEVICE)
        query = parse_qs(urlsplit(out).query, keep_blank_values=True)
        self.assertEqual(query['channel'], ['stable'])
        self.assertEqual(query['device_id'], [TARGET_DEVICE])

    def test_existing_query_params_are_preserved(self):
        url = 'https://api.ccwl.net.cn/api/v1/fnos/updates/latest?channel=stable&extra=1'
        out = update._append_device_id_to_url(url, TARGET_DEVICE)
        query = parse_qs(urlsplit(out).query, keep_blank_values=True)
        self.assertEqual(query['channel'], ['stable'])
        self.assertEqual(query['extra'], ['1'])
        self.assertEqual(query['device_id'], [TARGET_DEVICE])

    def test_device_id_is_url_encoded(self):
        url = 'https://api.ccwl.net.cn/api/v1/fnos/updates/latest?channel=stable'
        out = update._append_device_id_to_url(url, 'DEV FNOS/test&id=1')
        self.assertIn('device_id=DEV+FNOS%2Ftest%26id%3D1', out)

    def test_existing_device_id_is_replaced_not_duplicated(self):
        url = 'https://api.ccwl.net.cn/api/v1/fnos/updates/latest?channel=stable&device_id=OLD'
        out = update._append_device_id_to_url(url, TARGET_DEVICE)
        query = parse_qs(urlsplit(out).query, keep_blank_values=True)
        self.assertEqual(query['device_id'], [TARGET_DEVICE])

    def test_missing_device_id_keeps_original_url(self):
        url = 'https://api.ccwl.net.cn/api/v1/fnos/updates/latest?channel=stable'
        self.assertEqual(update._append_device_id_to_url(url, ''), url)
        self.assertEqual(update._append_device_id_to_url(url, None), url)


class DeviceIdIdentityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.identity = Path(self.tmp.name) / 'cloud' / 'identity.json'
        self.identity.parent.mkdir(parents=True, exist_ok=True)

    def _identity_patch(self):
        return mock.patch.object(update, 'IDENTITY_PATH', str(self.identity))

    def test_reads_only_existing_persistent_device_id(self):
        self.identity.write_text(json.dumps({
            'device_id': TARGET_DEVICE,
            'device_uuid': 'uuid-must-not-be-sent',
            'client_token': 'secret-token-must-not-be-sent',
            'registered': True,
        }), encoding='utf-8')
        with self._identity_patch():
            self.assertEqual(update._read_device_id(), TARGET_DEVICE)

    def test_missing_identity_returns_empty_without_creating_file(self):
        with self._identity_patch():
            self.assertEqual(update._read_device_id(), '')
        self.assertFalse(self.identity.exists())

    def test_invalid_identity_returns_empty(self):
        self.identity.write_text('{not-json', encoding='utf-8')
        with self._identity_patch():
            self.assertEqual(update._read_device_id(), '')


class ManagerRequestTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.identity = root / 'cloud' / 'identity.json'
        self.identity.parent.mkdir(parents=True, exist_ok=True)

        path_values = {
            'UPDATE_ROOT': root / 'update',
            'DOWNLOAD_DIR': root / 'downloads',
            'BACKUP_DIR': root / 'backups',
            'STAGING_DIR': root / 'staging',
            'STATE_PATH': root / 'state.json',
            'DOCKER_RESULT_PATH': root / 'docker-result.json',
            'DOCKER_REQUEST_PATH': root / 'docker-request.request',
            'IDENTITY_PATH': self.identity,
        }
        for name, value in path_values.items():
            patcher = mock.patch.object(update, name, str(value))
            patcher.start()
            self.addCleanup(patcher.stop)

        env = mock.patch.dict(os.environ, {
            'EASYPRINTER_VERSION': '1.8.0',
            'EASYPRINTER_UPDATE_CHANNEL': 'stable',
            'EASYPRINTER_CLOUD_API_URL': 'https://api.ccwl.net.cn',
            'EASYPRINTER_FNOS_UPDATE_URL': '',
            'EASYPRINTER_AUTO_HOTFIX': 'false',
            'EASYPRINTER_AUTO_DOCKER_UPDATE': 'false',
        }, clear=False)
        env.start()
        self.addCleanup(env.stop)

        self.base = types.SimpleNamespace(
            cloud_client=types.SimpleNamespace(status=lambda: {}),
            cups_mgr=types.SimpleNamespace(get_jobs=lambda **_kwargs: []),
        )

    def _write_identity(self):
        self.identity.write_text(json.dumps({
            'device_id': TARGET_DEVICE,
            'device_uuid': 'uuid-must-not-be-sent',
            'client_token': 'secret-token-must-not-be-sent',
            'registered': True,
        }), encoding='utf-8')

    def test_check_sends_device_id_and_no_other_identity_fields(self):
        self._write_identity()
        manager = update.FnosUpdateManager(self.base)
        seen = []

        def fake_request(url):
            seen.append(url)
            return {'available': False, 'version': '1.8.0'}

        manager._request_json = fake_request
        manager.check(force=True)

        self.assertEqual(len(seen), 1)
        query = parse_qs(urlsplit(seen[0]).query, keep_blank_values=True)
        self.assertEqual(query['channel'], ['stable'])
        self.assertEqual(query['device_id'], [TARGET_DEVICE])
        self.assertNotIn('client_token', seen[0])
        self.assertNotIn('device_uuid', seen[0])
        self.assertNotIn('secret-token-must-not-be-sent', seen[0])

    def test_check_without_identity_keeps_legacy_request(self):
        manager = update.FnosUpdateManager(self.base)
        seen = []
        manager._request_json = lambda url: seen.append(url) or {'available': False}
        manager.check(force=True)
        self.assertEqual(seen, [manager.manifest_url])

    def test_custom_manifest_url_keeps_query_and_replaces_device_id(self):
        self._write_identity()
        custom = (
            'https://api.ccwl.net.cn/api/v1/fnos/updates/latest'
            '?channel=stable&extra=1&device_id=OLD'
        )
        with mock.patch.dict(os.environ, {'EASYPRINTER_FNOS_UPDATE_URL': custom}, clear=False):
            manager = update.FnosUpdateManager(self.base)
        query = parse_qs(urlsplit(manager._manifest_request_url()).query, keep_blank_values=True)
        self.assertEqual(query['channel'], ['stable'])
        self.assertEqual(query['extra'], ['1'])
        self.assertEqual(query['device_id'], [TARGET_DEVICE])


if __name__ == '__main__':
    unittest.main(verbosity=2)

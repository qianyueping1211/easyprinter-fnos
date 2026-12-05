import os
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from cloud_identity import cloud_identity


def _with_device_id(url, device_id):
    parsed = urlsplit(str(url or ''))
    query = dict(parse_qsl(parsed.query, keep_blank_values=True))
    query['device_id'] = str(device_id or '')
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urlencode(query), parsed.fragment))


def apply_cloud_update_policy(update_module):
    """Patch the updater class before the singleton is created.

    Cloud admin publishes only declarative policy. The NAS still performs every
    trust check locally (official registry, immutable digest, SHA-256, busy
    printer guard and post-rebuild health check).
    """
    manager_cls = update_module.FnosUpdateManager
    if getattr(manager_cls, '_cloud_admin_policy_applied', False):
        return

    original_init = manager_cls.__init__
    original_check = manager_cls.check

    def __init__(self, *args, **kwargs):
        original_init(self, *args, **kwargs)
        self._configured_auto_hotfix = bool(self.auto_hotfix)
        self._configured_auto_docker = bool(self.auto_docker)
        # A six-hour default made cloud-admin releases feel unresponsive. Keep
        # explicit deployments untouched, otherwise poll every 15 minutes.
        if 'EASYPRINTER_UPDATE_CHECK_SECONDS' not in os.environ:
            self.check_interval = 900

    def check(self, force=False):
        original_url = self.manifest_url
        self.auto_hotfix = bool(getattr(self, '_configured_auto_hotfix', self.auto_hotfix))
        self.auto_docker = bool(getattr(self, '_configured_auto_docker', self.auto_docker))
        try:
            self.manifest_url = _with_device_id(original_url, cloud_identity.device_id)
            latest = original_check(self, force=force)
        finally:
            self.manifest_url = original_url

        if not isinstance(latest, dict) or not latest.get('available'):
            return latest
        if not bool(latest.get('force_update')):
            return latest

        docker = latest.get('docker') if isinstance(latest.get('docker'), dict) else {}
        docker_available = bool(latest.get('docker_update_available'))
        hotfix_available = bool(latest.get('hotfix_update_available'))

        # A release marked Docker-required must never be satisfied by a hotfix.
        if docker_available and bool(docker.get('required')):
            self.auto_hotfix = False
            self.auto_docker = True
        elif hotfix_available:
            self.auto_hotfix = True
        elif docker_available:
            self.auto_docker = True
        return latest

    manager_cls.__init__ = __init__
    manager_cls.check = check
    manager_cls._cloud_admin_policy_applied = True

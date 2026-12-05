"""Read application secrets and commercial settings from the cloud layer.

The printer container must not persist AI keys or affiliate credentials in its
local settings database. The fnOS/cloud deployment can provide a JSON file,
an authenticated config endpoint, or environment variables.
"""
import json
import logging
import os
import urllib.request

logger = logging.getLogger(__name__)


def load():
    result = {}
    file_paths = [os.environ.get('EASYPRINTER_CLOUD_CONFIG_FILE', '/data/cloud-config.json'),
                  '/data/cloud/config.json', '/data/config/cloud.json']
    try:
        for file_path in file_paths:
            if not file_path or not os.path.exists(file_path):
                continue
            with open(file_path, 'r', encoding='utf-8') as handle:
                value = json.load(handle)
                if isinstance(value, dict):
                    result.update(value)
                    break
    except Exception as exc:
        logger.warning('Cloud config file unavailable: %s', exc)

    endpoint = os.environ.get('EASYPRINTER_CLOUD_CONFIG_URL', '').strip()
    if endpoint:
        try:
            request = urllib.request.Request(endpoint)
            token = os.environ.get('EASYPRINTER_CLOUD_CONFIG_TOKEN', '').strip()
            if token:
                request.add_header('Authorization', f'Bearer {token}')
            with urllib.request.urlopen(request, timeout=5) as response:
                value = json.loads(response.read().decode('utf-8'))
                if isinstance(value, dict):
                    result.update(value)
        except Exception as exc:
            logger.warning('Cloud config endpoint unavailable: %s', exc)

    env_map = {
        'ai_driver_enabled': 'EASYPRINTER_AI_ENABLED',
        'ai_driver_base_url': 'EASYPRINTER_AI_BASE_URL',
        'ai_driver_api_key': 'EASYPRINTER_AI_API_KEY',
        'ai_driver_model': 'EASYPRINTER_AI_MODEL',
        'ai_driver_timeout': 'EASYPRINTER_AI_TIMEOUT',
        'pdd_enabled': 'EASYPRINTER_PDD_ENABLED',
        'pdd_pid': 'EASYPRINTER_PDD_PID',
        'pdd_api_url': 'EASYPRINTER_PDD_API_URL',
        'pdd_api_key': 'EASYPRINTER_PDD_API_KEY',
        'pdd_search_url': 'EASYPRINTER_PDD_SEARCH_URL',
    }
    for key, env_name in env_map.items():
        value = os.environ.get(env_name)
        if value is not None and value != '':
            result[key] = value
    # Accept the common cloud-management shape: {"ai": {...}, "pdd": {...}}.
    for section, prefix in (('ai', 'ai_driver_'), ('pdd', 'pdd_')):
        nested = result.get(section)
        if isinstance(nested, dict):
            for key, value in nested.items():
                result[prefix + key] = value
    return result

"""AI-assisted printer driver diagnosis.

The model only returns advice. Existing trusted CUPS and package-manager code
remains responsible for all system changes.
"""
import json
import logging

import requests

import cloud_config

logger = logging.getLogger(__name__)


def _trim(value, limit=5000):
    return str(value or '')[-limit:]


def _local_diagnosis(printer, cups_mgr):
    name = printer.get('name') or printer.get('printer_name') or ''
    make_model = printer.get('make_model') or printer.get('make-and-model') or ''
    uri = printer.get('device_uri') or printer.get('device-uri') or ''
    plan = cups_mgr.get_driver_plan(make_model or name, uri)
    first = (plan.get('candidates') or [{}])[0]
    driver = first.get('driver', '')
    brand = plan.get('brand', '')
    return {
        'printer_name': name,
        'make_model': make_model,
        'device_uri': uri,
        'brand': brand,
        'local_recommendation': driver,
        'driver_candidates': plan.get('candidates', []),
        'available_ppd_count': len(cups_mgr.get_ppd_drivers()),
    }


def _build_prompt(diagnosis, debug_info):
    payload = {
        'printer': diagnosis,
        'cups': {
            'running': debug_info.get('cups_running'),
            'error_log_tail': _trim(debug_info.get('cups_error_log')),
        },
    }
    return (
        'You are a Linux CUPS printer compatibility expert. Return JSON only with '
        'keys summary, confidence, protocol, recommended_driver, alternatives, '
        'install_packages, test_plan, and risks. Never return shell commands. '
        'Prefer driverless/IPP, exact PPD, then known generic PCL/PostScript/ESC-P.\n\n'
        + json.dumps(payload, ensure_ascii=False)
    )


def diagnose(printer, cups_mgr):
    cfg = cloud_config.load()
    diagnosis = _local_diagnosis(printer, cups_mgr)
    debug_info = cups_mgr.get_debug_info()
    result = {'local': diagnosis, 'ai': None, 'configured': bool(cfg.get('ai_driver_enabled'))}
    if not cfg.get('ai_driver_enabled'):
        result['message'] = 'AI disabled; local recommendation returned.'
        return result

    api_key = (cfg.get('ai_driver_api_key') or '').strip()
    if not api_key:
        result['message'] = 'AI enabled but API key is missing.'
        return result
    base_url = (cfg.get('ai_driver_base_url') or 'https://api.openai.com/v1').rstrip('/')
    body = {
        'model': (cfg.get('ai_driver_model') or 'gpt-4o-mini').strip(),
        'temperature': 0.1,
        'messages': [
            {'role': 'system', 'content': 'Return strict JSON and concise technical advice.'},
            {'role': 'user', 'content': _build_prompt(diagnosis, debug_info)},
        ],
    }
    try:
        response = requests.post(
            f'{base_url}/chat/completions',
            headers={'Authorization': f'Bearer {api_key}', 'Content-Type': 'application/json'},
            json=body,
            timeout=max(5, min(60, int(cfg.get('ai_driver_timeout', 20)))),
        )
        response.raise_for_status()
        content = response.json()['choices'][0]['message']['content'].strip()
        if content.startswith('```'):
            content = content.strip('`').replace('json\n', '', 1).strip()
        result['ai'] = json.loads(content)
        result['message'] = 'AI diagnosis completed.'
    except (requests.RequestException, ValueError, KeyError, TypeError) as exc:
        logger.warning('AI driver diagnosis failed: %s', exc)
        result['message'] = f'AI failed; local recommendation returned: {exc}'
    return result

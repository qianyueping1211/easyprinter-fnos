import subprocess
import shutil
import time
import logging
import threading
import re
import os
import json
from urllib.parse import quote_plus, quote

logger = logging.getLogger(__name__)

CACHE_TTL = 300
_cache = {}
_cache_lock = threading.Lock()
HISTORY_PATH = os.path.join('/data', 'db', 'supplies_history.json')


def _load_history():
    try:
        with open(HISTORY_PATH, 'r', encoding='utf-8') as handle:
            return json.load(handle)
    except Exception:
        return {}


def _save_history(history):
    try:
        os.makedirs(os.path.dirname(HISTORY_PATH), exist_ok=True)
        tmp = HISTORY_PATH + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as handle:
            json.dump(history, handle, ensure_ascii=False)
        os.replace(tmp, HISTORY_PATH)
    except Exception as exc:
        logger.debug(f"supply history save skipped: {exc}")


def _page_yield(item):
    try:
        import config
        base = int(config.load_config().get('supplies_page_yield', 1200))
    except Exception:
        base = 1200
    name = f"{item.get('name', '')} {item.get('type', '')}".lower()
    if 'drum' in name or '感光' in name:
        return max(base, 10000)
    if 'fuser' in name or '定影' in name:
        return max(base, 20000)
    if 'waste' in name or '废' in name:
        return max(base, 5000)
    return base


def _recommendations(printer_name, item_name):
    # Direct products are supplied by the cloud affiliate endpoint.
    # Never show a keyword search page as a purchase recommendation.
    return []

def _enrich_supplies(printer_name, supplies):
    """Add forecast, status and purchase recommendation to raw readings."""
    now = time.time()
    history = _load_history()
    records = history.setdefault(printer_name, [])
    current = {str(item.get('name') or '耗材'): item.get('level_percent', -1)
               for item in supplies}
    if current:
        records.append({'timestamp': now, 'levels': current})
        history[printer_name] = records[-30:]
        _save_history(history)
    for item in supplies:
        pct = item.get('level_percent', -1)
        item['estimated_pages'] = -1
        item['days_remaining'] = -1
        item['status'] = 'unknown'
        item['status_label'] = '无法读取'
        if isinstance(pct, (int, float)) and pct >= 0:
            capacity = _page_yield(item)
            item['estimated_pages'] = int(capacity * pct / 100)
            if pct <= 10:
                item['status'], item['status_label'] = 'critical', '需要更换'
            elif pct <= 25:
                item['status'], item['status_label'] = 'warning', '即将用尽'
            else:
                item['status'], item['status_label'] = 'normal', '正常'
            name = str(item.get('name') or '耗材')
            previous = []
            for record in records[:-1]:
                old = record.get('levels', {}).get(name)
                if isinstance(old, (int, float)) and old > pct:
                    days = max((now - record.get('timestamp', now)) / 86400, 0.1)
                    previous.append((old - pct) / days)
            if previous:
                daily_loss = sum(previous) / len(previous)
                item['days_remaining'] = max(0, int(pct / daily_loss)) if daily_loss > 0 else -1
        item['recommendations'] = _recommendations(printer_name, item.get('name') or '打印耗材')
    return supplies


def _get_printer_uri_and_host(printer_name, cups_mgr=None):
    try:
        if cups_mgr:
            printers = cups_mgr.get_printers()
            for p in printers:
                if p.get('name') == printer_name:
                    uri = p.get('device_uri', '')
                    host = None
                    if uri.startswith('socket://') or uri.startswith('ipp://') or uri.startswith('http://') or uri.startswith('lpd://'):
                        m = re.match(r'^[a-z]+://([^/:]+)', uri)
                        if m:
                            host = m.group(1)
                    return uri, host, p
        return '', None, {}
    except Exception as e:
        logger.debug(f"_get_printer_uri_and_host error: {e}")
        return '', None, {}


def _split_ipp_values(raw):
    raw = str(raw or '').strip()
    if not raw:
        return []
    values = []
    for part in re.split(r'\s*,\s*(?=(?:[^\"]*\"[^\"]*\")*[^\"]*$)', raw):
        part = part.strip().strip('\"')
        if part:
            values.append(part)
    return values


def _read_via_ipp(printer_name, device_uri=''):
    """Read marker-* attributes through ipptool, never through pycups.

    Querying the local CUPS queue also works for many USB backends that expose
    marker data through CUPS. If marker attributes are unavailable the caller
    transparently continues to SNMP/vendor fallbacks.
    """
    if not shutil.which('ipptool'):
        return None
    uri = f"ipp://127.0.0.1:631/printers/{quote(str(printer_name), safe='')}"
    test = '''{
 OPERATION Get-Printer-Attributes
 GROUP operation-attributes-tag
 ATTR charset attributes-charset utf-8
 ATTR naturalLanguage attributes-natural-language zh-cn
 ATTR uri printer-uri $uri
 STATUS successful-ok
 DISPLAY marker-names
 DISPLAY marker-levels
 DISPLAY marker-colors
 DISPLAY marker-types
 DISPLAY marker-high-levels
 DISPLAY printer-state-message
 DISPLAY printer-state-reasons
}
'''
    try:
        result = subprocess.run(['ipptool', '-tv', uri, '-'], input=test, capture_output=True,
                                text=True, timeout=10,
                                env=dict(os.environ, LC_ALL='C', LANG='C', LANGUAGE='C'))
        if result.returncode != 0:
            logger.debug('ipptool marker query failed for %s: %s', printer_name,
                         (result.stderr or result.stdout or '')[:300])
            return None
        attrs = {}
        for line in result.stdout.splitlines():
            line = line.strip()
            match = re.match(r'^(marker-names|marker-levels|marker-colors|marker-types|marker-high-levels)\s+\([^)]*\)\s*=\s*(.*)$', line, re.I)
            if match:
                attrs.setdefault(match.group(1).lower(), []).extend(_split_ipp_values(match.group(2)))
        names = attrs.get('marker-names', [])
        levels = attrs.get('marker-levels', [])
        colors = attrs.get('marker-colors', [])
        types = attrs.get('marker-types', [])
        maxes = attrs.get('marker-high-levels', [])
        if not names:
            return None
        result_items = []
        for index, name in enumerate(names):
            level_match = re.search(r'-?\d+', levels[index]) if index < len(levels) else None
            max_match = re.search(r'\d+', maxes[index]) if index < len(maxes) else None
            level = int(level_match.group()) if level_match else -3
            maximum = int(max_match.group()) if max_match else 100
            pct = -1
            if level >= 0:
                pct = int(level * 100 / maximum) if maximum > 0 and maximum != 100 else min(level, 100)
            result_items.append({
                'name': str(name).strip(),
                'level_percent': max(-1, min(100, pct)) if pct >= 0 else -1,
                'level_raw': level,
                'max_capacity': maximum,
                'color': colors[index] if index < len(colors) else '',
                'type': types[index] if index < len(types) else '',
                'source': 'ipp',
                'low': pct >= 0 and pct <= 10,
            })
        return result_items or None
    except Exception as exc:
        logger.debug('IPP supplies read failed for %s: %s', printer_name, exc)
        return None


OID_SUPPLIES = {
    'name': '1.3.6.1.2.1.43.11.1.1.6.1',
    'level': '1.3.6.1.2.1.43.11.1.1.9.1',
    'max': '1.3.6.1.2.1.43.11.1.1.8.1',
    'type': '1.3.6.1.2.1.43.11.1.1.5.1',
    'color': '1.3.6.1.2.1.43.12.1.1.4.1',
    'description': '1.3.6.1.2.1.43.11.1.1.6',
}

PRINTER_SUPPLY_OID_BASE = '1.3.6.1.2.1.43.11.1.1'


def _snmp_walk(host, community='public', version='2c', oid=None, timeout=3):
    if not oid:
        return None
    try:
        cmd = ['snmpwalk', '-v', version, '-c', community, '-Oqv', '-t', '2', '-r', '1', host, oid]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        if r.returncode != 0:
            if version == '2c':
                return _snmp_walk(host, community, '1', oid, timeout)
            return None
        return r.stdout.strip()
    except subprocess.TimeoutExpired:
        logger.debug(f"SNMP timeout for {host}")
        return None
    except FileNotFoundError:
        return None
    except Exception as e:
        logger.debug(f"SNMP walk error: {e}")
        return None


def _snmp_get(host, community='public', version='2c', oid=None, timeout=3):
    if not oid:
        return None
    try:
        cmd = ['snmpget', '-v', version, '-c', community, '-Oqv', '-t', '2', '-r', '1', host, oid]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        if r.returncode != 0:
            if version == '2c':
                return _snmp_get(host, community, '1', oid, timeout)
            return None
        return r.stdout.strip()
    except subprocess.TimeoutExpired:
        return None
    except FileNotFoundError:
        return None
    except Exception:
        return None


def _parse_snmp_supply_line(line):
    line = line.strip()
    if not line:
        return None
    line = re.sub(r'^"?(.*?)"?$', r'\1', line)
    return line


def _read_via_snmp(host, community=None):
    if not host:
        return None
    if not community:
        try:
            import config
            cfg = config.load_config()
            community = cfg.get('snmp_community', 'public')
        except Exception:
            community = 'public'
    try:
        names_raw = _snmp_walk(host, community, oid=f'{PRINTER_SUPPLY_OID_BASE}.6')
        levels_raw = _snmp_walk(host, community, oid=f'{PRINTER_SUPPLY_OID_BASE}.9')
        maxes_raw = _snmp_walk(host, community, oid=f'{PRINTER_SUPPLY_OID_BASE}.8')
        if not names_raw:
            return None
        names = [_parse_snmp_supply_line(l) for l in names_raw.split('\n') if l.strip()]
        levels = []
        if levels_raw:
            for l in levels_raw.split('\n'):
                l = l.strip()
                if not l:
                    levels.append(-3)
                    continue
                m = re.search(r'(-?\d+)', l)
                levels.append(int(m.group(1)) if m else -3)
        maxes = []
        if maxes_raw:
            for l in maxes_raw.split('\n'):
                l = l.strip()
                m = re.search(r'(\d+)', l)
                maxes.append(int(m.group(1)) if m else -1)
        if not names:
            return None
        supplies = []
        for i, name in enumerate(names):
            lvl = levels[i] if i < len(levels) else -3
            mx = maxes[i] if i < len(maxes) else -1
            pct = -1
            if lvl == -3:
                pct = -1
            elif lvl == -2:
                pct = -1
            elif lvl >= 0:
                if mx > 0 and mx != 100:
                    pct = int(lvl * 100 / mx)
                elif lvl <= 100:
                    pct = lvl
                else:
                    pct = -1
            low = False
            if pct >= 0 and pct <= 10:
                low = True
            if name and ('cartridge' in name.lower() or 'toner' in name.lower() or
                         'ink' in name.lower() or 'drum' in name.lower() or
                         'fuser' in name.lower() or 'waste' in name.lower() or
                         'belt' in name.lower() or 'unit' in name.lower() or
                         'developer' in name.lower() or '成像' in name or
                         '粉' in name or '墨' in name or '鼓' in name or
                         '废' in name or '碳粉' in name):
                supplies.append({
                    'name': name,
                    'level_percent': max(-1, min(100, pct)) if pct >= 0 else -1,
                    'level_raw': lvl,
                    'max_capacity': mx,
                    'color': '',
                    'type': '',
                    'source': 'snmp',
                    'low': low,
                })
        return supplies if supplies else None
    except Exception as e:
        logger.debug(f"SNMP supplies read failed for {host}: {e}")
        return None


def _read_via_vendor(printer_name, device_uri=''):
    supplies = []
    uri_l = device_uri.lower()
    try:
        r = subprocess.run(['lpstat', '-l', '-p', printer_name],
                          capture_output=True, text=True, timeout=5)
        if r.returncode == 0:
            for line in r.stdout.split('\n'):
                ml = re.search(r'(toner|ink|cartridge|drum|fuser)[^0-9]*(\d+)\s*%', line, re.I)
                if ml:
                    pct = int(ml.group(2))
                    supplies.append({
                        'name': ml.group(1).capitalize(),
                        'level_percent': max(0, min(100, pct)),
                        'level_raw': pct,
                        'max_capacity': 100,
                        'color': '',
                        'type': '',
                        'source': 'vendor',
                        'low': pct <= 10,
                    })
    except Exception:
        pass
    return supplies if supplies else None


def get_supplies(printer_name, cups_mgr=None, force=False):
    if not printer_name:
        return None
    now = time.time()
    with _cache_lock:
        cached = _cache.get(printer_name)
        if cached and not force and (now - cached.get('timestamp', 0)) < CACHE_TTL:
            return cached.get('data')
    uri, host, printer_info = _get_printer_uri_and_host(printer_name, cups_mgr)

    supplies = None
    source = 'none'

    if not supplies:
        supplies = _read_via_ipp(printer_name, uri)
        if supplies:
            source = 'ipp'

    if not supplies and host:
        supplies = _read_via_snmp(host)
        if supplies:
            source = 'snmp'

    if not supplies:
        supplies = _read_via_vendor(printer_name, uri)
        if supplies:
            source = 'vendor'

    supplies = _enrich_supplies(printer_name, supplies or [])
    result = {
        'printer_name': printer_name,
        'supplies': supplies,
        'source': source,
        'timestamp': now,
        'has_data': bool(supplies),
        'host': host,
        'uri': uri,
        'summary': {
            'critical': sum(1 for item in supplies if item.get('status') == 'critical'),
            'warning': sum(1 for item in supplies if item.get('status') == 'warning'),
            'estimated_pages': sum(item.get('estimated_pages', 0) for item in supplies if item.get('estimated_pages', 0) >= 0),
        },
    }

    with _cache_lock:
        _cache[printer_name] = {'data': result, 'timestamp': now}

    return result


def invalidate_cache(printer_name=None):
    with _cache_lock:
        if printer_name:
            _cache.pop(printer_name, None)
        else:
            _cache.clear()


def get_cached_supplies(printer_name):
    """Return the last cached reading without touching the printer.

    Printer management pages must stay responsive even when IPP/SNMP devices are
    sleeping or unreachable. The dedicated supplies API remains responsible for
    active probing.
    """
    now = time.time()
    with _cache_lock:
        cached = _cache.get(printer_name)
        if cached and cached.get('data'):
            return cached['data']
    return {
        'printer_name': printer_name, 'supplies': [], 'source': 'none',
        'timestamp': 0, 'has_data': False, 'host': None, 'uri': '',
        'summary': {'critical': 0, 'warning': 0, 'estimated_pages': 0},
    }


def get_cached_all_supplies(printer_names):
    return {name: get_cached_supplies(name) for name in printer_names}


def get_all_supplies(printer_names, cups_mgr=None, force=False):
    results = {}
    for name in printer_names:
        try:
            results[name] = get_supplies(name, cups_mgr, force=force)
        except Exception as e:
            logger.error(f"Error getting supplies for {name}: {e}")
            results[name] = {'printer_name': name, 'supplies': [], 'source': 'error', 'has_data': False}
    return results


supplies_monitor = None


class SuppliesMonitor:
    def __init__(self, cups_mgr, check_interval=600):
        self.cups_mgr = cups_mgr
        self.check_interval = check_interval
        self._thread = None
        self._stop = threading.Event()
        self._last_alert_time = {}

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._monitor_loop, daemon=True, name='supplies-monitor')
        self._thread.start()
        logger.info("Supplies monitor started")

    def stop(self):
        self._stop.set()

    def _monitor_loop(self):
        time.sleep(10)
        while not self._stop.is_set():
            try:
                self._check_all_printers()
            except Exception as e:
                logger.error(f"Supplies monitor error: {e}")
            self._stop.wait(self.check_interval)

    def _check_all_printers(self):
        try:
            from notifications import notification_mgr
            import models
            printers = self.cups_mgr.get_printers()
            if not printers:
                return
            for p in printers:
                name = p.get('name')
                if not name:
                    continue
                try:
                    data = get_supplies(name, self.cups_mgr, force=False)
                    if not data or not data.get('has_data'):
                        continue
                    self._check_alerts(name, data, notification_mgr)
                except Exception as e:
                    logger.debug(f"Supplies check error for {name}: {e}")
        except Exception as e:
            logger.debug(f"Supplies monitor iteration error: {e}")

    def _check_alerts(self, printer_name, supplies_data, notification_mgr):
        try:
            import config
            cfg = config.load_config()
            threshold = int(cfg.get('supplies_alert_threshold', 10))
            alert_cooldown = int(cfg.get('supplies_alert_cooldown', 3600))
            if threshold <= 0:
                return
            for sup in supplies_data.get('supplies', []):
                pct = sup.get('level_percent', -1)
                if pct < 0:
                    continue
                if pct > threshold:
                    continue
                alert_key = f"{printer_name}:{sup.get('name', 'unknown')}"
                now = time.time()
                last = self._last_alert_time.get(alert_key, 0)
                if now - last < alert_cooldown:
                    continue
                self._last_alert_time[alert_key] = now
                title = f"🖨️ 打印机耗材告警"
                body = f"打印机 {printer_name} 的 {sup.get('name', '耗材')} 剩余 {pct}%，请及时更换。"
                try:
                    notification_mgr.send(title, body)
                    logger.info(f"Supplies alert sent for {printer_name}/{sup.get('name')}: {pct}%")
                except Exception as e:
                    logger.error(f"Failed to send supplies alert: {e}")
        except Exception as e:
            logger.debug(f"Alert check error: {e}")


def _create_monitor(cups_mgr_obj):
    global supplies_monitor
    supplies_monitor = SuppliesMonitor(cups_mgr_obj)
    return supplies_monitor


def _norm_consumable(value):
    return re.sub(r'[^a-z0-9\u4e00-\u9fff]+', '', str(value or '').lower())


def build_consumable_view(catalog_items, real_info=None, usage=None):
    """Merge real marker readings with the Windows-style print-history estimate.

    USB printers often expose no marker-* data.  In that case every catalogue
    consumable is still displayed, with remaining percentage calculated as
    (rated pages - completed printed pages) / rated pages.  This mirrors the
    Windows client fallback instead of showing an empty consumables page.
    """
    real_info = real_info or {}
    usage = usage or {}
    real_items = real_info.get('supplies') or []
    printed_pages = max(0, int(usage.get('printed_pages') or 0))
    recent_pages = max(0, int(usage.get('recent_30d_pages') or 0))
    rows = []

    for catalog in catalog_items or []:
        model = str(catalog.get('model') or '').strip()
        name = str(catalog.get('name') or model or '打印耗材').strip()
        kind = str(catalog.get('type') or '').strip()
        try:
            rated_pages = int(catalog.get('pages') or 0)
        except Exception:
            rated_pages = 0
        if rated_pages <= 0:
            rated_pages = _page_yield({'name': name, 'type': kind})

        model_norm = _norm_consumable(model)
        kind_norm = _norm_consumable(kind)
        is_drum = 'drum' in kind.lower() or '鼓' in name
        matched_real = None
        for real in real_items:
            text_norm = _norm_consumable(f"{real.get('name','')} {real.get('type','')}")
            if model_norm and model_norm in text_norm:
                matched_real = real
                break
            real_type = str(real.get('type') or '').lower()
            if is_drum and ('drum' in real_type or 'drum' in text_norm or '鼓' in text_norm):
                matched_real = real
                break
            if (not is_drum and ('toner' in kind.lower() or 'ink' in kind.lower()) and
                    any(word in (real_type + text_norm) for word in ('toner', 'ink', 'cartridge', '粉', '墨'))):
                matched_real = real
                break

        real_level = -1
        if matched_real:
            try:
                real_level = int(matched_real.get('level_percent', -1))
            except Exception:
                real_level = -1

        if 0 <= real_level <= 100:
            level = real_level
            remaining_pages = max(0, int(rated_pages * level / 100))
            source = str(matched_real.get('source') or real_info.get('source') or 'device')
            source_label = '设备实测'
        else:
            remaining_pages = max(0, rated_pages - printed_pages)
            level = max(0, min(100, int(remaining_pages * 100 / max(1, rated_pages))))
            source = 'estimated'
            source_label = '打印量估算'

        if recent_pages > 0:
            avg_daily = recent_pages / 30.0
        elif printed_pages > 0:
            avg_daily = printed_pages / 60.0
        else:
            avg_daily = 0.0
        if avg_daily > 0.1:
            days_remaining = max(1, min(365 * 5, int(remaining_pages / avg_daily)))
        else:
            days_remaining = 180 if real_level < 0 else 90

        if level <= 10:
            status, status_label = 'critical', '需要更换'
        elif level <= 25:
            status, status_label = 'warning', '即将用尽'
        else:
            status, status_label = 'normal', '正常'

        rows.append({
            'model': model,
            'name': name,
            'type': kind,
            'rated_pages': rated_pages,
            'printed_pages': printed_pages,
            'remaining_pages': remaining_pages,
            'level_percent': level,
            'days_remaining': days_remaining,
            'source': source,
            'source_label': source_label,
            'status': status,
            'status_label': status_label,
            'real_level_available': real_level >= 0,
            'real_reading': matched_real or {},
            'keywords': catalog.get('keywords') or [],
        })
    return rows

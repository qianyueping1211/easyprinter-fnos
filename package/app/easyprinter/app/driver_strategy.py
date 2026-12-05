"""Deterministic, conservative CUPS driver selection.

Automatic setup is allowed only for real driverless endpoints, exact model
matches, or an explicit compatibility profile maintained here. Vendor-custom
PPDs remain selectable manually after validation but never gain confidence from
brand/family membership alone.
"""
import re
from urllib.parse import unquote

BRANDS = {
    'hp': ('hp', 'hewlett', 'laserjet', 'deskjet', 'officejet', 'hpcups', 'hpijs'),
    'canon': ('canon', 'pixma', 'imageclass', 'imagerunner', 'lbp', 'cnij', 'ufr'),
    'epson': ('epson', 'escpr', 'ecotank', 'workforce', 'stylus'),
    'brother': ('brother', 'brlaser', 'mfc', 'dcp', 'hl-'),
    'samsung': ('samsung', 'splix', 'ml-', 'scx', 'clp'),
    'xerox': ('xerox', 'fuji', 'workcentre', 'phaser'),
    'lexmark': ('lexmark',), 'ricoh': ('ricoh', 'sp-'),
    'kyocera': ('kyocera', 'ecosys', 'taskalfa'),
    'konica': ('konica', 'minolta', 'bizhub', 'pagepro'),
    'pantum': ('pantum',), 'oki': ('oki', 'okipage'), 'sharp': ('sharp',),
    'toshiba': ('toshiba', 'estudio'),
}
OPEN_SOURCE_ORDER = {
    'hp': ('hpcups', 'hpijs', 'hplip'), 'epson': ('escpr', 'gutenprint'),
    'brother': ('brlaser', 'gutenprint', 'foo2zjs'),
    'samsung': ('splix', 'foo2zjs', 'gutenprint'),
    'xerox': ('gutenprint', 'foo2zjs', 'splix'),
    'canon': ('gutenprint', 'cnij', 'ufr'),
    'konica': ('foo2zjs', 'min12xxw', 'gutenprint'),
    'minolta': ('foo2zjs', 'min12xxw', 'gutenprint'),
    'pantum': ('foo2zjs', 'gutenprint'),
}
DRIVER_PACKAGE_BY_BRAND = {
    'hp': 'hp_drivers', 'canon': 'gutenprint', 'epson': 'epson_drivers',
    'brother': 'brother_drivers', 'samsung': 'samsung_xerox', 'xerox': 'samsung_xerox',
    'konica': 'foo2zjs', 'minolta': 'foo2zjs', 'pantum': 'foo2zjs',
    'lexmark': 'gutenprint', 'ricoh': 'recommended_drivers', 'kyocera': 'recommended_drivers',
    'oki': 'recommended_drivers', 'sharp': 'recommended_drivers', 'toshiba': 'recommended_drivers',
}
COMPATIBLE_PROFILES = {
    'brother': {
        'hl 2260': ('br2220', 'Brother HL-2220 brlaser profile for HL-2260'),
        'hl 2260d': ('br2220', 'Brother HL-2220 brlaser profile for HL-2260D'),
    },
}

def package_for_brand(brand): return DRIVER_PACKAGE_BY_BRAND.get(str(brand or '').lower(), 'recommended_drivers')
def normalize(text): return re.sub(r'[^a-z0-9]+', ' ', unquote(str(text or '')).lower()).strip()

def detect_brand(text):
    value = normalize(text)
    for brand, keywords in BRANDS.items():
        if any(keyword in value for keyword in keywords): return brand
    return ''

def is_driverless_uri(uri):
    value = str(uri or '').lower()
    return any(token in value for token in ('ipp://', 'ipps://', 'dnssd://', '_ipp._tcp', '_ipps._tcp', 'driverless'))

def _identifiers(words): return [w for w in words if len(w) >= 3 and any(ch.isdigit() for ch in w)]

def _score(ppd, words, brand):
    value = normalize(ppd); score = 0
    for word in words:
        if len(word) < 2: continue
        if word in value: score += 6 if word.isdigit() and len(word) >= 3 else 2
    if brand and any(token in value for token in BRANDS.get(brand, (brand,))): score += 2
    return score

def _pick(ppds, words, brand, keywords=(), require_exact_model=False):
    candidates = []
    ids = _identifiers(words)
    for ppd in ppds:
        value = normalize(ppd)
        if keywords and not any(keyword in value for keyword in keywords): continue
        if require_exact_model:
            if brand and not any(token in value for token in BRANDS.get(brand, (brand,))): continue
            if not ids or not any(identifier in value for identifier in ids): continue
        score = _score(ppd, words, brand)
        if score: candidates.append((score, ppd))
    candidates.sort(key=lambda item: (-item[0], len(item[1])))
    return candidates[0][1] if candidates else None

def _generic(ppds, kind):
    pats = {'pcl': ('generpcl', 'pxlmono', 'laserjet', 'pcl'), 'ps': ('postscript', 'generic.ppd')}
    return next((p for p in ppds if any(x in normalize(p) for x in pats[kind])), None)

def candidates(make_model='', device_uri='', ppds=None):
    ppds = list(ppds or []); text = f'{make_model} {device_uri}'; brand = detect_brand(text); words = normalize(text).split(); result = []
    if is_driverless_uri(device_uri):
        result.append({'driver': 'everywhere', 'reason': 'driverless IPP/AirPrint device', 'confidence': 0.98})
    exact = _pick(ppds, words, brand, require_exact_model=True)
    if exact and exact not in [x['driver'] for x in result]:
        result.append({'driver': exact, 'reason': 'exact installed model PPD', 'confidence': 0.90})
    normalized_text = normalize(text)
    for model_key, (profile_key, reason) in COMPATIBLE_PROFILES.get(brand, {}).items():
        if model_key not in normalized_text: continue
        profile = next((p for p in ppds if profile_key in normalize(p)), None)
        if profile:
            pos = 1 if result and result[0]['driver'] == 'everywhere' else 0
            if profile not in [x['driver'] for x in result]: result.insert(pos, {'driver': profile, 'reason': reason, 'confidence': 0.82})
        break
    # Family names alone are never enough for safe auto-add. Every package-family
    # candidate still needs the actual model identifier and brand in its PPD name.
    for keyword in OPEN_SOURCE_ORDER.get(brand, ()):
        match = _pick(ppds, words, brand, (keyword,), require_exact_model=True)
        if match and match not in [x['driver'] for x in result]:
            result.append({'driver': match, 'reason': f'exact {brand} model via {keyword}', 'confidence': 0.84})
    for driver, reason in ((_generic(ppds, 'pcl'), 'generic PCL/PCL XL fallback'), (_generic(ppds, 'ps'), 'generic PostScript fallback')):
        if driver and driver not in [x['driver'] for x in result]: result.append({'driver': driver, 'reason': reason, 'confidence': 0.45, 'manual_only': True})
    # Validated uploads are installed only below vendor-custom/. They are exposed
    # here solely so an explicit UI selection survives CupsManager's stale-choice
    # guard. They never become the automatic first choice just for being custom.
    for ppd in ppds:
        if 'vendor-custom/' in str(ppd).lower() and ppd not in [x['driver'] for x in result]:
            result.append({'driver': ppd, 'reason': 'validated vendor custom driver (manual selection)', 'confidence': 0.0, 'manual_only': True})
    if 'everywhere' not in [x['driver'] for x in result] and not result:
        result.append({'driver': 'everywhere', 'reason': 'last-resort CUPS driverless model', 'confidence': 0.25, 'manual_only': True})
    first = result[0] if result else {}
    safe_auto = is_driverless_uri(device_uri) or (float(first.get('confidence') or 0) >= 0.80 and not first.get('manual_only'))
    return {'brand': brand, 'candidates': result, 'safe_auto_add': safe_auto,
            'recommended_package': package_for_brand(brand),
            'warning': '' if safe_auto else '未找到精确型号或明确兼容驱动，请手动选择已验证厂商驱动。'}

def preferred_driver(make_model='', device_uri='', ppds=None):
    plan = candidates(make_model, device_uri, ppds); first = plan['candidates'][0] if plan['candidates'] else {'driver':'everywhere'}
    return first['driver'], plan['brand'], plan

def prefer_driverless_devices(devices):
    models = {normalize(d.get('make_model') or d.get('display_name')) for d in devices if is_driverless_uri(d.get('uri'))}
    if not models: return devices
    out=[]
    for d in devices:
        model=normalize(d.get('make_model') or d.get('display_name'))
        if 'usb://' in str(d.get('uri','')).lower() and any(model and (model in other or other in model) for other in models): continue
        out.append(d)
    return out

import html
import logging
import os
import re
import subprocess
import zipfile
import xml.etree.ElementTree as ET

logger = logging.getLogger(__name__)

# Office/Windows family aliases.  A single physical font often exposes both the
# English and Chinese family names; treat them as the same family when checking
# whether LibreOffice is really using the uploaded font.
FAMILY_EQUIVALENTS = (
    {'microsoft yahei', 'microsoft yahei ui', '微软雅黑'},
    {'simsun', '宋体'},
    {'nsimsun', '新宋体'},
    {'simhei', '黑体'},
    {'fangsong', '仿宋', '仿宋_gb2312'},
    {'kaiti', '楷体', '楷体_gb2312'},
    {'dengxian', '等线'},
)

IMPORTANT_FONTS = (
    'Microsoft YaHei', 'Microsoft YaHei UI', '微软雅黑',
    'SimSun', '宋体', 'NSimSun', '新宋体', 'SimHei', '黑体',
    'FangSong', '仿宋', 'KaiTi', '楷体', 'DengXian', '等线',
    'Calibri', 'Cambria', 'Arial', 'Times New Roman', 'Aptos', 'Aptos Display',
)


def _clean_family(name):
    return html.unescape(str(name or '')).replace('\xa0', ' ').strip().strip('"\'')


def _family_tokens(value):
    # fc-match can return "Microsoft YaHei,微软雅黑".
    return {_clean_family(x).lower() for x in re.split(r'[,;]', str(value or '')) if _clean_family(x)}


def _equivalent_names(name):
    key = _clean_family(name).lower()
    out = {key}
    for group in FAMILY_EQUIVALENTS:
        if key in group:
            out.update(group)
    return out


def _font_match(name):
    try:
        result = subprocess.run(
            ['fc-match', '-f', '%{family}|%{style}|%{file}\n', name],
            capture_output=True, text=True, timeout=5,
            env=dict(os.environ, LC_ALL='C', LANG='C', LANGUAGE='C'))
        line = (result.stdout or '').splitlines()[0].strip() if result.returncode == 0 and result.stdout else ''
        parts = line.split('|', 2)
        return {
            'family': parts[0].strip() if parts else '',
            'style': parts[1].strip() if len(parts) > 1 else '',
            'file': parts[2].strip() if len(parts) > 2 else '',
        }
    except Exception:
        return {'family': '', 'style': '', 'file': ''}


def _is_real_match(requested, matched_family):
    wanted = _equivalent_names(requested)
    actual = _family_tokens(matched_family)
    if wanted & actual:
        return True
    # Some fonts expose a localized/full family label that contains the request.
    req = _clean_family(requested).lower()
    return bool(req and any(req in a or a in req for a in actual if len(a) >= 4))


def installed_font_map(names=IMPORTANT_FONTS):
    result = {}
    for name in names:
        match = _font_match(name)
        result[name] = match.get('family', '')
    return result


def _theme_fonts(archive):
    """Resolve OOXML theme placeholders such as +mj-ea / +mn-lt."""
    mapping = {}
    theme_name = next((n for n in archive.namelist() if n.lower().endswith('/theme/theme1.xml')), None)
    if not theme_name:
        return mapping
    try:
        root = ET.fromstring(archive.read(theme_name))
    except Exception:
        return mapping

    # Namespace-independent local-name helpers keep this compatible across OOXML
    # producers that use different prefix names.
    def local(tag):
        return tag.rsplit('}', 1)[-1]

    for group_name, prefix in (('majorFont', 'mj'), ('minorFont', 'mn')):
        group = next((e for e in root.iter() if local(e.tag) == group_name), None)
        if group is None:
            continue
        latin = next((e.attrib.get('typeface', '') for e in group if local(e.tag) == 'latin'), '')
        ea = next((e.attrib.get('typeface', '') for e in group if local(e.tag) == 'ea'), '')
        cs = next((e.attrib.get('typeface', '') for e in group if local(e.tag) == 'cs'), '')
        hans = ''
        hant = ''
        for e in group:
            if local(e.tag) != 'font':
                continue
            script = e.attrib.get('script', '')
            if script == 'Hans':
                hans = e.attrib.get('typeface', '')
            elif script == 'Hant':
                hant = e.attrib.get('typeface', '')
        if latin:
            mapping[f'+{prefix}-lt'] = latin
        if ea or hans or hant:
            mapping[f'+{prefix}-ea'] = ea or hans or hant
        if cs:
            mapping[f'+{prefix}-cs'] = cs
    return mapping


def extract_ooxml_fonts(path):
    ext = os.path.splitext(path)[1].lower()
    if ext not in {'.docx', '.xlsx', '.pptx'} or not zipfile.is_zipfile(path):
        return []
    raw_fonts = set()
    try:
        with zipfile.ZipFile(path, 'r') as archive:
            theme = _theme_fonts(archive)
            for name in archive.namelist():
                lower = name.lower()
                if not lower.endswith('.xml') or '/theme/' in lower:
                    continue
                try:
                    text = archive.read(name).decode('utf-8', errors='ignore')
                except Exception:
                    continue
                values = []
                if ext == '.docx':
                    # Word run-font declarations.  Direct family attributes
                    # are common in Chinese documents, while newer Word files
                    # often store only theme references (minorHAnsi,
                    # minorEastAsia, ...).  Resolve both.  Do not match generic
                    # eastAsia= attributes because w:lang also uses that name.
                    word_theme_map = {
                        'majorascii': '+mj-lt', 'majorhansi': '+mj-lt',
                        'majoreastasia': '+mj-ea', 'majorbidi': '+mj-cs',
                        'minorascii': '+mn-lt', 'minorhansi': '+mn-lt',
                        'minoreastasia': '+mn-ea', 'minorbidi': '+mn-cs',
                    }
                    for tag in re.findall(r'<w:rFonts\b[^>]*>', text, re.I):
                        values.extend(re.findall(
                            r'w:(?:ascii|hAnsi|eastAsia|cs)=["\']([^"\']+)["\']', tag, re.I))
                        for theme_value in re.findall(
                                r'w:(?:asciiTheme|hAnsiTheme|eastAsiaTheme|cstheme)=["\']([^"\']+)["\']',
                                tag, re.I):
                            placeholder = word_theme_map.get(theme_value.lower(), '')
                            resolved = theme.get(placeholder, '') if placeholder else ''
                            if resolved:
                                values.append(resolved)
                    # Symbol/bullet runs can use a separate font and are easy
                    # to miss in visual fidelity diagnostics (Wingdings is a
                    # common example).
                    values.extend(re.findall(
                        r'<w:sym\b[^>]*w:font=["\']([^"\']+)["\']', text, re.I))
                else:
                    # DrawingML font declarations used by PowerPoint and also
                    # by charts/shapes in Excel.
                    values.extend(re.findall(
                        r'<(?:a:)?(?:latin|ea|cs)\b[^>]*typeface=["\']([^"\']+)["\']', text, re.I))
                    if ext == '.xlsx' and lower.endswith('styles.xml'):
                        # Spreadsheet cell fonts are represented as
                        # <font><name val="Calibri"/>...</font>.
                        for block in re.findall(r'<font\b[^>]*>.*?</font>', text, re.I | re.S):
                            values.extend(re.findall(r'<name\b[^>]*val=["\']([^"\']+)["\']', block, re.I))
                for value in values:
                    value = _clean_family(value)
                    if not value or len(value) > 120:
                        continue
                    if value.startswith('+'):
                        value = theme.get(value.lower(), '')
                    if value:
                        raw_fonts.add(value)
    except Exception as exc:
        logger.debug('OOXML font preflight failed: %s', exc)
    return sorted(raw_fonts, key=str.lower)


def report(path):
    requested = extract_ooxml_fonts(path)
    matches = []
    substitutions = []
    for name in requested:
        matched = _font_match(name)
        row = {
            'requested': name,
            'matched': matched.get('family', ''),
            'file': matched.get('file', ''),
            'style': matched.get('style', ''),
            'exact': _is_real_match(name, matched.get('family', '')),
        }
        matches.append(row)
        if matched.get('family') and not row['exact']:
            substitutions.append(row)
    if substitutions:
        logger.warning('Office font substitutions for %s: %s', os.path.basename(path), substitutions[:30])
    elif requested:
        logger.info('Office font preflight exact for %s: %d families', os.path.basename(path), len(requested))
    return {'requested': requested, 'matches': matches, 'substitutions': substitutions}

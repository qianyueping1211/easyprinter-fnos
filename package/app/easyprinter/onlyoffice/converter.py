"""Convert Word files with the local ONLYOFFICE Docs file upload API."""
import base64
import hashlib
import hmac
import json
import logging
import math
import os
from pathlib import Path
import tempfile
import time
import uuid
from xml.dom import minidom
from xml.parsers.expat import ExpatError
from zipfile import BadZipFile, ZipFile

import requests

from converters.base import ConvertResult
from converters.pdf_validator import validate_pdf

logger = logging.getLogger(__name__)
WORD_EXTENSIONS = {'.doc', '.docx'}
SETTINGS_PATH = Path('/data/onlyoffice.env')
MAIN_DOCUMENT = 'word/document.xml'
STYLES_PART = 'word/styles.xml'
SETTINGS_PART = 'word/settings.xml'
WORD_NS = 'http://schemas.openxmlformats.org/wordprocessingml/2006/main'
EMPTY_PARAGRAPH_PROPERTIES = {'pPr', 'rPr', 'rFonts', 'lang', 'sz', 'szCs', 'b', 'bCs'}


def _local_settings():
    settings = dict(
        line.split('=', 1)
        for line in SETTINGS_PATH.read_text(encoding='ascii').splitlines()
        if line.startswith(('ONLYOFFICE_PORT=', 'ONLYOFFICE_JWT_SECRET='))
    )
    port = int(settings['ONLYOFFICE_PORT'])
    if not 1 <= port <= 65535 or not settings['ONLYOFFICE_JWT_SECRET']:
        raise ValueError('Invalid ONLYOFFICE settings')
    return f'http://127.0.0.1:{port}', settings['ONLYOFFICE_JWT_SECRET']


def _jwt(payload, secret):
    def encode(data):
        return base64.urlsafe_b64encode(data).rstrip(b'=')

    header = encode(b'{"alg":"HS256","typ":"JWT"}')
    body = encode(json.dumps(payload, separators=(',', ':')).encode('utf-8'))
    signing_input = b'.'.join((header, body))
    signature = hmac.new(secret.encode('ascii'), signing_input, hashlib.sha256).digest()
    return b'.'.join((signing_input, encode(signature))).decode('ascii')


def _is_empty_formatting_paragraph(node):
    if node.namespaceURI != WORD_NS or node.localName != 'p':
        return False
    if any(child.namespaceURI != WORD_NS or child.localName not in EMPTY_PARAGRAPH_PROPERTIES
           for child in node.getElementsByTagName('*')):
        return False
    return not any(child.nodeType == child.TEXT_NODE and child.data.strip()
                   for child in node.childNodes)


def _keep_vocabulary_pages(doc, blocks):
    tables = [index for index, node in enumerate(blocks)
              if node.namespaceURI == WORD_NS and node.localName == 'tbl']
    if len(tables) != 2:
        return False

    headings = []
    for index, paragraph in enumerate(blocks):
        if paragraph.namespaceURI != WORD_NS or paragraph.localName != 'p':
            continue
        text = ''.join(child.data for part in paragraph.getElementsByTagNameNS(WORD_NS, 't')
                       for child in part.childNodes if child.nodeType == child.TEXT_NODE)
        if text.strip():
            headings.append((index, ''.join(text.split()), paragraph))
    if len(headings) != 2:
        return False
    first, second = headings
    if not (first[0] < tables[0] < second[0] < tables[1]
            and first[1] == second[1] and first[1].endswith('天童美语单词语法总结')):
        return False

    paragraph = second[2]
    prefix = f'{paragraph.prefix}:' if paragraph.prefix else ''
    properties = next((node for node in paragraph.childNodes if node.nodeType == node.ELEMENT_NODE
                       and node.namespaceURI == WORD_NS and node.localName == 'pPr'), None)
    if properties is None:
        properties = doc.createElementNS(WORD_NS, prefix + 'pPr')
        paragraph.insertBefore(properties, paragraph.firstChild)
    if properties.getElementsByTagNameNS(WORD_NS, 'pageBreakBefore'):
        return False
    before = next((node for node in properties.childNodes if node.nodeType == node.ELEMENT_NODE
                   and node.localName not in {'pStyle', 'keepNext', 'keepLines'}), None)
    properties.insertBefore(doc.createElementNS(WORD_NS, prefix + 'pageBreakBefore'), before)
    return True


# --- Document grid line spacing -------------------------------------------
# Word snaps each line of a paragraph to the section's document grid
# (w:docGrid linePitch).  ONLYOFFICE does not, so pages drift.  We read the
# grid of every section and write the height Word would use as an exact line
# spacing into the conversion copy.  The original file is never modified.
GRID_TYPES = {'lines', 'linesAndChars', 'snapToChars'}
DEFAULT_FONT_SIZE = 10.0  # points, Word's default when no w:sz is set
# Natural single line height / font size for common fonts (Word metrics).
FONT_LINE_FACTORS = {
    '宋体': 1.3, 'simsun': 1.3, '新宋体': 1.3, 'nsimsun': 1.3, '黑体': 1.3, 'simhei': 1.3,
    '楷体': 1.3, 'kaiti': 1.3, '仿宋': 1.3, 'fangsong': 1.3, '等线': 1.3, 'dengxian': 1.3,
    '微软雅黑': 1.32, 'microsoft yahei': 1.32,
    'calibri': 1.22, 'times new roman': 1.15, 'arial': 1.15,
}
DEFAULT_FONT_FACTOR = 1.3
# w:pPr children that must come after w:spacing (ECMA-376 order).
AFTER_SPACING = ('ind', 'contextualSpacing', 'mirrorIndents', 'suppressOverlap', 'jc',
                 'textDirection', 'textAlignment', 'textboxTightWrap', 'outlineLvl',
                 'divId', 'cnfStyle', 'rPr', 'sectPr', 'pPrChange')


def _child(node, name):
    if node is None:
        return None
    return next((child for child in node.childNodes if child.nodeType == child.ELEMENT_NODE
                 and child.namespaceURI == WORD_NS and child.localName == name), None)


def _attr(node, name):
    if node is None or not node.hasAttributeNS(WORD_NS, name):
        return None
    return node.getAttributeNS(WORD_NS, name)


def _first(layers, name):
    return next((found for found in (_child(layer, name) for layer in layers)
                 if found is not None), None)


def _is_on(node):
    return None if node is None else _attr(node, 'val') not in {'0', 'false', 'off'}


class _Styles:
    def __init__(self, doc):
        self.by_id, self.default_paragraph = {}, None
        self.default_ppr = self.default_rpr = None
        if doc is None:
            return
        for style in doc.getElementsByTagNameNS(WORD_NS, 'style'):
            style_id = _attr(style, 'styleId')
            self.by_id[style_id] = style
            if _attr(style, 'type') == 'paragraph' and _attr(style, 'default') in {'1', 'true'}:
                self.default_paragraph = style_id
        defaults = doc.getElementsByTagNameNS(WORD_NS, 'docDefaults')
        if defaults:
            self.default_ppr = _child(_child(defaults[0], 'pPrDefault'), 'pPr')
            self.default_rpr = _child(_child(defaults[0], 'rPrDefault'), 'rPr')

    def chain(self, style_id, part):
        layers, seen = [], set()
        while style_id in self.by_id and style_id not in seen:
            seen.add(style_id)
            style = self.by_id[style_id]
            layers.append(_child(style, part))
            style_id = _attr(_child(style, 'basedOn'), 'val')
        return layers


def _line_height(layers):
    size_node = _first(layers, 'sz')
    try:
        size = int(_attr(size_node, 'val')) / 2 if size_node is not None else DEFAULT_FONT_SIZE
    except (TypeError, ValueError):
        size = DEFAULT_FONT_SIZE
    font = None
    for layer in layers:
        fonts = _child(layer, 'rFonts')
        font = _attr(fonts, 'eastAsia') or _attr(fonts, 'ascii')
        if font:
            break
    factor = FONT_LINE_FACTORS.get((font or '').strip().lower(), DEFAULT_FONT_FACTOR)
    return size * factor * 20  # twips


def _paragraph_spacing(paragraph, styles):
    """Return the exact line height Word uses on the grid, or None to leave it."""
    properties = _child(paragraph, 'pPr')
    style_id = _attr(_child(properties, 'pStyle'), 'val') or styles.default_paragraph
    paragraph_layers = [properties] + styles.chain(style_id, 'pPr') + [styles.default_ppr]
    style_runs = styles.chain(style_id, 'rPr') + [styles.default_rpr]
    if _is_on(_first(paragraph_layers, 'snapToGrid')) is False:
        return None
    line, rule = None, None
    for layer in paragraph_layers:
        spacing = _child(layer, 'spacing')
        line = line if line is not None else _attr(spacing, 'line')
        rule = rule if rule is not None else _attr(spacing, 'lineRule')
    if (rule or 'auto') != 'auto':
        return None  # exact / atLeast are not snapped the same way; leave as is
    try:
        multiple = int(line) / 240 if line is not None else 1.0
    except ValueError:
        return None
    if any(paragraph.getElementsByTagNameNS(WORD_NS, name) for name in ('drawing', 'pict', 'object')):
        return None  # an exact height would clip inline pictures
    heights = [_line_height([_child(properties, 'rPr')] + style_runs)]  # paragraph mark
    for run in paragraph.getElementsByTagNameNS(WORD_NS, 'r'):
        if not any(_child(run, name) is not None for name in ('t', 'tab', 'sym')):
            continue
        run_properties = _child(run, 'rPr')
        run_style = _attr(_child(run_properties, 'rStyle'), 'val')
        layers = [run_properties] + (styles.chain(run_style, 'rPr') if run_style else []) + style_runs
        heights.append(_line_height(layers))
    return max(heights), multiple


def _set_exact_spacing(doc, paragraph, height):
    prefix = f'{paragraph.prefix}:' if paragraph.prefix else ''
    properties = _child(paragraph, 'pPr')
    if properties is None:
        properties = doc.createElementNS(WORD_NS, prefix + 'pPr')
        paragraph.insertBefore(properties, paragraph.firstChild)
    spacing = _child(properties, 'spacing')
    if spacing is None:
        spacing = doc.createElementNS(WORD_NS, prefix + 'spacing')
        before = next((node for node in properties.childNodes if node.nodeType == node.ELEMENT_NODE
                       and node.localName in AFTER_SPACING), None)
        properties.insertBefore(spacing, before)
    spacing.setAttributeNS(WORD_NS, prefix + 'line', str(height))
    spacing.setAttributeNS(WORD_NS, prefix + 'lineRule', 'exact')


def _section_paragraphs(body):
    """Yield (sectPr, paragraphs) in document order, one entry per section."""
    current = []
    for node in body.childNodes:
        if node.nodeType != node.ELEMENT_NODE or node.namespaceURI != WORD_NS:
            continue
        if node.localName == 'sectPr':
            continue
        if node.localName == 'p':
            current.append((node, False))
            section = _child(_child(node, 'pPr'), 'sectPr')
            if section is not None:
                yield section, current
                current = []
        else:
            current.extend((paragraph, node.localName == 'tbl')
                           for paragraph in node.getElementsByTagNameNS(WORD_NS, 'p')
                           if not _inside(paragraph, node, 'txbxContent'))
    yield _child(body, 'sectPr'), current


def _inside(node, stop, name):
    parent = node.parentNode
    while parent is not None and parent is not stop:
        if parent.namespaceURI == WORD_NS and parent.localName == name:
            return True
        parent = parent.parentNode
    return False


def _apply_grid_line_spacing(doc, body, styles_doc, settings_doc):
    """Convert grid-snapped line heights to exact spacing. Returns True if changed."""
    styles = _Styles(styles_doc)
    grid_in_tables = bool(settings_doc is not None and
                          settings_doc.getElementsByTagNameNS(WORD_NS, 'adjustLineHeightInTable'))
    changed = False
    for section, paragraphs in _section_paragraphs(body):
        grid = _child(section, 'docGrid')
        if _attr(grid, 'type') not in GRID_TYPES:
            continue
        try:
            pitch = int(_attr(grid, 'linePitch') or 0)
        except ValueError:
            continue
        if pitch <= 0:
            continue
        for paragraph, in_table in paragraphs:
            if in_table and not grid_in_tables:
                continue
            result = _paragraph_spacing(paragraph, styles)
            if result is None:
                continue
            natural, multiple = result
            lines = max(1, math.ceil(natural / pitch - 1e-6))
            _set_exact_spacing(doc, paragraph, round(lines * pitch * multiple))
            changed = True
    return changed


def _prepare_docx(source, copy_path):
    """Preserve the two-section vocabulary layout, trim empty table tails and
    pin grid-snapped line heights so ONLYOFFICE paginates like Word."""
    try:
        with ZipFile(source) as archive:
            members = archive.infolist()
            if (sum(entry.file_size for entry in members) > 160 * 1024 * 1024
                    or any(entry.filename.startswith('_xmlsignatures/') for entry in members)):
                return source
            if archive.getinfo(MAIN_DOCUMENT).file_size > 8 * 1024 * 1024:
                return source
            xml = archive.read(MAIN_DOCUMENT)
            if b'<!DOCTYPE' in xml or b'<!ENTITY' in xml:
                return source
            doc = minidom.parseString(xml)
            parts = {}
            for name in (STYLES_PART, SETTINGS_PART):
                try:
                    part = archive.read(name)
                except KeyError:
                    continue
                if b'<!DOCTYPE' in part or b'<!ENTITY' in part:
                    return source
                parts[name] = minidom.parseString(part)
            body = doc.getElementsByTagNameNS(WORD_NS, 'body')[0]
            elements = [child for child in body.childNodes if child.nodeType == child.ELEMENT_NODE]
            if elements and elements[-1].namespaceURI == WORD_NS and elements[-1].localName == 'sectPr':
                elements.pop()
            tail = []
            while elements and _is_empty_formatting_paragraph(elements[-1]):
                tail.append(elements.pop())
            trim_tail = bool(tail and elements and elements[-1].namespaceURI == WORD_NS
                             and elements[-1].localName == 'tbl')
            if trim_tail:
                for node in tail:
                    body.removeChild(node)
            vocabulary = _keep_vocabulary_pages(doc, elements)
            grid = _apply_grid_line_spacing(doc, body, parts.get(STYLES_PART), parts.get(SETTINGS_PART))
            if not (vocabulary or trim_tail or grid):
                return source
            with ZipFile(copy_path, 'w') as result:
                for entry in members:
                    data = doc.toxml(encoding='UTF-8') if entry.filename == MAIN_DOCUMENT else archive.read(entry)
                    result.writestr(entry, data)
            return copy_path
    except (BadZipFile, KeyError, IndexError, ExpatError):
        return source


class OnlyOfficeConverter:
    name = 'ONLYOFFICE'

    def status(self):
        try:
            url, _ = _local_settings()
            with requests.Session() as session:
                session.trust_env = False
                response = session.get(f'{url}/healthcheck', timeout=1, allow_redirects=False)
                available = response.status_code == 200 and response.text.strip() == 'true'
        except (OSError, KeyError, ValueError, requests.RequestException):
            available = False
        return {'engine': self.name, 'available': available}

    def convert(self, input_file, output_file=None):
        started = time.monotonic()
        input_path = Path(input_file)
        extension = input_path.suffix.lower()
        output_path = Path(output_file) if output_file else None
        try:
            url, secret = _local_settings()
            with tempfile.TemporaryDirectory(prefix='easyprinter-word-') as work:
                source = input_path
                if extension == '.docx':
                    source = _prepare_docx(source, Path(work) / 'document.docx')
                token = _jwt({
                    'filetype': extension[1:],
                    'outputtype': 'pdf',
                    'operation': 'converter',
                    'key': uuid.uuid4().hex,
                    'async': False,
                }, secret)
                if output_path is None:
                    with tempfile.NamedTemporaryFile(prefix='easyprinter-word-', suffix='.pdf', delete=False) as output:
                        output_path = Path(output.name)
                    output_path.unlink()
                with requests.Session() as session, source.open('rb') as upload:
                    session.trust_env = False
                    with session.post(
                        f'{url}/converter/from-file', data={'token': token},
                        files={'file': ('document' + extension, upload)},
                        timeout=(5, 85), stream=True, allow_redirects=False,
                    ) as response:
                        if response.status_code != 200:
                            raise ValueError(f'conversion API HTTP {response.status_code}')
                        with tempfile.NamedTemporaryFile(
                            dir=output_path.parent, prefix='.onlyoffice-', suffix='.pdf', delete=False
                        ) as output:
                            temporary_pdf = Path(output.name)
                            try:
                                for chunk in response.iter_content(chunk_size=65536):
                                    output.write(chunk)
                                output.close()
                                valid, pages, _ = validate_pdf(temporary_pdf)
                                if not valid:
                                    raise ValueError('conversion API did not return a valid PDF')
                                os.replace(temporary_pdf, output_path)
                            finally:
                                temporary_pdf.unlink(missing_ok=True)
            return ConvertResult(
                True, output_path=str(output_path), engine=self.name, page_count=pages,
                duration_ms=int((time.monotonic() - started) * 1000),
            )
        except (OSError, KeyError, ValueError, requests.RequestException) as exc:
            logger.warning('ONLYOFFICE Word conversion failed: %s', exc)
            return ConvertResult(
                False, engine=self.name, error_message='ONLYOFFICE 暂时无法转换 Word，请检查本机转换服务',
                duration_ms=int((time.monotonic() - started) * 1000),
            )

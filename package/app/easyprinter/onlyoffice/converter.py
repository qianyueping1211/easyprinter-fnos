"""Convert Word files with the local ONLYOFFICE Docs file upload API."""
import base64
import hashlib
import hmac
import json
import logging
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


def _prepare_docx(source, copy_path):
    """Preserve the two-section vocabulary layout and trim empty table tails."""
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
            if not _keep_vocabulary_pages(doc, elements) and not trim_tail:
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

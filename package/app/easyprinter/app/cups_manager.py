import subprocess
import logging
import os
import re
import tempfile
import shutil
import time
from driver_strategy import preferred_driver, candidates as driver_candidates, prefer_driverless_devices, is_driverless_uri

logger = logging.getLogger(__name__)

CUPS_CLI_ENV = dict(os.environ, LC_ALL='C', LANG='C', LANGUAGE='C')

PAPER_SIZES = ['A4', 'A3', 'A5', 'A6', 'B4', 'B5', 'B6', 'Letter', 'Legal', 'Executive', 'Statement', 'Tabloid', 'Ledger', '4x6', '5x7', 'Envelope']
ORIENTATIONS = {'portrait': '3', 'landscape': '4'}
DUPLEX_MODES = {'none': 'one-sided', 'long': 'two-sided-long-edge', 'short': 'two-sided-short-edge', 'long_edge': 'two-sided-long-edge', 'short_edge': 'two-sided-short-edge'}
COLOR_CONTROL_CACHE_TTL = 60

COLOR_OPTION_PRIORITY = (
    'print-color-mode',
    'cupsprintcolormode',
    'colormodel',
    'colormode',
    'color',
)


def _classify_color_choice(value):
    """Classify an advertised CUPS choice without inventing vendor values."""
    normalized = re.sub(r'[^a-z0-9]+', '', str(value or '').lower())
    if not normalized:
        return None
    # Check color first: combined modes such as BlackAndColor are color modes.
    if any(marker in normalized for marker in ('color', 'colour', 'rgb', 'cmy')):
        return 'color'
    if (normalized in ('black', 'blackonly', 'bw', 'k', 'mono', 'monochrome',
                       'gray', 'grey', 'grayscale', 'greyscale')
            or normalized.startswith(('mono', 'gray', 'grey'))):
        return 'mono'
    return None


def _parse_color_control(lpoptions_output):
    """Return the best conclusive color control advertised by a CUPS queue."""
    candidates = []
    for position, raw in enumerate(str(lpoptions_output or '').splitlines()):
        line = raw.strip()
        if not line or ':' not in line:
            continue
        head, values = line.split(':', 1)
        name = head.split('/', 1)[0].strip()
        key = name.lower()
        if key not in COLOR_OPTION_PRIORITY:
            continue
        choices = [token.lstrip('*').split('/', 1)[0] for token in values.split()]
        classified = [(choice, _classify_color_choice(choice)) for choice in choices]
        color_choice = next((choice for choice, kind in classified if kind == 'color'), None)
        mono_choice = next((choice for choice, kind in classified if kind == 'mono'), None)
        candidates.append((COLOR_OPTION_PRIORITY.index(key), position, name,
                           classified, color_choice, mono_choice))

    for _, _, name, classified, color_choice, mono_choice in sorted(candidates):
        # A higher-priority option wins as soon as it has an unambiguous
        # conclusion. Unknown choices such as Auto do not block a lower,
        # conclusive advertised control.
        if color_choice:
            return {
                'color_known': True,
                'color': True,
                'color_option': {'name': name, 'value': color_choice},
                'mono_option': ({'name': name, 'value': mono_choice}
                                if mono_choice else None),
            }
        if classified and all(kind == 'mono' for _, kind in classified):
            return {
                'color_known': True,
                'color': False,
                'color_option': None,
                'mono_option': {'name': name, 'value': mono_choice},
            }
    return {
        'color_known': False,
        'color': False,
        'color_option': None,
        'mono_option': None,
    }

DRIVER_KEYWORDS = {
    'hp': ['hpcups', 'hpijs', 'hplip'],
    'canon': ['canon', 'cnijfilter', 'ufr2', 'ufrii'],
    'epson': ['epson', 'escpr'],
    'brother': ['brother', 'brlaser'],
    'samsung': ['samsung', 'splix'],
    'xerox': ['xerox', 'fuji'],
    'lexmark': ['lexmark', 'ppd'],
    'ricoh': ['ricoh'],
    'kyocera': ['kyocera'],
    'oki': ['oki', 'okipage'],
    'panasonic': ['panasonic'],
    'sharp': ['sharp'],
    'toshiba': ['toshiba', 'estudio'],
    'konica': ['konica', 'minolta'],
    'dell': ['dell'],
    'lenovo': ['lenovo'],
    'pantum': ['pantum'],
}


class CupsManager:
    def __init__(self):
        self._ppd_cache = None
        self._ppd_cache_time = 0
        self._cups_checking = False
        self._color_control_cache = {}

    def validate_device_uri(self, device_uri):
        uri = str(device_uri or '').strip()
        if not uri or len(uri) > 2048:
            return False
        allowed = ('usb://', 'ipp://', 'ipps://', 'dnssd://', 'socket://', 'lpd://', 'http://', 'https://')
        return uri.lower().startswith(allowed)

    def make_queue_name(self, display_name, existing_names=None):
        """Create a CUPS-safe ASCII queue name while keeping the UI label intact."""
        import hashlib
        raw = str(display_name or 'Printer').strip()
        ascii_name = re.sub(r'[^A-Za-z0-9_-]+', '_', raw).strip('_')
        if not ascii_name:
            ascii_name = 'Printer_' + hashlib.sha1(raw.encode('utf-8', 'ignore')).hexdigest()[:8]
        ascii_name = ascii_name[:48]
        existing = set(existing_names or [])
        candidate = ascii_name
        counter = 2
        while candidate in existing:
            suffix = f'_{counter}'
            candidate = ascii_name[:48-len(suffix)] + suffix
            counter += 1
        return candidate

    def get_printers(self):
        """Return configured CUPS queues using only command-line tools.

        pycups is deliberately not used in the long-running process. Debian
        Bookworm's python3-cups extension can crash CPython 3.11 when CUPS calls
        overlap subprocess/fork activity in other worker threads. Keeping all
        CUPS interaction in external CLI processes isolates native C code from
        the Flask/Waitress process and removes the GIL crash class entirely.
        """
        return self._get_printers_via_lpstat()

    def _get_printers_via_lpstat(self):
        try:
            devices = subprocess.run(['lpstat', '-v'], capture_output=True, text=True,
                                     timeout=10, env=CUPS_CLI_ENV)
            states = subprocess.run(['lpstat', '-p'], capture_output=True, text=True,
                                    timeout=10, env=CUPS_CLI_ENV)
            accepts = subprocess.run(['lpstat', '-a'], capture_output=True, text=True,
                                     timeout=10, env=CUPS_CLI_ENV)
            default = self._get_default_via_lpstat()
            state_map = {}
            for line in states.stdout.splitlines():
                line = line.strip()
                match = re.match(r'^printer\s+(\S+)\s+(.+)$', line, re.I)
                if not match:
                    continue
                name, text = match.group(1), match.group(2).lower()
                if 'disabled' in text or 'stopped' in text:
                    state_map[name] = ('stopped', 5)
                elif 'now printing' in text or 'printing' in text:
                    state_map[name] = ('printing', 4)
                else:
                    state_map[name] = ('idle', 3)
            accepting = set()
            for line in accepts.stdout.splitlines():
                parts = line.strip().split()
                if parts:
                    accepting.add(parts[0])
            printers = []
            for line in devices.stdout.splitlines():
                match = re.match(r'^device for ([^:]+): (.+)$', line.strip(), re.I)
                if not match:
                    continue
                name, uri = match.group(1), match.group(2)
                state, state_code = state_map.get(name, ('idle', 3))
                make_model = self._extract_make_model(uri, uri.split(':', 1)[0]) or name.replace('_', ' ')
                printers.append({
                    'name': name, 'display_name': name, 'location': '',
                    'state': state, 'state_code': state_code,
                    'is_default': name == default, 'is_shared': True,
                    'accepting': (name in accepting) if accepts.returncode == 0 else state != 'stopped',
                    'device_uri': uri,
                    'make_model': make_model,
                    'detected_model': make_model,
                })
            return printers
        except Exception as exc:
            logger.error("lpstat printer query failed: %s", exc)
            return []

    def _get_default_via_lpstat(self):
        try:
            r = subprocess.run(['lpstat', '-d'], capture_output=True, text=True, timeout=5, env=CUPS_CLI_ENV)
            m = re.search(r'system default destination: (.+)', r.stdout)
            return m.group(1).strip() if m else None
        except Exception:
            return None

    def get_printer(self, name):
        printers = self.get_printers()
        for p in printers:
            if p['name'] == name:
                return p
        return None

    def _cache_color_control(self, name, control):
        self._color_control_cache[name] = (time.time(), control)

    def get_printer_color_control(self, name):
        """Read the current CUPS color control, with a short per-queue TTL."""
        cached = self._color_control_cache.get(name)
        if cached and time.time() - cached[0] < COLOR_CONTROL_CACHE_TTL:
            return cached[1]
        control = {
            'color_known': False,
            'color': False,
            'color_option': None,
            'mono_option': None,
        }
        try:
            result = subprocess.run(['lpoptions', '-p', name, '-l'], capture_output=True,
                                    text=True, timeout=10, env=CUPS_CLI_ENV)
            if result.returncode == 0:
                control = _parse_color_control(result.stdout)
        except Exception as exc:
            logger.debug('get_printer_color_control(%s) failed: %s', name, exc)
        self._cache_color_control(name, control)
        return control


    def get_printer_capabilities(self, name):
        """Return the normalized capability shape expected by cloud V1."""
        capabilities = {
            'known': False,
            'color_known': False,
            'color': False,
            'color_option': None,
            'mono_option': None,
            'duplex': False,
            'paper_sizes': [],
            'default_paper': 'A4',
        }
        try:
            result = subprocess.run(['lpoptions', '-p', name, '-l'], capture_output=True,
                                    text=True, timeout=10, env=CUPS_CLI_ENV)
            if result.returncode != 0:
                return capabilities
            papers = []
            default_paper = ''
            color_control = _parse_color_control(result.stdout)
            self._cache_color_control(name, color_control)
            duplex = False
            paper_aliases = {
                'a4': 'A4', 'a3': 'A3', 'a5': 'A5', 'a6': 'A6',
                'b4': 'B4', 'b5': 'B5', 'b6': 'B6',
                'letter': 'Letter', 'legal': 'Legal', 'executive': 'Executive',
                'statement': 'Statement', 'tabloid': 'Tabloid', 'ledger': 'Ledger',
                '4x6': '4x6', 'photo4x6': '4x6', '5x7': '5x7', 'photo5x7': '5x7',
                'envelope': 'Envelope',
            }
            for raw in result.stdout.splitlines():
                line = raw.strip()
                if not line or ':' not in line:
                    continue
                head, values = line.split(':', 1)
                key = head.split('/', 1)[0].strip().lower()
                raw_tokens = values.strip().split()
                tokens = [token.lstrip('*') for token in raw_tokens]
                lower_tokens = [token.lower() for token in tokens]
                if key in ('pagesize', 'media', 'mediasize'):
                    for raw_token, token in zip(raw_tokens, tokens):
                        clean = token.split('/', 1)[0]
                        normalized = paper_aliases.get(clean.lower())
                        if normalized and normalized not in papers:
                            papers.append(normalized)
                        if raw_token.startswith('*') and normalized:
                            default_paper = normalized
                if key in ('duplex', 'sides'):
                    duplex = any(value not in ('none', 'off', 'onesided', 'one-sided')
                                 for value in lower_tokens)
            if not papers:
                # Most CUPS queues expose at least A4 even if the PPD hides PageSize.
                papers = ['A4']
            if not default_paper or default_paper not in papers:
                default_paper = 'A4' if 'A4' in papers else papers[0]
            capabilities.update({'known': True, 'duplex': duplex,
                                 'paper_sizes': papers, 'default_paper': default_paper})
            capabilities.update(color_control)
        except Exception as exc:
            logger.debug('get_printer_capabilities(%s) failed: %s', name, exc)
        return capabilities

    def get_default_printer(self):
        return self._get_default_via_lpstat()

    def set_default_printer(self, name):
        try:
            subprocess.run(['lpadmin', '-d', name], capture_output=True, timeout=10, check=True)
            return True
        except Exception as e:
            logger.error(f"set_default_printer error: {e}")
            return False

    def discover_devices(self):
        devices = []
        seen_uris = set()

        self._ensure_cups_running()

        try:
            r = subprocess.run(['lpinfo', '-v'],
                             capture_output=True, text=True, timeout=20)
            logger.info(f"lpinfo -v return code: {r.returncode}")
            if r.stderr:
                logger.warning(f"lpinfo stderr: {r.stderr[:500]}")

            for line in r.stdout.splitlines():
                line = line.strip()
                if not line:
                    continue
                logger.debug(f"lpinfo line: {line}")

                parts = line.split(None, 1)
                if len(parts) < 2:
                    continue

                scheme = parts[0].strip().lower()
                uri = parts[1].strip()
                if uri in seen_uris:
                    continue
                seen_uris.add(uri)

                dev_type = 'other'
                uri_lower = uri.lower()
                scheme_lower = scheme.lower()

                if ('usb' in scheme_lower or 'usb' in uri_lower or
                    (scheme_lower == 'direct' and 'usb' in uri_lower)):
                    dev_type = 'usb'
                elif 'socket' in scheme_lower or 'socket://' in uri_lower or '9100' in uri_lower:
                    dev_type = 'network'
                elif 'ipp' in scheme_lower or 'ipp://' in uri_lower or 'ipps://' in uri_lower:
                    dev_type = 'ipp'
                elif 'dnssd' in scheme_lower or 'mdns' in uri_lower:
                    dev_type = 'airprint'
                elif 'lpd' in scheme_lower or 'lpd://' in uri_lower:
                    dev_type = 'lpd'
                elif 'http' in scheme_lower or 'https://' in uri_lower:
                    if '631' in uri or 'ipp' in uri_lower:
                        dev_type = 'ipp'

                if dev_type != 'other':
                    make_model = self._extract_make_model(uri, scheme)
                    devices.append({
                        'uri': uri,
                        'type': dev_type,
                        'make_model': make_model,
                        'display_name': self._make_display_name(uri, make_model, dev_type),
                    })
        except Exception as e:
            logger.error(f"lpinfo discover error: {e}")

        try:
            self._discover_usb_via_lsusb(devices, seen_uris)
        except Exception as e:
            logger.error(f"lsusb discover error: {e}")

        devices = prefer_driverless_devices(devices)
        logger.info(f"Discovered {len(devices)} devices")
        for d in devices:
            logger.info(f"  - [{d['type']}] {d['display_name']}: {d['uri']}")

        return devices

    def _get_available_ppds(self, force_refresh=False):
        import time as _time
        now = _time.time()
        if self._ppd_cache and not force_refresh and (now - self._ppd_cache_time) < 120:
            return self._ppd_cache
        try:
            r = subprocess.run(['lpinfo', '-m'], capture_output=True, text=True, timeout=20)
            ppds = []
            for line in r.stdout.splitlines():
                line = line.strip()
                if not line:
                    continue
                parts = line.split(None, 1)
                if parts:
                    ppds.append(parts[0])
            self._ppd_cache = ppds
            self._ppd_cache_time = now
            return ppds
        except Exception as e:
            logger.warning(f"Failed to get available PPDs: {e}")
            if self._ppd_cache:
                return self._ppd_cache
            return ['everywhere']

    def is_cups_ready(self):
        """Fast non-mutating CUPS health probe for HTTP/healthcheck paths."""
        try:
            pid_ok = subprocess.run(['pgrep', '-x', 'cupsd'], capture_output=True, timeout=3).returncode == 0
            socket_ok = os.path.exists('/var/run/cups/cups.sock')
            if not (pid_ok and socket_ok):
                return False
            probe = subprocess.run(['curl', '-fsS', '--max-time', '2', 'http://127.0.0.1:631/'],
                                   capture_output=True, timeout=4)
            return probe.returncode == 0
        except Exception:
            return False

    def _ensure_cups_running(self):
        """Verify CUPS readiness. The container entrypoint is the only owner of cupsd.

        Starting/restarting cupsd from Flask created races with the foreground CUPS
        process and was especially dangerous while worker threads were already
        active. Python now performs health checking only.
        """
        if self._cups_checking:
            return False
        self._cups_checking = True
        try:
            for attempt in range(15):
                if self.is_cups_ready():
                    return True
                if attempt < 14:
                    time.sleep(1)
            logger.error('CUPS is not ready: pid/socket/http readiness check failed')
            return False
        except Exception as exc:
            logger.error('_ensure_cups_running error: %s', exc)
            return False
        finally:
            self._cups_checking = False

    def _discover_usb_via_lsusb(self, devices, seen_uris):
        found_printers = []

        try:
            for backend in ['/usr/lib/cups/backend/usb', '/usr/libexec/cups/backend/usb']:
                if os.path.exists(backend) and os.access(backend, os.X_OK):
                    logger.info(f"Running CUPS USB backend directly: {backend}")
                    br = subprocess.run([backend], capture_output=True, text=True, timeout=15)
                    logger.info(f"CUPS USB backend output (rc={br.returncode}): {br.stdout[:1000]}")
                    if br.stderr:
                        logger.warning(f"CUPS USB backend stderr: {br.stderr[:500]}")
                    for bline in br.stdout.splitlines():
                        bline = bline.strip()
                        if not bline:
                            continue
                        parts = bline.split()
                        if len(parts) >= 2 and parts[0] in ['direct', 'file', 'network']:
                            uri = parts[1]
                            if 'usb' in uri.lower() and uri not in seen_uris:
                                seen_uris.add(uri)
                                info_part = ' '.join(parts[2:]) if len(parts) > 2 else ''
                                make_model = self._extract_make_model(uri, 'usb') or info_part.strip().strip('"')
                                logger.info(f"CUPS USB backend found: {uri} -> {make_model}")
                                found_printers.append(('backend', uri, make_model))
                    break
        except Exception as e:
            logger.warning(f"CUPS USB backend enumeration failed: {e}")

        try:
            r = subprocess.run(['lsusb'], capture_output=True, text=True, timeout=10)
            if r.returncode == 0:
                non_printer_kws = ['hub', 'controller', 'keyboard', 'mouse', 'kvm', 'root hub',
                                   'ehci', 'xhci', 'uhci', 'hdci', 'linux foundation',
                                   'intel corp', 'corp.', '8087:']
                printer_brand_kws = ['konica', 'minolta', 'bizhub', 'hp', 'hewlett', 'canon', 'epson',
                                     'brother', 'samsung', 'xerox', 'fuji', 'lexmark', 'ricoh',
                                     'kyocera', 'oki', 'panasonic', 'sharp', 'toshiba', 'dell',
                                     'lenovo', 'pantum', 'pcl', 'laser', 'inkjet', 'printer',
                                     'mfp', 'imaging', 'print']
                for line in r.stdout.splitlines():
                    line = line.strip()
                    if not line:
                        continue
                    logger.debug(f"lsusb line: {line}")
                    line_lower = line.lower()
                    is_non_printer = any(kw in line_lower for kw in non_printer_kws)
                    is_printer_brand = any(kw in line_lower for kw in printer_brand_kws)
                    is_printer = any(kw in line_lower for kw in ['printer', 'printing', 'mfp', 'imaging'])
                    if is_printer or (is_printer_brand and not is_non_printer):
                        logger.info(f"lsusb found possible printer: {line}")
                        found_printers.append(('lsusb', line))
        except FileNotFoundError:
            logger.debug("lsusb not available")
        except Exception as e:
            logger.debug(f"lsusb error: {e}")

        usb_dev_path = '/dev/bus/usb'
        usb_node_count = 0
        if os.path.exists(usb_dev_path):
            try:
                import glob
                usb_devs = glob.glob('/dev/bus/usb/*/*')
                usb_node_count = len(usb_devs)
            except Exception as e:
                logger.debug(f"Error listing USB nodes: {e}")

        try:
            import glob
            for sysdev in glob.glob('/sys/bus/usb/devices/*/bInterfaceClass'):
                try:
                    iface_dir = os.path.dirname(sysdev)
                    iface_name = os.path.basename(iface_dir)
                    if ':' not in iface_name:
                        continue
                    dev_name = iface_name.split(':')[0]
                    dev_dir = os.path.join(os.path.dirname(iface_dir), dev_name)
                    if not os.path.isdir(dev_dir):
                        continue
                    with open(sysdev, 'r') as f:
                        cls = f.read().strip()
                    if cls == '07':
                        vid_path = os.path.join(dev_dir, 'idVendor')
                        pid_path = os.path.join(dev_dir, 'idProduct')
                        prod_path = os.path.join(dev_dir, 'product')
                        manuf_path = os.path.join(dev_dir, 'manufacturer')
                        vid = open(vid_path, 'r').read().strip() if os.path.exists(vid_path) else ''
                        pid = open(pid_path, 'r').read().strip() if os.path.exists(pid_path) else ''
                        prod = open(prod_path, 'r').read().strip() if os.path.exists(prod_path) else ''
                        manuf = open(manuf_path, 'r').read().strip() if os.path.exists(manuf_path) else ''
                        name = f"{manuf} {prod}".strip()
                        logger.info(f"sysfs found printer class device: bus={dev_name} VID={vid} PID={pid} name={name}")
                        found_printers.append(('sysfs', vid, pid, name))
                except Exception as ie:
                    logger.debug(f"sysfs device read error: {ie}")
        except Exception as e:
            logger.debug(f"sysfs scan error: {e}")

        has_usb_in_lpinfo = any(d['type'] == 'usb' and '_detected_' not in d['uri'] for d in devices)

        if not has_usb_in_lpinfo:
            for entry in found_printers:
                src = entry[0]
                if src == 'backend':
                    uri, make_model = entry[1], entry[2]
                    if uri not in seen_uris:
                        seen_uris.add(uri)
                        devices.append({
                            'uri': uri,
                            'type': 'usb',
                            'make_model': make_model or 'USB打印机',
                            'display_name': make_model or 'USB打印机',
                        })
                elif src in ('lsusb', 'sysfs'):
                    if src == 'lsusb':
                        line = entry[1]
                        m = re.search(r'ID ([0-9a-fA-F]{4}):([0-9a-fA-F]{4})\s+(.*)', line)
                        if not m:
                            continue
                        vid, pid, desc = m.group(1), m.group(2), m.group(3).strip()
                    else:
                        vid, pid, desc = entry[1], entry[2], entry[3]
                    if not vid or not pid:
                        logger.warning(f"Skipping USB entry with empty VID/PID: {entry}")
                        continue
                    desc_parts = desc.split()
                    make = desc_parts[0] if desc_parts and desc_parts[0] else 'Generic'
                    model_part = ' '.join(desc_parts[1:]) if len(desc_parts) > 1 else (desc if desc else 'printer')
                    make_model = desc if desc else f'USB Printer ({vid}:{pid})'
                    vendor_part = re.sub(r'[^a-zA-Z0-9_-]', '_', make).strip('_') or 'Generic'
                    model_part_safe = re.sub(r'[^a-zA-Z0-9_-]', '_', model_part).strip('_') or 'printer'
                    uri = f"usb://{vendor_part}/{model_part_safe}?vid={vid}&pid={pid}"
                    if uri not in seen_uris:
                        seen_uris.add(uri)
                        devices.append({
                            'uri': uri,
                            'type': 'usb',
                            'make_model': make_model,
                            'display_name': f"{make_model} (USB)",
                        })
                        logger.info(f"Added manual USB device entry: {uri}")

        return {
            'lsusb_printers': [str(e) for e in found_printers],
            'usb_node_count': usb_node_count,
            'dev_usb_exists': os.path.exists(usb_dev_path) or os.path.exists('/dev/usb'),
        }

    def _extract_make_model(self, uri, scheme=''):
        uri_clean = uri.strip()

        for prefix in ['direct ', 'file ', 'network ', 'serial ', 'parallel ']:
            if uri_clean.lower().startswith(prefix):
                uri_clean = uri_clean[len(prefix):].strip()

        uri_lower = uri_clean.lower()

        if 'usb' in scheme.lower() or 'usb://' in uri_lower:
            match = re.search(r'usb://([^/]+)/([^?]+)', uri_clean, re.IGNORECASE)
            if match:
                make = match.group(1).replace('%20', ' ').strip()
                model = match.group(2).split('?')[0].replace('%20', ' ').strip()
                result = f"{make} {model}".strip()
                if result:
                    return result
            match = re.search(r'usb://([^/]+)', uri_clean, re.IGNORECASE)
            if match:
                make = match.group(1).replace('%20', ' ').strip()
                if make:
                    return make

        if 'dnssd://' in uri_lower:
            match = re.search(r'dnssd://([^@]+)@', uri_clean, re.IGNORECASE)
            if match:
                return match.group(1).replace('%20', ' ').strip()
        if 'socket://' in uri_lower:
            match = re.search(r'socket://([^:/]+)', uri_clean, re.IGNORECASE)
            if match:
                return f"网络打印机 ({match.group(1)})"
        if 'ipp://' in uri_lower or 'ipps://' in uri_lower:
            match = re.search(r'ipps?://([^/]+)', uri_clean, re.IGNORECASE)
            if match:
                return f"IPP打印机 ({match.group(1)})"
        if 'lpd://' in uri_lower:
            match = re.search(r'lpd://([^/]+)', uri_clean, re.IGNORECASE)
            if match:
                return f"LPD打印机 ({match.group(1)})"
        return ''

    def _make_display_name(self, uri, make_model, dev_type):
        if make_model:
            return make_model
        if dev_type == 'usb':
            return 'USB打印机'
        if dev_type == 'network':
            m = re.search(r'socket://([^:/]+)', uri)
            if m:
                return f'网络打印机 ({m.group(1)})'
            return '网络打印机'
        if dev_type == 'ipp' or dev_type == 'airprint':
            return 'IPP/AirPrint打印机'
        if dev_type == 'lpd':
            return 'LPD打印机'
        return uri[:60]

    def get_debug_info(self):
        info = {}

        def safe_str(v):
            if v is None:
                return ''
            if isinstance(v, bytes):
                try:
                    return v.decode('utf-8', errors='replace')
                except Exception:
                    return str(v)
            return str(v)

        try:
            self._ensure_cups_running()
            import time
            time.sleep(1)
            r = subprocess.run(['lpinfo', '-v'], capture_output=True, text=True, timeout=15)
            info['lpinfo_returncode'] = r.returncode
            info['lpinfo_stdout'] = safe_str(r.stdout)[:3000]
            info['lpinfo_stderr'] = safe_str(r.stderr)[:1000]
            info['lpinfo_lines'] = []
            for line in safe_str(r.stdout).splitlines():
                line = line.strip()
                if line:
                    info['lpinfo_lines'].append(line)
        except Exception as e:
            info['lpinfo_error'] = str(e)

        try:
            r = subprocess.run(['lsusb'], capture_output=True, text=True, timeout=10)
            info['lsusb_returncode'] = r.returncode
            info['lsusb_stdout'] = safe_str(r.stdout)
        except FileNotFoundError:
            info['lsusb_error'] = 'lsusb not found (install usbutils)'
        except Exception as e:
            info['lsusb_error'] = str(e)

        info['usb_dev_nodes'] = []
        info['usb_backend_exists'] = False
        info['usb_backend_executable'] = False
        info['usb_backend_output'] = ''
        try:
            import glob
            if os.path.exists('/dev/bus/usb'):
                info['usb_dev_nodes'] = glob.glob('/dev/bus/usb/*/*')[:30]
            for backend_path in ['/usr/lib/cups/backend/usb', '/usr/libexec/cups/backend/usb', '/usr/lib/cups/backend-available/usb']:
                if os.path.exists(backend_path):
                    info['usb_backend_exists'] = True
                    info['usb_backend_path'] = backend_path
                    info['usb_backend_executable'] = os.access(backend_path, os.X_OK)
                    try:
                        br = subprocess.run([backend_path], capture_output=True, text=True, timeout=10)
                        info['usb_backend_output'] = safe_str(br.stdout)[:2000]
                        info['usb_backend_stderr'] = safe_str(br.stderr)[:500]
                    except Exception as be:
                        info['usb_backend_error'] = str(be)
                    break
        except Exception as e:
            info['usb_debug_error'] = str(e)

        info['dev_usb_exists'] = os.path.exists('/dev/usb')
        info['dev_bus_usb_exists'] = os.path.exists('/dev/bus/usb')
        info['cups_running'] = False
        try:
            r = subprocess.run(['pgrep', 'cupsd'], capture_output=True, text=True, timeout=5)
            info['cups_running'] = r.returncode == 0
            info['cupsd_pids'] = safe_str(r.stdout).strip()
        except Exception:
            pass

        try:
            r = subprocess.run(['lpstat', '-r'], capture_output=True, text=True, timeout=5)
            info['lpstat_r'] = safe_str(r.stdout) + safe_str(r.stderr)
        except Exception as e:
            info['lpstat_r_error'] = str(e)

        try:
            r = subprocess.run(['lpstat', '-v'], capture_output=True, text=True, timeout=10, env=CUPS_CLI_ENV)
            info['lpstat_v_stdout'] = safe_str(r.stdout)[:2000]
            info['lpstat_v_stderr'] = safe_str(r.stderr)[:500]
        except Exception as e:
            info['lpstat_v_error'] = str(e)

        info['cups_error_log'] = ''
        for logpath in ['/var/log/cups/error_log', '/var/log/cups/cupsd-start.log', '/var/log/cups/cupsd-start2.log']:
            try:
                if os.path.exists(logpath):
                    with open(logpath, 'r', errors='replace') as f:
                        info['cups_error_log'] += f'\n=== {logpath} (last 30 lines) ===\n'
                        lines = f.readlines()
                        info['cups_error_log'] += ''.join(lines[-30:])
            except Exception:
                pass

        info['printers'] = self.get_printers()
        return info

    def recommend_driver(self, make_model):
        driver, brand, _ = preferred_driver(make_model, '', self.get_ppd_drivers())
        return driver, brand

    def get_driver_plan(self, make_model='', device_uri=''):
        """Return ordered, explainable driver candidates without side effects."""
        return driver_candidates(make_model, device_uri, self._get_available_ppds())

    def _detect_printer_info(self):
        info_list = []
        try:
            usb_base = '/dev/usb'
            if os.path.exists(usb_base):
                pass
            r = subprocess.run(['lsusb'], capture_output=True, text=True, timeout=5)
            if r.returncode == 0:
                for line in r.stdout.splitlines():
                    if any(kw in line.lower() for kw in ['printer', 'printing', 'mfp', '一体机']):
                        parts = line.split(':', 2)
                        if len(parts) >= 3:
                            info_list.append(parts[2].strip())
        except Exception:
            pass
        return info_list

    def _model_words(self, text):
        if not text:
            return []
        cleaned = re.sub(r'[^a-z0-9]+', ' ', text.lower())
        words = [w for w in cleaned.split() if len(w) >= 2]
        return words

    def _score_ppd_match(self, drv_lower, words, brand=None):
        score = 0
        digit_matches = 0
        brand_words = {'hp', 'canon', 'epson', 'brother', 'samsung', 'xerox',
                       'pantum', 'lexmark', 'konica', 'minolta', 'lenovo',
                       'ricoh', 'kyocera', 'oki', 'dell', 'toshiba', 'sharp',
                       'panasonic', 'hewlett', 'packard'}
        series_words = {'laserjet', 'deskjet', 'officejet', 'photosmart', 'envy',
                        'pixma', 'imageclass', 'imagerunner',
                        'workforce', 'ecotank', 'stylus', 'expression',
                        'bizhub', 'pagepro', 'workcentre', 'phaser', 'docuprint',
                        'ecosys', 'xpress', 'mfc', 'dcp', 'hl', 'fax',
                        'lbp', 'mf', 'scx', 'ml', 'clp', 'clx', 'sp', 'mp',
                        'fs', 'kx'}
        for w in words:
            if len(w) < 2:
                continue
            if w in drv_lower:
                if w.isdigit() and len(w) >= 3:
                    score += 5
                    digit_matches += 1
                elif w in series_words:
                    score += 3
                elif w in brand_words:
                    score += 1
                elif len(w) >= 3:
                    score += 2
        if brand and brand in drv_lower:
            score += 1
        if digit_matches == 0 and score > 2:
            score = min(score, 2)
        return score

    def _find_best_matching_ppd(self, make_model, device_uri=''):
        # Compatibility entry point used by add_printer. Selection is now
        # centralized in driver_strategy.py; the old heuristics below remain
        # unreachable until removed after one release of compatibility testing.
        selected, _, _ = preferred_driver(make_model, device_uri, self._get_available_ppds())
        return selected
        # Legacy implementation retained below for rollback reference.
        if not make_model and not device_uri:
            return self._get_generic_ppd()
        model_lower = (make_model or '').lower()
        uri_lower = (device_uri or '').lower()
        is_usb = 'usb://' in uri_lower
        search_text = model_lower + ' ' + uri_lower

        try:
            available_ppds = self._get_available_ppds()

            builtin_generic_pcl = None
            builtin_generic_ps = None
            driverless_matches = []
            gutenprint_matches = []
            escpr_matches = []
            brlaser_matches = []
            hp_matches = []
            min12xxw_matches = []
            foo2zjs_matches = []
            splix_matches = []
            foomatic_matches = []
            cups_filters_matches = []
            other_matches = []

            for drv in available_ppds:
                dl = drv.lower()
                if 'everywhere' in dl or 'driverless' in dl:
                    driverless_matches.append(drv)
                elif 'drv:///sample.drv/generpcl.ppd' in dl:
                    builtin_generic_pcl = drv
                elif 'drv:///sample.drv/generic.ppd' in dl and 'postscript' in dl:
                    builtin_generic_ps = drv
                elif 'gutenprint' in dl or 'stp-' in dl:
                    gutenprint_matches.append(drv)
                elif 'escpr' in dl:
                    escpr_matches.append(drv)
                elif 'brlaser' in dl:
                    brlaser_matches.append(drv)
                elif 'hpcups' in dl or 'hplip' in dl or 'hpijs' in dl:
                    hp_matches.append(drv)
                elif 'min12xxw' in dl:
                    min12xxw_matches.append(drv)
                elif 'splix' in dl or 'qdpx' in dl:
                    splix_matches.append(drv)
                elif 'foo2zjs' in dl or 'foo2xqx' in dl or 'foo2hiperc' in dl or \
                     'foo2oak' in dl or 'foo2qpdl' in dl or 'foo2lava' in dl or \
                     'foo2slx' in dl or 'foo2hbpl' in dl or 'zjs:' in dl:
                    foo2zjs_matches.append(drv)
                elif 'foomatic' in dl:
                    foomatic_matches.append(drv)
                elif 'cupsfilters' in dl or 'cf-' in dl or 'rastertopdf' in dl:
                    cups_filters_matches.append(drv)
                elif not dl.startswith('drv:///'):
                    other_matches.append(drv)

            words = self._model_words(search_text)
            brand = self._detect_brand(search_text)
            is_laser = bool(re.search(r'laser|hl-?\d|mfc-?\d|dcp-?\d|lj|pcl|laserjet|bizhub|phaser|workcentre|ecosys|lbp|sp\s?\d|ml-?\d|scx-?\d', model_lower))
            is_hbp = bool(re.search(r'cmd:.*hbp|mfg:brother;.*cmd:|hl-?2260|hl-?2260d|hl-?2260dn', model_lower + ' ' + uri_lower))

            def best_in_list(drv_list, must_contain_any=None, exclude=None):
                best = None
                best_score = 0
                for d in drv_list:
                    dl = d.lower()
                    if exclude and any(x in dl for x in exclude):
                        continue
                    if must_contain_any and not any(x in dl for x in must_contain_any):
                        continue
                    s = self._score_ppd_match(dl, words, brand=brand)
                    if s > best_score:
                        best_score = s
                        best = d
                return best, best_score

            is_network = (not is_usb) and ('://' in uri_lower)
            is_ipp = bool(re.search(r'ipps?://|socket://|lpd://|dnssd://|mdns', uri_lower))

            def _generic_pcl():
                pxl = [d for d in foomatic_matches if 'pxlmono' in d.lower() and 'generic' in d.lower()]
                if pxl:
                    return pxl[0]
                if builtin_generic_pcl:
                    return builtin_generic_pcl
                return None

            def _generic_ps():
                if builtin_generic_ps:
                    return builtin_generic_ps
                return None

            def _generic_laser():
                pcl = _generic_pcl()
                if pcl:
                    return pcl
                return _generic_ps()

            if is_network:
                logger.info(f"Network printer detected, trying IPP Everywhere/driverless first")
                if driverless_matches:
                    logger.info(f"Using driverless/IPP Everywhere for network printer")
                    return 'everywhere'
                for d in driverless_matches:
                    if 'everywhere' in d.lower() or 'driverless' in d.lower():
                        logger.info(f"Selected driverless driver: {d}")
                        return d

            if brand == 'brother':
                brlaser_supported = bool(re.search(
                    r'hl-?\s*[0-9]{4}[a-z]?|hl-?l?[0-9]{4}[a-z]?|dcp-?[0-9]{4}[a-z]?|mfc-?[0-9]{4}[a-z]?|'
                    r'fax-?[0-9]{4}[a-z]?|hl-?2[0-9]{3}|dcp-?[78][0-9]{3}|mfc-?[789][0-9]{3}|'
                    r'hl-?l?23[0-9]{2}d?w?|hl-?22[0-9]{2}d?w?|dcp-?l?25[0-9]{2}d?w?|'
                    r'mfc-?l?27[0-9]{2}d?w?|hl-?l23[0-9]{2}|fax-2840',
                    model_lower))
                cand, sc = best_in_list(brlaser_matches)
                if cand and sc >= 2 and (brlaser_supported or sc >= 3) and not is_hbp:
                    logger.info(f"Selected Brother brlaser driver: {cand} (score={sc})")
                    return cand
                cand, sc = best_in_list(foo2zjs_matches, must_contain_any=['brother', 'hl-', 'hbp', 'zjs'])
                if cand and sc >= 2:
                    logger.info(f"Selected foo2zjs Brother driver: {cand} (score={sc})")
                    return cand
                cand, sc = best_in_list(foomatic_matches, must_contain_any=['brother', 'hl22', 'hl-22'])
                if cand and sc >= 4:
                    logger.info(f"Selected Foomatic Brother driver: {cand} (score={sc})")
                    return cand
                cand, sc = best_in_list(gutenprint_matches, must_contain_any=['brother'])
                if cand and sc >= 3:
                    logger.info(f"Selected Gutenprint Brother driver: {cand} (score={sc})")
                    return cand
                if brlaser_matches and not is_hbp:
                    cand, sc = best_in_list(brlaser_matches)
                    if cand:
                        logger.info(f"Brother: fallback to brlaser driver: {cand} (score={sc})")
                        return cand
                cand, sc = best_in_list(foomatic_matches, must_contain_any=['brother'])
                if cand:
                    logger.info(f"Selected Foomatic Brother driver (generic): {cand}")
                    return cand
                cand, sc = best_in_list(other_matches, must_contain_any=['brother'])
                if cand:
                    logger.info(f"Selected custom Brother driver: {cand}")
                    return cand
                if is_laser or is_hbp:
                    laserjet_drv = [d for d in foomatic_matches if 'laserjet' in d.lower() and ('pxl' in d.lower() or 'pcl' in d.lower())]
                    if laserjet_drv:
                        logger.info(f"Brother laser/HBP: using LaserJet PCL driver: {laserjet_drv[0]}")
                        return laserjet_drv[0]
                    pcl = _generic_pcl()
                    if pcl:
                        logger.info(f"Brother laser/HBP: using Generic PCL driver: {pcl}")
                        return pcl
                    if builtin_generic_pcl:
                        logger.info(f"Brother: using builtin Generic PCL driver")
                        return builtin_generic_pcl

            elif brand == 'hp':
                cand, sc = best_in_list(hp_matches)
                if cand and sc >= 2:
                    logger.info(f"Selected HP hpcups/hpijs driver: {cand} (score={sc})")
                    return cand
                cand, sc = best_in_list(foomatic_matches, must_contain_any=['hp', 'hewlett', 'laserjet', 'deskjet', 'officejet', 'photosmart'])
                if cand and sc >= 3:
                    logger.info(f"Selected Foomatic HP driver: {cand} (score={sc})")
                    return cand
                cand, sc = best_in_list(gutenprint_matches, must_contain_any=['hp', 'hewlett'])
                if cand:
                    logger.info(f"Selected Gutenprint HP driver: {cand}")
                    return cand
                cand, sc = best_in_list(other_matches, must_contain_any=['hp', 'hewlett'])
                if cand:
                    logger.info(f"Selected custom HP driver: {cand}")
                    return cand
                if is_laser:
                    pcl = _generic_pcl()
                    if pcl:
                        logger.info(f"HP laser: using Generic PCL driver: {pcl}")
                        return pcl
                foomatic_lj = [d for d in foomatic_matches if 'laserjet' in d.lower()]
                if foomatic_lj:
                    logger.info(f"Selected Foomatic LaserJet: {foomatic_lj[0]}")
                    return foomatic_lj[0]

            elif brand == 'canon':
                cand, sc = best_in_list(foomatic_matches, must_contain_any=['canon', 'lbp', 'imageclass', 'pixma', 'mf ', 'mf4', 'mf6', 'mf8'])
                if cand and sc >= 3:
                    logger.info(f"Selected Foomatic Canon driver: {cand} (score={sc})")
                    return cand
                cand, sc = best_in_list(gutenprint_matches, must_contain_any=['canon', 'bjc', 'pixma', 'lbp'])
                if cand:
                    logger.info(f"Selected Gutenprint Canon driver: {cand}")
                    return cand
                cand, sc = best_in_list(other_matches, must_contain_any=['canon', 'cnijfilter', 'ufr'])
                if cand:
                    logger.info(f"Selected custom Canon driver: {cand}")
                    return cand
                if is_laser:
                    pcl = _generic_pcl()
                    if pcl:
                        logger.info(f"Canon laser: using Generic PCL driver: {pcl}")
                        return pcl
                ps = _generic_ps()
                if ps:
                    return ps

            elif brand == 'epson':
                cand, sc = best_in_list(escpr_matches)
                if cand and sc >= 2:
                    logger.info(f"Selected Epson ESC/P-R driver: {cand} (score={sc})")
                    return cand
                cand, sc = best_in_list(foomatic_matches, must_contain_any=['epson', 'stylus'])
                if cand and sc >= 3:
                    logger.info(f"Selected Foomatic Epson driver: {cand} (score={sc})")
                    return cand
                cand, sc = best_in_list(gutenprint_matches, must_contain_any=['epson', 'stylus'])
                if cand:
                    logger.info(f"Selected Gutenprint Epson driver: {cand}")
                    return cand
                cand, sc = best_in_list(other_matches, must_contain_any=['epson', 'escpr'])
                if cand:
                    logger.info(f"Selected custom Epson driver: {cand}")
                    return cand
                if escpr_matches:
                    logger.info(f"Using first available ESC/P-R driver: {escpr_matches[0]}")
                    return escpr_matches[0]

            elif brand in ('samsung', 'xerox', 'dell', 'toshiba', 'fujixerox'):
                cand, sc = best_in_list(splix_matches)
                if cand and sc >= 2:
                    logger.info(f"Selected Splix (SPL) driver for {brand}: {cand} (score={sc})")
                    return cand
                cand, sc = best_in_list(foo2zjs_matches, must_contain_any=['samsung', 'xerox', 'qpdl', 'hbpl', 'spl', 'fuji'])
                if cand and sc >= 2:
                    logger.info(f"Selected foo2zjs family driver for {brand}: {cand} (score={sc})")
                    return cand
                search_any = [brand, 'samsung', 'xerox', 'fuji', 'dell', 'toshiba']
                cand, sc = best_in_list(foomatic_matches, must_contain_any=search_any)
                if cand and sc >= 3:
                    logger.info(f"Selected Foomatic driver for {brand}: {cand} (score={sc})")
                    return cand
                cand, sc = best_in_list(gutenprint_matches, must_contain_any=search_any)
                if cand:
                    logger.info(f"Selected Gutenprint driver for {brand}: {cand}")
                    return cand
                cand, sc = best_in_list(other_matches, must_contain_any=search_any)
                if cand:
                    logger.info(f"Selected custom driver for {brand}: {cand}")
                    return cand
                if is_laser:
                    pcl = _generic_pcl()
                    if pcl:
                        logger.info(f"{brand} laser: using Generic PCL driver: {pcl}")
                        return pcl

            elif brand in ('konica', 'minolta'):
                is_pagepro = bool(re.search(r'pagepro|page[\s_-]*pro|1200w|1250w|1300w|1350w|1400w|13[0-9]{2}w|14[0-9]{2}w', model_lower))
                is_bizhub = 'bizhub' in model_lower
                if min12xxw_matches and is_pagepro and not is_bizhub:
                    cand, sc = best_in_list(min12xxw_matches)
                    if cand:
                        logger.info(f"Selected min12xxw driver for Minolta PagePro: {cand}")
                        return cand
                cand, sc = best_in_list(foo2zjs_matches, must_contain_any=['minolta', 'konica', 'bizhub', 'zjs'])
                if cand and sc >= 2:
                    logger.info(f"Selected foo2zjs (ZJS) driver for Konica Minolta: {cand} (score={sc})")
                    return cand
                cand, sc = best_in_list(foomatic_matches, must_contain_any=['minolta', 'konica', 'bizhub'])
                if cand and sc >= 2:
                    logger.info(f"Selected Foomatic Konica Minolta driver: {cand} (score={sc})")
                    return cand
                cand, sc = best_in_list(gutenprint_matches, must_contain_any=['minolta', 'konica', 'bizhub'])
                if cand:
                    logger.info(f"Selected Gutenprint Konica Minolta driver: {cand}")
                    return cand
                cand, sc = best_in_list(other_matches, must_contain_any=['minolta', 'konica', 'bizhub', 'km'])
                if cand:
                    logger.info(f"Selected custom Konica Minolta driver: {cand}")
                    return cand
                if is_bizhub:
                    pcl = _generic_pcl()
                    if pcl:
                        logger.info(f"Konica Minolta bizhub (PCL): using Generic PCL driver: {pcl}")
                        return pcl
                    ps = _generic_ps()
                    if ps:
                        return ps
                foomatic_zjs = [d for d in foomatic_matches if 'zjs' in d.lower() and ('minolta' in d.lower() or 'konica' in d.lower())]
                if foomatic_zjs:
                    logger.info(f"Selected Foomatic ZJS driver: {foomatic_zjs[0]}")
                    return foomatic_zjs[0]

            elif brand == 'pantum':
                cand, sc = best_in_list(foo2zjs_matches, must_contain_any=['pantum', 'zjs', 'qpdl', 'hbpl'])
                if cand and sc >= 2:
                    logger.info(f"Selected foo2zjs family driver for Pantum: {cand} (score={sc})")
                    return cand
                cand, sc = best_in_list(foomatic_matches, must_contain_any=['pantum'])
                if cand:
                    logger.info(f"Selected Foomatic Pantum driver: {cand}")
                    return cand
                cand, sc = best_in_list(gutenprint_matches, must_contain_any=['pantum'])
                if cand:
                    logger.info(f"Selected Gutenprint Pantum driver: {cand}")
                    return cand
                cand, sc = best_in_list(other_matches, must_contain_any=['pantum'])
                if cand:
                    logger.info(f"Selected custom Pantum driver: {cand}")
                    return cand
                pcl = _generic_pcl()
                if pcl:
                    logger.info(f"Pantum: using Generic PCL driver: {pcl}")
                    return pcl

            elif brand == 'lexmark':
                cand, sc = best_in_list(foomatic_matches, must_contain_any=['lexmark'])
                if cand and sc >= 2:
                    logger.info(f"Selected Foomatic Lexmark driver: {cand} (score={sc})")
                    return cand
                cand, sc = best_in_list(foo2zjs_matches, must_contain_any=['lexmark', 'hiperc', 'qpdl'])
                if cand:
                    logger.info(f"Selected foo2zjs/foo2hiperc for Lexmark: {cand}")
                    return cand
                cand, sc = best_in_list(gutenprint_matches, must_contain_any=['lexmark'])
                if cand:
                    logger.info(f"Selected Gutenprint Lexmark driver: {cand}")
                    return cand
                pcl = _generic_pcl()
                if pcl:
                    logger.info(f"Lexmark: using Generic PCL driver: {pcl}")
                    return pcl

            elif brand in ('ricoh', 'kyocera', 'oki', 'sharp', 'panasonic', 'fujixerox', 'fuji'):
                search_any = list(set([brand, 'ricoh', 'kyocera', 'oki', 'sharp', 'panasonic', 'fuji', 'xerox']))
                cand, sc = best_in_list(foomatic_matches, must_contain_any=search_any)
                if cand and sc >= 2:
                    logger.info(f"Selected Foomatic driver for {brand}: {cand} (score={sc})")
                    return cand
                cand, sc = best_in_list(gutenprint_matches, must_contain_any=search_any)
                if cand:
                    logger.info(f"Selected Gutenprint driver for {brand}: {cand}")
                    return cand
                cand, sc = best_in_list(foo2zjs_matches, must_contain_any=search_any)
                if cand:
                    logger.info(f"Selected foo2zjs driver for {brand}: {cand}")
                    return cand
                cand, sc = best_in_list(other_matches, must_contain_any=search_any)
                if cand:
                    logger.info(f"Selected custom driver for {brand}: {cand}")
                    return cand
                if is_laser:
                    pcl = _generic_pcl()
                    if pcl:
                        logger.info(f"{brand} laser: using Generic PCL driver: {pcl}")
                        return pcl
                ps = _generic_ps()
                if ps:
                    return ps

            elif brand == 'lenovo':
                cand, sc = best_in_list(splix_matches)
                if cand:
                    logger.info(f"Selected Splix for Lenovo: {cand}")
                    return cand
                cand, sc = best_in_list(foomatic_matches, must_contain_any=['lenovo'])
                if cand:
                    logger.info(f"Selected Foomatic Lenovo driver: {cand}")
                    return cand
                pcl = _generic_pcl()
                if pcl:
                    logger.info(f"Lenovo: using Generic PCL driver: {pcl}")
                    return pcl

            cand, sc = best_in_list(other_matches)
            if cand and sc >= 4:
                logger.info(f"Selected specific custom driver: {cand} (score={sc})")
                return cand

            cand, sc = best_in_list(gutenprint_matches)
            if cand and sc >= 4:
                logger.info(f"Selected high-confidence Gutenprint driver: {cand} (score={sc})")
                return cand

            cand, sc = best_in_list(foomatic_matches)
            if cand and sc >= 4:
                logger.info(f"Selected high-confidence Foomatic driver: {cand} (score={sc})")
                return cand

            if is_laser:
                pcl = _generic_pcl()
                if pcl:
                    logger.info(f"Using Generic PCL laser driver: {pcl}")
                    return pcl
            ps = _generic_ps()
            if ps:
                logger.info(f"Using Generic PostScript driver: {ps}")
                return ps
            return self._get_generic_ppd()
        except Exception as e:
            logger.debug(f"find_best_matching_ppd error: {e}")
        return self._get_generic_ppd()

    def _detect_brand(self, text):
        text_l = text.lower().replace('_', ' ').replace('-', ' ')
        brand_map = {
            'hp': ['hewlett', 'hp ', ' hp', 'hplaserjet', 'laserjet', 'deskjet', 'officejet', 'photosmart', 'envy'],
            'canon': ['canon', 'imageclass', 'pixma', 'imagerunner', 'lbp', 'mf'],
            'epson': ['epson', 'ecotank', 'workforce', 'stylus', 'expression', 'et-'],
            'brother': ['brother'],
            'samsung': ['samsung', 'xpress', 'ml-', 'scx-', 'clp-', 'clx-'],
            'xerox': ['xerox', 'fuji xerox', 'fujixerox', 'workcentre', 'phaser', 'docuprint'],
            'pantum': ['pantum', '奔图'],
            'lexmark': ['lexmark'],
            'konica': ['konica', 'minolta', 'bizhub'],
            'lenovo': ['lenovo', '联想'],
            'ricoh': ['ricoh', '理光', 'aficio', 'sp ', 'mp '],
            'kyocera': ['kyocera', '京瓷', 'ecosys', 'fs-'],
            'oki': ['oki ', ' oki', 'okidata'],
            'dell': ['dell '],
            'toshiba': ['toshiba', '东芝', 'e-studio'],
            'sharp': ['sharp', '夏普'],
            'panasonic': ['panasonic', '松下', 'kx-'],
        }
        for brand, keywords in brand_map.items():
            for kw in keywords:
                if kw in text_l:
                    return brand
        if re.search(r'\bhp\b', text_l):
            return 'hp'
        if re.search(r'\bh[lmdc]\w*\d', text_l) or re.search(r'\bmfc\w*\d', text_l) or re.search(r'\bdcp\w*\d', text_l):
            return 'brother'
        if re.search(r'\bml\d', text_l) or re.search(r'\bscx\d', text_l):
            return 'samsung'
        return None

    def _get_generic_ppd(self):
        try:
            available_ppds = self._get_available_ppds()
            foomatic_pxlmono = None
            foomatic_ljet4 = None
            generic_ps = None
            generic_pcl = None
            for drv in available_ppds:
                dl = drv.lower()
                if 'foomatic' in dl and 'pxlmono' in dl and 'generic' in dl:
                    foomatic_pxlmono = drv
                elif 'foomatic' in dl and ('ljet4' in dl or 'laserjet' in dl) and 'generic' in dl:
                    foomatic_ljet4 = drv
                elif 'drv:///sample.drv/generic.ppd' in dl and 'postscript' in dl:
                    generic_ps = drv
                elif 'drv:///sample.drv/generpcl.ppd' in dl:
                    generic_pcl = drv
            if foomatic_pxlmono:
                return foomatic_pxlmono
            if foomatic_ljet4:
                return foomatic_ljet4
            if generic_ps:
                return generic_ps
            if generic_pcl:
                return generic_pcl
            for drv in available_ppds:
                dl = drv.lower()
                if 'everywhere' in dl:
                    return drv
        except Exception:
            pass
        return 'everywhere'

    def add_printer(self, name, device_uri, ppd_file=None, driver_name=None, location='', description=''):
        name = re.sub(r'[^a-zA-Z0-9_-]', '_', str(name or '')).strip('_')
        if not name:
            return False, '打印队列名称无效'
        if not self.validate_device_uri(device_uri):
            return False, '不支持或无效的打印机连接 URI'
        if not self._ensure_cups_running():
            return False, 'CUPS 尚未就绪，请稍后重试'

        # ipp-usb exposes compatible USB printers as local IPP endpoints. Prefer
        # that endpoint so capabilities survive and no legacy PPD is guessed.
        if str(device_uri).lower().startswith('usb://'):
            driverless_uri = self._find_driverless_uri_for_usb(description or device_uri)
            if driverless_uri:
                logger.info('Replacing USB URI with driverless URI: %s', driverless_uri)
                device_uri = driverless_uri

        available_ppds = self._get_available_ppds()
        plan = driver_candidates(description or device_uri, device_uri, available_ppds)
        candidates = plan.get('candidates') or []
        explicit_driver = bool(driver_name or ppd_file)

        # Reject stale/cross-model selections from a page opened before the PPD
        # catalog changed. Explicit generic choices are allowed only through the
        # advanced form; automatic setup never silently falls back to a low
        # confidence generic PCL/PS profile.
        if driver_name:
            allowed = {item.get('driver') for item in candidates}
            if candidates and driver_name not in allowed:
                logger.warning("Rejected stale/unsafe driver '%s'", driver_name)
                driver_name = None
                explicit_driver = False

        effective_ppd = None
        if ppd_file and os.path.exists(ppd_file):
            effective_ppd = ('file', ppd_file)
        elif driver_name and self._validate_ppd_name(driver_name):
            effective_ppd = ('model', driver_name)

        if not effective_ppd:
            first = candidates[0] if candidates else None
            if not first:
                return False, '未找到可用驱动，请先在“驱动管理”安装或导入厂商驱动'
            confidence = float(first.get('confidence') or 0)
            if not plan.get('safe_auto_add'):
                return False, (plan.get('warning') or
                               '未找到可靠型号驱动；为避免空白页/乱码，已停止自动使用通用驱动')
            drv = first.get('driver')
            if not drv or not self._validate_ppd_name(drv):
                return False, '推荐驱动不可用，请刷新驱动列表后重试'
            effective_ppd = ('model', drv)

        ppd_type, ppd_val = effective_ppd

        def try_lpadmin(kind, value):
            cmd = ['lpadmin', '-p', name, '-v', device_uri]
            cmd.extend(['-P', value] if kind == 'file' else ['-m', value])
            cmd.extend(['-o', 'printer-is-shared=true', '-o', 'auth-info-required=none'])
            if description:
                cmd.extend(['-D', description])
            if location:
                cmd.extend(['-L', location])
            logger.info('Running lpadmin: %s', ' '.join(cmd))
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=30, env=CUPS_CLI_ENV)
            err = (r.stderr or '').strip()
            if r.returncode != 0:
                logger.warning('lpadmin failed (rc=%s): %s', r.returncode, err)
                return False, err or 'lpadmin failed'
            subprocess.run(['cupsaccept', name], capture_output=True, timeout=10, env=CUPS_CLI_ENV)
            subprocess.run(['cupsenable', name], capture_output=True, timeout=10, env=CUPS_CLI_ENV)
            return True, 'ok'

        ok, msg = try_lpadmin(ppd_type, ppd_val)
        if not ok:
            # Only a genuine driverless endpoint is safe to retry with everywhere.
            if is_driverless_uri(device_uri) and ppd_val != 'everywhere':
                ok, msg = try_lpadmin('model', 'everywhere')
            if not ok:
                return False, msg

        time.sleep(0.4)
        created = self.get_printer(name)
        if not created:
            return False, 'CUPS 未能验证新打印队列，请查看诊断日志'
        return True, f'打印机已添加，驱动: {ppd_val}'

    def _find_driverless_uri_for_usb(self, model_hint=''):
        """Find a unique IPP endpoint exposed by ipp-usb for a USB device."""
        try:
            result = subprocess.run(['lpinfo', '-v'], capture_output=True,
                                    text=True, timeout=15)
            hint = str(model_hint or '').lower()
            candidates = []
            for line in result.stdout.splitlines():
                parts = line.strip().split(None, 1)
                if len(parts) != 2:
                    continue
                uri = parts[1].strip()
                low = uri.lower()
                if not any(token in low for token in ('ipp://', 'ipps://', 'dnssd://')):
                    continue
                if 'localhost' in low or (hint and any(token in low for token in re.findall(r'[a-z0-9]{3,}', hint))):
                    candidates.append(uri)
            return candidates[0] if len(candidates) == 1 else None
        except Exception as e:
            logger.debug(f"driverless USB lookup skipped: {e}")
            return None

    def _validate_ppd_name(self, ppd_name):
        if not ppd_name:
            return False
        if ppd_name in ('everywhere', 'raw', 'none'):
            return True
        if ppd_name.startswith('drv:///'):
            return True
        if os.path.isabs(ppd_name) and os.path.exists(ppd_name):
            return True
        if self._find_ppd_path(ppd_name):
            return True
        try:
            for drv in self._get_available_ppds():
                if drv == ppd_name:
                    return True
        except Exception:
            pass
        return False

    def _ppd_exists(self, ppd_name):
        if not ppd_name:
            return False
        if self._find_ppd_path(ppd_name):
            return True
        try:
            r = subprocess.run(['lpinfo', '-m'], capture_output=True, text=True, timeout=15)
            for line in r.stdout.splitlines():
                if line.startswith(ppd_name + ' '):
                    return True
        except Exception:
            pass
        return False

    def _find_ppd_path(self, ppd_rel):
        if not ppd_rel:
            return None
        ppd_dirs = ['/usr/share/cups/model', '/usr/share/ppd']
        for d in ppd_dirs:
            full = os.path.join(d, ppd_rel)
            if os.path.exists(full):
                return full
        for d in ppd_dirs:
            if not os.path.isdir(d):
                continue
            for root, dirs, files in os.walk(d):
                for f in files:
                    if f == ppd_rel:
                        return os.path.join(root, f)
        return None

    def delete_printer(self, name):
        """Delete one CUPS queue without loading pycups in-process."""
        logger.info("Deleting printer: %s", name)
        if not name:
            return False
        raw = str(name).strip()
        candidates = []
        for candidate in (raw, raw.replace(' ', '_'), raw.replace('_', ' ')):
            if candidate and candidate not in candidates:
                candidates.append(candidate)

        existing = {p.get('name') for p in self.get_printers()}
        targets = []
        normalized = raw.replace('_', ' ').lower()
        for candidate in candidates:
            if candidate in existing or candidate.replace('_', ' ').lower() == normalized:
                targets.append(candidate)
        for configured in existing:
            if configured and configured.replace('_', ' ').lower() == normalized and configured not in targets:
                targets.append(configured)
        if not targets:
            targets = [raw]

        for target in targets:
            for cmd in (['cancel', '-a', target], ['cupsdisable', target], ['cupsreject', target]):
                try:
                    subprocess.run(cmd, capture_output=True, text=True, timeout=8)
                except Exception:
                    pass
            try:
                result = subprocess.run(['lpadmin', '-x', target], capture_output=True, text=True, timeout=15)
                if result.returncode != 0 and result.stderr:
                    logger.debug("lpadmin -x %s: %s", target, result.stderr.strip()[:300])
            except Exception as exc:
                logger.warning("lpadmin -x %s failed: %s", target, exc)

        for _ in range(5):
            current = {p.get('name') for p in self.get_printers()}
            if not any(t in current for t in targets):
                self._ppd_cache = None
                logger.info("Printer %s deleted", raw)
                return True
            time.sleep(0.4)
        logger.warning("Printer %s still exists after delete", raw)
        return False

    def get_jobs(self, which='all', limit=50):
        return self._get_jobs_via_lpstat(which=which, limit=limit)

    @staticmethod
    def _parse_lpstat_job_line(line, state):
        parts = str(line or '').split()
        if not parts:
            return None
        match = re.match(r'^(.+)-(\d+)$', parts[0])
        if not match:
            return None
        printer, job_id = match.group(1), int(match.group(2))
        user = parts[1] if len(parts) > 1 else ''
        size = 0
        if len(parts) > 2:
            try:
                size = int(parts[2])
            except Exception:
                size = 0
        state_code = {'pending': 3, 'held': 4, 'processing': 5, 'stopped': 6,
                      'canceled': 7, 'aborted': 8, 'completed': 9}.get(state, 0)
        return {
            'job_id': job_id, 'printer': printer, 'title': parts[0], 'user': user,
            'state': state, 'state_code': state_code, 'copies': 1, 'pages': 0,
            'size_kb': int(size / 1024) if size else 0, 'submitted_at': 0,
            'job_ref': parts[0],
        }

    def _lpstat_jobs_for(self, which):
        try:
            result = subprocess.run(['lpstat', '-W', which, '-o'], capture_output=True,
                                    text=True, timeout=10, env=CUPS_CLI_ENV)
            if result.returncode not in (0, 1):
                return []
            state = 'completed' if which == 'completed' else 'processing'
            jobs = []
            for line in result.stdout.splitlines():
                item = self._parse_lpstat_job_line(line, state)
                if item:
                    jobs.append(item)
            return jobs
        except Exception as exc:
            logger.debug("lpstat jobs(%s) failed: %s", which, exc)
            return []

    def _get_jobs_via_lpstat(self, which='all', limit=50):
        which = str(which or 'all').lower()
        jobs = []
        if which in ('all', 'not-completed', 'active', 'pending'):
            jobs.extend(self._lpstat_jobs_for('not-completed'))
        if which in ('all', 'completed'):
            jobs.extend(self._lpstat_jobs_for('completed'))
        # Deduplicate because some CUPS backends briefly expose a terminal job in
        # both views during state transition. Prefer non-completed state.
        dedup = {}
        for job in jobs:
            jid = int(job.get('job_id') or 0)
            if not jid:
                continue
            old = dedup.get(jid)
            if old is None or old.get('state') == 'completed':
                dedup[jid] = job
        result = list(dedup.values())
        result.sort(key=lambda row: int(row.get('job_id') or 0), reverse=True)
        return result[:max(1, int(limit or 50))]

    def cancel_job(self, job_id, purge=False):
        try:
            cmd = ['cancel', str(job_id)]
            if purge:
                cmd.append('-x')
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=10, env=CUPS_CLI_ENV)
            if result.returncode == 0:
                return True
            logger.warning('cancel job %s failed rc=%s: %s', job_id, result.returncode,
                           (result.stderr or result.stdout or '').strip())
            return False
        except Exception as e:
            logger.error(f"cancel_job error: {e}")
            return False

    def _build_print_command(self, printer_name, file_path, options=None, job_name=None,
                             renderer='gs', minimal=False):
        options = options or {}
        title = job_name or os.path.basename(file_path)
        cmd = ['lp', '-d', printer_name, '-t', title]
        copies = str(max(1, min(99, int(options.get('copies', 1) or 1))))
        cmd.extend(['-n', copies])

        scale_mode = str(options.get('scale_mode') or 'actual').lower()
        # Physical paper/tray selection is independent from scaling.  Even in
        # high-fidelity mode the user-selected A4/A5/etc must reach CUPS; only
        # the content scaling stays disabled.  Auto orientation is represented
        # by omitting orientation-requested so each PDF page keeps its geometry.
        paper = str(options.get('paper_size') or 'A4').strip()
        if paper in PAPER_SIZES:
            cmd.extend(['-o', f'media={paper}'])
        orientation = str(options.get('orientation') or 'auto').lower()
        if orientation == 'landscape':
            cmd.extend(['-o', 'orientation-requested=4'])
        elif orientation == 'portrait':
            cmd.extend(['-o', 'orientation-requested=3'])

        # Fidelity is never a best-effort option. Every retry must keep the
        # exact preview PDF geometry unless the user explicitly selects fit/fill.
        if scale_mode in ('actual', 'none', 'original'):
            cmd.extend(['-o', 'print-scaling=none', '-o', 'nofit-to-page'])
        else:
            if scale_mode == 'fit':
                cmd.extend(['-o', 'print-scaling=fit', '-o', 'fit-to-page'])
            elif scale_mode == 'fill':
                cmd.extend(['-o', 'print-scaling=fill'])

        # Page range and duplex are user intent, not cosmetic options; never
        # drop them on a retry or a failed vendor-specific color option could
        # unexpectedly print the entire document/switch to simplex.
        duplex = str(options.get('duplex') or 'none').lower()
        if duplex in DUPLEX_MODES:
            cmd.extend(['-o', f'sides={DUPLEX_MODES[duplex]}'])
        page_range = str(options.get('page_range') or '').strip()
        if page_range and page_range.lower() != 'all':
            cmd.extend(['-o', f'page-ranges={page_range}'])

        color_mode = str(options.get('color_mode') or '').lower()
        color_control = options.get('_color_control') or {}
        if color_mode in ('color', 'colour'):
            advertised = color_control.get('color_option')
        elif color_mode in ('mono', 'bw', 'gray', 'grey', 'monochrome'):
            advertised = color_control.get('mono_option')
        else:
            advertised = None
        if advertised and advertised.get('name') and advertised.get('value'):
            cmd.extend(['-o', f"{advertised['name']}={advertised['value']}"])
        elif (not minimal
              and color_mode in ('mono', 'bw', 'gray', 'grey', 'monochrome')):
            cmd.extend(['-o', 'ColorMode=Gray', '-o', 'cupsPrintColorMode=monochrome'])

        if renderer:
            cmd.extend(['-o', f'pdftops-renderer={renderer}'])
        cmd.append(file_path)
        return cmd

    def print_file(self, printer_name, file_path, options=None, job_name=None):
        """Submit a file to CUPS and return its numeric CUPS job id.

        Success here means only "CUPS accepted the job". Call wait_for_job() to
        decide whether paper was actually completed/cancelled/aborted.
        """
        if not os.path.exists(file_path):
            return False, f"File not found: {file_path}"
        options = dict(options or {})
        options['_color_control'] = self.get_printer_color_control(printer_name)
        attempts = [
            self._build_print_command(printer_name, file_path, options, job_name, renderer='gs'),
            self._build_print_command(printer_name, file_path, options, job_name, renderer='pdftocairo'),
            self._build_print_command(printer_name, file_path, options, job_name, renderer='gs', minimal=True),
        ]
        last_error = ''
        for index, cmd in enumerate(attempts):
            logger.info("Print command%s: %s", '' if index == 0 else f' retry#{index}', ' '.join(cmd))
            try:
                result = subprocess.run(cmd, capture_output=True, text=True, timeout=180, env=CUPS_CLI_ENV)
            except subprocess.TimeoutExpired:
                last_error = 'Print submission timeout'
                continue
            except Exception as exc:
                last_error = f'Print failed: {exc}'
                continue
            output = (result.stdout or '') + '\n' + (result.stderr or '')
            if result.returncode == 0:
                match = re.search(r'request id is\s+[^\s]+-(\d+)', output, re.I)
                if not match:
                    match = re.search(r'request id is[^\d]*(\d+)', output, re.I)
                if match:
                    return True, match.group(1)
                logger.error('CUPS accepted job but job id could not be parsed: %s', output.strip()[:500])
                return False, 'CUPS job id unavailable'
            last_error = (result.stderr or result.stdout or 'lp command failed').strip()
        return False, last_error[:500] or 'lp command failed'

    def get_job_state(self, job_id):
        """Return normalized CUPS state using lpstat only.

        The external command boundary is intentional: it prevents a native
        pycups callback from ever restoring the GIL inside the web process.
        """
        try:
            wanted = int(job_id)
        except Exception:
            return 'unknown', {}
        active = self._lpstat_jobs_for('not-completed')
        for job in active:
            if int(job.get('job_id') or 0) != wanted:
                continue
            attrs = dict(job)
            ref = job.get('job_ref') or f"{job.get('printer', '')}-{wanted}"
            try:
                detail = subprocess.run(['lpstat', '-l', '-o', ref], capture_output=True,
                                        text=True, timeout=8, env=CUPS_CLI_ENV)
                text = ((detail.stdout or '') + '\n' + (detail.stderr or '')).lower()
                attrs['detail'] = text[:2000]
                if any(token in text for token in ('held', '保留', '暂停')):
                    return 'held', attrs
                if any(token in text for token in ('stopped', '停止', 'paused', 'printer-error')):
                    attrs['job-state-reasons'] = text[:500]
                    return 'stopped', attrs
            except Exception:
                pass
            return 'processing', attrs
        completed = self._lpstat_jobs_for('completed')
        for job in completed:
            if int(job.get('job_id') or 0) != wanted:
                continue
            attrs = dict(job)
            ref = job.get('job_ref') or f"{job.get('printer', '')}-{wanted}"
            # CUPS groups completed/canceled/aborted jobs in the completed view.
            # Ask for the long record before declaring success, otherwise a user
            # cancellation could be misreported to the cloud as COMPLETED.
            try:
                detail = subprocess.run(['lpstat', '-W', 'completed', '-l', '-o', ref],
                                        capture_output=True, text=True, timeout=8, env=CUPS_CLI_ENV)
                text = ((detail.stdout or '') + '\n' + (detail.stderr or '')).lower()
                attrs['detail'] = text[:2000]
                if any(token in text for token in ('cancelled', 'canceled', 'job-canceled', 'job-cancelled')):
                    return 'canceled', attrs
                if any(token in text for token in ('aborted', 'job-aborted', 'backend failed', 'filter failed')):
                    attrs['job-state-reasons'] = text[:500]
                    return 'aborted', attrs
            except Exception:
                pass
            return 'completed', attrs
        return 'unknown', {}

    def wait_for_job(self, job_id, timeout=900, poll_interval=2):
        """Wait until the physical CUPS job reaches a terminal state."""
        deadline = time.monotonic() + max(30, int(timeout or 900))
        unknown_since = None
        last_state = 'pending'
        while time.monotonic() < deadline:
            state, attrs = self.get_job_state(job_id)
            if state != 'unknown':
                last_state = state
                unknown_since = None
            elif unknown_since is None:
                unknown_since = time.monotonic()
            if state in ('completed', 'canceled', 'aborted'):
                return state, attrs
            if state == 'stopped':
                reasons = attrs.get('job-state-reasons', '') if isinstance(attrs, dict) else ''
                return 'stopped', {'job-state-reasons': reasons}
            # With PreserveJobHistory enabled this should not happen. If a backend
            # still drops history, wait a grace period instead of declaring success.
            if state == 'unknown' and unknown_since and time.monotonic() - unknown_since > 30:
                return 'unknown', attrs
            time.sleep(max(1, poll_interval))
        return 'timeout', {'last_state': last_state}

    def _refresh_ppd_cache(self):
        logger.info("Refreshing PPD driver cache")
        self._ppd_cache = None
        self._ppd_cache_time = 0
        try:
            self._get_available_ppds(force_refresh=True)
        except Exception as e:
            logger.error(f"PPD cache refresh error: {e}")

    def get_ppd_drivers(self):
        curated = [
            'everywhere',
            'drv:///sample.drv/generpcl.ppd',
            'drv:///sample.drv/generic.ppd',
            'drv:///sample.drv/laserjet.ppd',
            'drv:///sample.drv/deskjet.ppd',
        ]
        ppd_dirs = ['/usr/share/cups/model', '/usr/share/ppd']
        seen = set()
        file_drivers = []
        for ppd_dir in ppd_dirs:
            if not os.path.isdir(ppd_dir):
                continue
            for root, dirs, files in os.walk(ppd_dir):
                for f in files:
                    if not f.endswith(('.ppd', '.ppd.gz')):
                        continue
                    rel = os.path.relpath(os.path.join(root, f), ppd_dir)
                    if rel in seen:
                        continue
                    seen.add(rel)
                    rl = rel.lower()
                    if 'gutenprint' in rl or 'brlaser' in rl or 'hpcups' in rl or 'escpr' in rl or 'splix' in rl:
                        file_drivers.append(rel)
        return curated + sorted(file_drivers)[:200]

    def print_test_page(self, printer_name=None):
        target = printer_name
        if not target:
            printers = self.get_printers()
            if not printers:
                return False
            for p in printers:
                if p['is_default']:
                    target = p['name']
                    break
            if not target:
                target = printers[0]['name']
        try:
            subprocess.run(['cupsaccept', target], capture_output=True, timeout=5)
            subprocess.run(['cupsenable', target], capture_output=True, timeout=5)
            time.sleep(0.5)
            test_file = '/usr/share/cups/data/testprint'
            r = None
            if os.path.exists(test_file):
                r = subprocess.run(['lp', '-d', target, test_file], capture_output=True, text=True, timeout=30)
            else:
                fd, tmp = tempfile.mkstemp(suffix='.txt')
                os.write(fd, b'EasyPrinter Test Page\n===================\nIf you can read this, your printer is working!\n')
                os.close(fd)
                r = subprocess.run(['lp', '-d', target, tmp], capture_output=True, text=True, timeout=30)
                os.remove(tmp)
            if r and r.returncode == 0:
                logger.info(f"Test page sent to {target}: {r.stdout.strip()}")
                return True
            else:
                err = (r.stderr if r else 'no result').strip()
                logger.error(f"Test page failed for {target}: {err}")
                return False
        except Exception as e:
            logger.error(f"print_test_page error: {e}")
            return False

    def discover_usb_printers(self):
        devices = []
        try:
            r = subprocess.run(['lpinfo', '-v'], capture_output=True, text=True, timeout=10)
            for line in r.stdout.splitlines():
                line = line.strip()
                if line.startswith('direct '):
                    uri = line[7:].strip()
                    dev_type = 'other'
                    if 'usb' in uri.lower():
                        dev_type = 'usb'
                    elif 'socket' in uri.lower() or '9100' in uri:
                        dev_type = 'network'
                    elif 'ipp' in uri.lower():
                        dev_type = 'ipp'
                    devices.append({'uri': uri, 'type': dev_type})
            return devices
        except Exception as e:
            logger.error(f"discover_usb_printers error: {e}")
            return []

    def install_driver_package(self, brand):
        brand_lower = brand.lower()
        pkg_map = {
            'hp': ['printer-driver-hpcups', 'printer-driver-hpijs', 'hplip'],
            'canon': ['printer-driver-cjet', 'printer-driver-escpr'],
            'epson': ['printer-driver-escpr', 'printer-driver-pxljr'],
            'brother': ['printer-driver-brlaser'],
            'samsung': ['printer-driver-splix'],
            'xerox': ['printer-driver-pnm2ppa'],
            'lexmark': ['printer-driver-foo2zjs'],
            'pantum': ['printer-driver-foo2zjs'],
            'konica': [],
            'minolta': [],
        }

        try:
            if any(kw in brand_lower for kw in ['generic', '通用', 'everywhere', 'ppd']):
                return True, 'Generic PCL/PostScript drivers are already available'

            packages = pkg_map.get(brand_lower, [])
            installed = []

            if packages:
                try:
                    subprocess.run(['apt-get', 'update', '-o', 'Acquire::Retries=2'],
                                 capture_output=True, text=True, timeout=30)
                except Exception:
                    pass
                for pkg in packages:
                    try:
                        r2 = subprocess.run(['apt-get', 'install', '-y', '--no-install-recommends', pkg],
                                          capture_output=True, text=True, timeout=60)
                        if r2.returncode == 0:
                            installed.append(pkg)
                    except Exception:
                        pass

            try:
                drivers = self.get_ppd_drivers()
            except Exception:
                drivers = []

            matched = []
            brand_keywords = [brand_lower]
            for bk, pks in DRIVER_KEYWORDS.items():
                if bk in brand_lower or brand_lower in bk:
                    brand_keywords.append(bk)
                    brand_keywords.extend([p.lower() for p in pks])
            for drv in drivers:
                drv_lower = drv.lower()
                for bk in brand_keywords:
                    if bk in drv_lower:
                        matched.append(drv)
                        break

            if installed or matched:
                msg_parts = []
                if installed:
                    msg_parts.append(f'已安装驱动包: {", ".join(installed)}')
                if matched:
                    msg_parts.append(f'系统中找到{len(matched)}个{brand}相关PPD驱动')
                    msg_parts.append('推荐使用: ' + matched[0])
                return True, '; '.join(msg_parts)

            if not packages:
                generic_drivers = [d for d in drivers if any(g in d.lower() for g in
                    ['generic', 'pcl', 'postscript', 'pxlcolor', 'pxlmono'])]
                if generic_drivers:
                    return True, f'{brand}品牌无专属驱动包，已找到{len(generic_drivers)}个通用PCL/PS驱动（推荐: {generic_drivers[0]}），可使用通用驱动打印'
                return True, f'系统已包含{len(drivers)}个PPD驱动，建议使用 "Generic PCL 6" 或 "Generic PostScript" 驱动'

            return False, '未能安装驱动包，建议使用通用PCL/PostScript驱动'
        except Exception as e:
            return False, str(e)


cups_mgr = CupsManager()

"""Validation primitives for vendor CUPS drivers on Debian Bookworm amd64."""
import gzip
import os
import re
import shlex
import shutil
import struct
import subprocess
import tempfile

MAX_PPD_BYTES = 16 * 1024 * 1024

ERROR_MESSAGES = {
    'DRIVER_FORMAT_UNSUPPORTED': '当前 fnOS Docker 基于 Debian Bookworm amd64，请使用厂商提供的 DEB、PPD 或受支持压缩包。',
    'DRIVER_ARCH_MISMATCH': '驱动二进制架构与当前 x86_64 环境不兼容。',
    'DRIVER_PACKAGE_INVALID': '驱动包格式或元数据无效。',
    'DRIVER_DEPENDENCY_FAILED': '驱动依赖安装失败。',
    'DRIVER_INSTALL_FAILED': '驱动安装失败。',
    'DRIVER_INSTALL_CONFLICT': '驱动文件与现有 CUPS 文件同名但内容不同，已拒绝覆盖。',
    'DRIVER_PPD_INVALID': 'PPD 未通过 CUPS 校验。',
    'DRIVER_FILTER_MISSING': 'PPD 所需的打印过滤器不存在或不可执行。',
    'DRIVER_BACKEND_MISSING': '驱动所需的 CUPS backend 不存在或不可执行。',
    'DRIVER_LIBRARY_MISSING': '驱动二进制缺少动态链接库或脚本解释器。',
    'DRIVER_CUPS_NOT_READY': 'CUPS scheduler 尚未就绪。',
    'DRIVER_NOT_DISCOVERABLE': '安装后的驱动未出现在 CUPS 可用驱动列表中。',
    'DRIVER_PRINT_VERIFY_FAILED': 'EasyPrinter 真实打印验证失败。',
    'DRIVER_BUNDLE_RESTORE_FAILED': '容器重建后驱动恢复验证失败。',
}


class DriverValidationError(RuntimeError):
    def __init__(self, code, message='', details=None):
        self.code = code
        self.details = details or {}
        super().__init__(message or ERROR_MESSAGES.get(code, code))


def run(cmd, timeout=60, cwd=None):
    try:
        process = subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout, cwd=cwd,
            env={**os.environ, 'LC_ALL': 'C', 'LANG': 'C', 'LANGUAGE': 'C'})
        return process.returncode, process.stdout or '', process.stderr or ''
    except subprocess.TimeoutExpired:
        return -1, '', 'timeout'
    except Exception as exc:
        return -1, '', str(exc)


def read_ppd(path):
    opener = gzip.open if str(path).lower().endswith('.gz') else open
    try:
        with opener(path, 'rb') as handle:
            data = handle.read(MAX_PPD_BYTES + 1)
    except Exception as exc:
        raise DriverValidationError('DRIVER_PPD_INVALID', f'无法读取 PPD：{exc}')
    if len(data) > MAX_PPD_BYTES:
        raise DriverValidationError('DRIVER_PPD_INVALID', 'PPD 解压后超过 16MB 限制')
    if b'*PPD-Adobe:' not in data[:65536]:
        raise DriverValidationError('DRIVER_PPD_INVALID', '文件不是有效的 PPD')
    return data


def ppd_text(path):
    return read_ppd(path).decode('latin-1', errors='replace')


def validate_ppd_syntax(path):
    data = read_ppd(path)
    fd, temp_path = tempfile.mkstemp(suffix='.ppd')
    try:
        with os.fdopen(fd, 'wb') as handle:
            handle.write(data)
        if shutil.which('cupstestppd'):
            rc, out, err = run(['cupstestppd', '-W', 'all', temp_path], timeout=30)
            if rc != 0:
                detail = (out + '\n' + err).strip()[-2000:]
                raise DriverValidationError(
                    'DRIVER_PPD_INVALID', 'PPD 未通过 cupstestppd', {'output': detail})
        return True
    finally:
        try:
            os.unlink(temp_path)
        except OSError:
            pass


def parse_ppd(path):
    text = ppd_text(path)
    meta = {'manufacturer': '', 'model_name': '', 'nickname': '', 'required_filters': []}
    for key, target in (
            ('*Manufacturer:', 'manufacturer'),
            ('*ModelName:', 'model_name'),
            ('*NickName:', 'nickname')):
        match = re.search(r'^' + re.escape(key) + r'\s*"?([^"\r\n]+)', text, re.M | re.I)
        if match:
            meta[target] = match.group(1).strip()
    filters = []
    for match in re.finditer(r'^\*cupsFilter2?:\s*"([^"]+)"', text, re.M | re.I):
        try:
            parts = shlex.split(match.group(1))
        except ValueError:
            parts = match.group(1).split()
        if parts:
            name = os.path.basename(parts[-1].strip())
            if name and name not in ('-', 'none') and name not in filters:
                filters.append(name)
    meta['required_filters'] = filters
    return meta


def cups_server_bins():
    bins = []
    for config_path in ('/etc/cups/cups-files.conf', '/etc/cups/cupsd.conf'):
        try:
            with open(config_path, 'r', encoding='utf-8', errors='replace') as handle:
                for line in handle:
                    match = re.match(r'^\s*ServerBin\s+(\S+)', line, re.I)
                    if match and match.group(1) not in bins:
                        bins.append(match.group(1))
        except OSError:
            pass
    for value in ('/usr/lib/cups', '/usr/libexec/cups'):
        if value not in bins:
            bins.append(value)
    return bins


def cups_program_dir(kind):
    """Return the configured CUPS ServerBin subdirectory, preferring an existing directory."""
    candidates = [os.path.join(server_bin, kind) for server_bin in cups_server_bins()]
    for path in candidates:
        if os.path.isdir(path):
            return path
    return candidates[0]


def find_cups_program(kind, name):
    base = os.path.basename(str(name or ''))
    for server_bin in cups_server_bins():
        path = os.path.join(server_bin, kind, base)
        if os.path.isfile(path):
            return path
    return None


def elf_arch(path):
    try:
        with open(path, 'rb') as handle:
            head = handle.read(64)
    except OSError:
        return None
    if len(head) < 20 or head[:4] != b'\x7fELF':
        return None
    endian = '<' if head[5] == 1 else '>' if head[5] == 2 else None
    if not endian:
        return 'unknown'
    machine = struct.unpack(endian + 'H', head[18:20])[0]
    return {
        62: 'x86_64', 3: 'i386', 183: 'aarch64', 40: 'arm',
        8: 'mips', 21: 'ppc64',
    }.get(machine, f'elf-machine-{machine}')


def _script_command(first_line):
    """Return the actual interpreter command required by a shebang.

    ``#!/usr/bin/env python3`` requires both env and python3.  Validating only
    /usr/bin/env would create a false-positive CUPS filter validation.
    """
    line = str(first_line or '').strip()
    if not line.startswith('#!'):
        return '', ''
    try:
        parts = shlex.split(line[2:].strip())
    except ValueError:
        parts = line[2:].strip().split()
    if not parts:
        return '', ''
    launcher = parts[0]
    required = launcher
    if os.path.basename(launcher) == 'env':
        index = 1
        while index < len(parts) and parts[index].startswith('-'):
            index += 1
        while index < len(parts) and '=' in parts[index] and not parts[index].startswith('='):
            index += 1
        required = parts[index] if index < len(parts) else ''
    return launcher, required


def _require_script_interpreter(first_line):
    launcher, required = _script_command(first_line)
    if not launcher:
        raise DriverValidationError('DRIVER_ARCH_MISMATCH', '脚本缺少有效 shebang')
    if not (os.path.exists(launcher) or shutil.which(os.path.basename(launcher))):
        raise DriverValidationError('DRIVER_LIBRARY_MISSING', f'缺少脚本启动器：{launcher}')
    if required and required != launcher:
        if os.path.isabs(required):
            available = os.path.exists(required)
        else:
            available = bool(shutil.which(required))
        if not available:
            raise DriverValidationError('DRIVER_LIBRARY_MISSING', f'缺少脚本解释器：{required}')
    return required or launcher


def validate_binary(path, label='driver program'):
    if not path or not os.path.isfile(path) or os.path.islink(path):
        raise DriverValidationError(
            'DRIVER_FILTER_MISSING', f'{label} 不存在：{path or "unknown"}')
    if not os.access(path, os.X_OK):
        raise DriverValidationError(
            'DRIVER_FILTER_MISSING', f'{label} 不可执行：{os.path.basename(path)}')

    arch = elf_arch(path)
    file_description = ''
    if shutil.which('file'):
        _, file_out, _ = run(['file', '-b', path], timeout=10)
        file_description = file_out.strip()

    if arch and arch != 'x86_64':
        raise DriverValidationError(
            'DRIVER_ARCH_MISMATCH',
            f'{os.path.basename(path)} 架构为 {arch}，当前环境为 x86_64',
            {'architecture': arch})
    if arch == 'x86_64' and shutil.which('ldd'):
        _rc, out, err = run(['ldd', path], timeout=20)
        text = out + '\n' + err
        missing = sorted(set(re.findall(r'^\s*([^\s]+)\s*=>\s*not found', text, re.M)))
        if missing:
            raise DriverValidationError(
                'DRIVER_LIBRARY_MISSING',
                f'{os.path.basename(path)} 缺少动态库：{", ".join(missing)}',
                {'missing_libraries': missing})
    elif arch is None:
        try:
            with open(path, 'rb') as handle:
                first = handle.readline(1024).decode('utf-8', errors='ignore').strip()
        except OSError:
            first = ''
        if not first.startswith('#!'):
            raise DriverValidationError(
                'DRIVER_ARCH_MISMATCH',
                f'{os.path.basename(path)} 不是 x86_64 ELF，也不是可识别脚本')
        interpreter = _require_script_interpreter(first)
        return {
            'path': path,
            'architecture': 'script',
            'file': file_description,
            'interpreter': interpreter,
        }
    return {'path': path, 'architecture': arch or 'script', 'file': file_description}


def validate_ppd_dependencies(path, candidate_filters=None):
    validate_ppd_syntax(path)
    meta = parse_ppd(path)
    candidate_filters = candidate_filters or {}
    validated = []
    for name in meta['required_filters']:
        target = candidate_filters.get(name) or find_cups_program('filter', name)
        if not target:
            raise DriverValidationError(
                'DRIVER_FILTER_MISSING', f'缺少打印过滤器：{name}', {'filter': name})
        validated.append(validate_binary(target, f'打印过滤器 {name}'))
    meta['validated_filters'] = validated
    return meta


def validate_backend(path):
    try:
        return validate_binary(path, f'CUPS backend {os.path.basename(path)}')
    except DriverValidationError as exc:
        if exc.code == 'DRIVER_FILTER_MISSING':
            raise DriverValidationError('DRIVER_BACKEND_MISSING', str(exc), exc.details)
        raise


def cups_ready():
    rc, out, _ = run(['lpstat', '-r'], timeout=8)
    return rc == 0 and 'scheduler is running' in out.lower()


def require_cups_ready():
    if not cups_ready():
        raise DriverValidationError('DRIVER_CUPS_NOT_READY')


_PPD_MODEL_SUFFIX_RE = re.compile(r'(?i)\.ppd(?:\.gz)?(?=\s|$)')
_SIMPLE_CUPS_MODEL_NAMES = {'everywhere', 'raw'}


def _parse_lpinfo_model_line(line):
    """Extract one CUPS model URI from ``lpinfo -m`` output conservatively.

    File-style PPD model URIs may legally contain spaces.  For those entries the
    first complete ``.ppd`` / ``.ppd.gz`` suffix is the URI boundary; splitting
    at the first whitespace truncates valid vendor paths such as
    ``konicaminolta/KONICA MINOLTA-....ppd``.

    Non-file model URIs keep their traditional first-token parsing only when
    the token has a recognizable CUPS URI/path shape.  Unknown prose is ignored
    rather than manufactured into a discoverable driver name.
    """
    text = str(line or '').strip()
    if not text:
        return ''

    suffix = _PPD_MODEL_SUFFIX_RE.search(text)
    if suffix:
        candidate = text[:suffix.end()].strip()
        if not candidate:
            return ''
        # A spaced bare description ending in '.ppd' is ambiguous.  Real
        # spaced file-style lpinfo model names are path/URI shaped; fail closed
        # when that ownership boundary cannot be demonstrated.
        if any(ch.isspace() for ch in candidate) and '/' not in candidate and ':' not in candidate:
            return ''
        return candidate

    candidate = text.split(None, 1)[0]
    if not candidate:
        return ''
    if (candidate in _SIMPLE_CUPS_MODEL_NAMES
            or '/' in candidate
            or ':' in candidate):
        return candidate
    return ''


def available_models():
    rc, out, _ = run(['lpinfo', '-m'], timeout=30)
    if rc != 0:
        return []
    models = []
    for line in out.splitlines():
        model = _parse_lpinfo_model_line(line)
        if model:
            models.append(model)
    return models


def _expected_lpinfo_models_for_ppd(ppd_system_path):
    """Return exact model names CUPS may use for this known PPD filesystem path."""
    path = os.path.realpath(str(ppd_system_path or ''))
    expected = []
    roots = (
        ('/usr/share/cups/model', ''),
        ('/usr/share/ppd', 'lsb/usr/'),
    )
    for root, cups_prefix in roots:
        try:
            rel = os.path.relpath(path, root)
        except ValueError:
            continue
        if rel.startswith('..' + os.sep) or rel == '..':
            continue
        rel = rel.replace(os.sep, '/')
        expected.append(rel)
        if cups_prefix:
            expected.append(cups_prefix + rel)
    if not expected:
        base = os.path.basename(path)
        if base:
            expected.append(base)
    return list(dict.fromkeys(expected))


def discover_model_for_ppd(ppd_system_path):
    expected = set(_expected_lpinfo_models_for_ppd(ppd_system_path))
    if not expected:
        return ''
    for model in available_models():
        normalized = str(model or '').replace('\\', '/')
        if normalized in expected:
            return model
    # A similar basename/suffix is not proof that CUPS discovered this PPD.
    return ''

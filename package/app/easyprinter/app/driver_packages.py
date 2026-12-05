"""Serialized installation of repository-provided driver packages."""
import json
import logging
import os
import subprocess
import threading
import time

from driver_install_lock import DriverInstallBusy, driver_install_lock

logger = logging.getLogger(__name__)

DRIVER_DATA_DIR = '/data/drivers'
INSTALLED_PACKAGES_FILE = os.path.join(DRIVER_DATA_DIR, 'installed_packages.json')

DRIVER_PACKAGES = {
    'base_drivers': {
        'name': '基础打印驱动',
        'description': 'CUPS过滤器 + Foomatic驱动数据库 + 虚拟PDF打印机 + GhostScript PDF渲染',
        'packages': ['cups-filters', 'foomatic-db', 'foomatic-db-engine', 'openprinting-ppds',
                     'printer-driver-cups-pdf', 'ghostscript', 'gsfonts', 'ipp-usb'],
        'required': True, 'recommended': True,
    },
    'recommended_drivers': {
        'name': '推荐打印机驱动（一键安装常用驱动）',
        'description': '包含Gutenprint、HP、Brother、Epson、ZJS协议等常用驱动',
        'packages': ['printer-driver-gutenprint', 'printer-driver-hpcups', 'printer-driver-hpijs',
                     'hplip', 'printer-driver-brlaser', 'printer-driver-escpr',
                     'printer-driver-foo2zjs', 'printer-driver-splix'],
        'required': False, 'recommended': True, 'is_group': True,
    },
    'gutenprint': {'name': 'Gutenprint 高质量通用驱动', 'description': '支持2000+款打印机（HP/Canon/Epson/Brother/Lexmark等），打印质量高',
                    'packages': ['printer-driver-gutenprint'], 'required': False, 'recommended': False},
    'hp_drivers': {'name': 'HP 惠普全系列驱动', 'description': 'HP LaserJet/DeskJet/OfficeJet/Envy等全系列打印扫描套件',
                   'packages': ['printer-driver-hpcups', 'printer-driver-hpijs', 'hplip', 'hp-ppd'],
                   'required': False, 'recommended': False},
    'brother_drivers': {'name': 'Brother 兄弟激光打印机驱动', 'description': 'Brother HL/DCP/MFC系列激光打印机（brlaser驱动）',
                        'packages': ['printer-driver-brlaser'], 'required': False, 'recommended': False},
    'epson_drivers': {'name': 'Epson 爱普生喷墨打印机驱动', 'description': 'Epson ESC/P-R标准喷墨打印机驱动',
                      'packages': ['printer-driver-escpr'], 'required': False, 'recommended': False},
    'samsung_xerox': {'name': 'Samsung/Xerox/Dell SPL协议驱动', 'description': 'Samsung三星、Xerox施乐、Dell戴尔SPL协议打印机',
                      'packages': ['printer-driver-splix'], 'required': False, 'recommended': False},
    'foo2zjs': {'name': 'ZJS/Hiperc/QPDL协议驱动', 'description': 'Konica Minolta柯美、Pantum奔图、部分HP老款激光打印机',
                'packages': ['printer-driver-foo2zjs'], 'required': False, 'recommended': False},
    'min12xxw_pxljr': {'name': 'Minolta/HP彩色激光驱动', 'description': 'Konica Minolta PagePro 12xxW/13xxW、HP Color LaserJet 3500/3550/3600',
                       'packages': ['printer-driver-min12xxw', 'printer-driver-pxljr'],
                       'required': False, 'recommended': False},
    'all_drivers': {'name': '全量打印机驱动', 'description': '安装Debian仓库中所有打印机驱动（体积较大，约500MB+）',
                    'packages': ['printer-driver-all'], 'required': False, 'recommended': False},
    'ipp_usb': {'name': 'IPP-USB 支持', 'description': '让USB连接的IPP Everywhere/AirPrint/Mopria打印机自动识别为网络打印机（新款打印机推荐）',
                'packages': ['ipp-usb'], 'required': False, 'recommended': True},
    'avahi': {'name': 'AirPrint/mDNS网络发现', 'description': '支持AirPrint和网络打印机自动发现（iPhone/iPad/Mac打印必需）',
              'packages': ['avahi-daemon', 'avahi-utils', 'libnss-mdns'], 'required': False, 'recommended': True},
    'libreoffice': {'name': 'Office文档转换支持', 'description': '支持Word/Excel/PPT等Office文档转换为PDF后打印',
                    'packages': ['libreoffice-writer', 'libreoffice-calc', 'libreoffice-impress',
                                 'libreoffice-common', 'libreoffice-pdfimport'],
                    'required': False, 'recommended': True},
    'poppler_gs': {'name': 'PDF/PostScript处理工具', 'description': 'PDF渲染和PostScript解释器（解决部分PDF打印问题）',
                   'packages': ['poppler-utils', 'ghostscript', 'gsfonts'], 'required': False, 'recommended': True},
    'fonts_cjk': {'name': '中文字体包', 'description': '支持中文文档正确显示和打印（文泉驿/Noto CJK）',
                  'packages': ['fonts-wqy-zenhei', 'fonts-wqy-microhei', 'fonts-noto-cjk'],
                  'required': False, 'recommended': True},
    'network_tools': {'name': '网络和诊断工具', 'description': '网络打印机扫描、USB设备诊断工具（snmp/usbutils）',
                      'packages': ['snmp', 'usbutils', 'dbus'], 'required': False, 'recommended': True},
}


class DriverPackageManager:
    def __init__(self):
        self._installing = False
        self._install_log = []
        self._current_package = None
        self._lock = threading.RLock()
        self._install_thread = None
        self._install_start_time = None
        self._active_process = None
        self._cancel_event = threading.Event()
        os.makedirs(DRIVER_DATA_DIR, exist_ok=True)
        self._load_installed()

    def _load_installed(self):
        try:
            with open(INSTALLED_PACKAGES_FILE, 'r', encoding='utf-8') as handle:
                self._installed = set(json.load(handle))
        except Exception:
            self._installed = set()

    def _save_installed(self):
        try:
            os.makedirs(os.path.dirname(INSTALLED_PACKAGES_FILE), exist_ok=True)
            with open(INSTALLED_PACKAGES_FILE, 'w', encoding='utf-8') as handle:
                json.dump(sorted(self._installed), handle)
        except Exception as exc:
            logger.error('Failed to save installed packages: %s', exc)

    def _is_package_installed(self, package):
        try:
            result = subprocess.run(
                ['dpkg-query', '-W', '-f=${Status}', package],
                capture_output=True, text=True, timeout=30)
            return result.returncode == 0 and result.stdout.strip() == 'install ok installed'
        except Exception:
            return False

    def get_package_status(self):
        rows = []
        changed = False
        for package_id, info in DRIVER_PACKAGES.items():
            installed_count = sum(1 for package in info['packages'] if self._is_package_installed(package))
            total_count = len(info['packages'])
            status = 'installed' if installed_count == total_count else 'partial' if installed_count else 'not_installed'
            if status == 'installed' and not info.get('required') and package_id not in self._installed:
                self._installed.add(package_id)
                changed = True
            rows.append({
                'id': package_id, 'name': info['name'], 'description': info['description'],
                'required': info.get('required', False), 'recommended': info.get('recommended', False),
                'is_group': info.get('is_group', False), 'status': status,
                'installed_count': installed_count, 'total_count': total_count,
            })
        if changed:
            self._save_installed()
        return rows

    def get_install_log(self):
        with self._lock:
            return {
                'installing': self._installing,
                'current_package': self._current_package,
                'logs': self._install_log[-200:],
            }

    def _log(self, message):
        with self._lock:
            self._install_log.append(f"[{time.strftime('%H:%M:%S')}] {message}")
        logger.info(message)

    def _begin(self, name):
        with self._lock:
            if self._installing:
                return False
            self._installing = True
            self._current_package = name
            self._install_log = []
            self._install_start_time = time.time()
            self._cancel_event.clear()
            return True

    def _finish(self):
        with self._lock:
            self._installing = False
            self._current_package = None
            self._install_thread = None
            self._install_start_time = None
            self._active_process = None
            self._cancel_event.clear()

    def _repair_locked(self):
        """Repair only while EasyPrinter owns the global package-install lock."""
        try:
            result = subprocess.run(
                ['dpkg', '--configure', '-a'],
                capture_output=True, text=True, timeout=180)
            if result.returncode != 0:
                self._log('dpkg --configure -a 未完成：' + (result.stderr or result.stdout or '')[-300:])
            else:
                self._log('dpkg --configure -a 完成')
            return result.returncode == 0
        except Exception as exc:
            self._log('dpkg repair 失败：' + str(exc))
            return False

    def _spawn_apt(self, command):
        process = subprocess.Popen(
            command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, bufsize=1)
        with self._lock:
            self._active_process = process
        return process

    def _apt_update_locked(self):
        if self._cancel_event.is_set():
            return False
        process = self._spawn_apt([
            'apt-get', 'update',
            '-o', 'Acquire::Retries=3',
            '-o', 'Acquire::http::Timeout=30',
        ])
        try:
            output, _ = process.communicate()
            if output:
                for line in output.splitlines()[-20:]:
                    if line.strip():
                        self._log('  ' + line.strip()[:160])
            if process.returncode != 0:
                self._repair_locked()
            return process.returncode == 0 and not self._cancel_event.is_set()
        finally:
            with self._lock:
                if self._active_process is process:
                    self._active_process = None

    def _apt_install_locked(self, packages):
        if self._cancel_event.is_set():
            return False
        command = [
            'apt-get', 'install', '-y', '--no-install-recommends',
            '-o', 'Acquire::Retries=5',
            '-o', 'Acquire::http::Timeout=120',
            '-o', 'Dpkg::Options::=--force-confdef',
            '-o', 'Dpkg::Options::=--force-confold',
        ] + list(packages)
        process = self._spawn_apt(command)
        try:
            if process.stdout:
                for raw in process.stdout:
                    line = raw.strip()
                    if line and any(token in line for token in ('Get:', 'Err:', 'Unpacking', 'Setting up', 'E:')):
                        self._log('  ' + line[:160])
                    if self._cancel_event.is_set() and process.poll() is None:
                        process.terminate()
            process.wait()
            if process.returncode != 0:
                self._repair_locked()
            return process.returncode == 0 and not self._cancel_event.is_set()
        finally:
            with self._lock:
                if self._active_process is process:
                    self._active_process = None

    def _with_install_lock(self, function):
        try:
            with driver_install_lock(timeout=300):
                if self._cancel_event.is_set():
                    return False
                return function()
        except DriverInstallBusy as exc:
            self._log('安装锁等待失败：' + str(exc))
            return False

    def _refresh(self):
        try:
            from cups_manager import cups_mgr
            cups_mgr._refresh_ppd_cache()
            cups_mgr._ppd_cache = None
            cups_mgr._ppd_cache_time = 0
        except Exception as exc:
            logger.warning('Failed to refresh PPD cache: %s', exc)

    def install_package(self, package_id):
        if package_id not in DRIVER_PACKAGES:
            return False, 'Package not found'
        if not self._begin(package_id):
            return False, 'Another installation is in progress'

        def worker():
            try:
                info = DRIVER_PACKAGES[package_id]
                packages = [package for package in info['packages'] if not self._is_package_installed(package)]
                self._log('=== 开始安装: ' + info['name'] + ' ===')

                def install_locked():
                    ok = self._apt_install_locked(packages)
                    if not ok and not self._cancel_event.is_set():
                        self._log('首次安装失败，更新软件源后在同一全局锁内重试一次')
                        self._apt_update_locked()
                        if self._cancel_event.is_set():
                            return False
                        ok = self._apt_install_locked(packages)
                    return ok

                ok = True if not packages else self._with_install_lock(install_locked)
                if ok:
                    self._log('✓ 软件包安装完成')
                    self._installed.add(package_id)
                    self._save_installed()
                    self._refresh()
                else:
                    self._log('✗ 软件包安装失败或已安全取消')
                    self._installed.discard(package_id)
                    self._save_installed()
            except Exception as exc:
                self._log('安装出错: ' + str(exc))
                logger.exception('Driver package install error')
            finally:
                self._finish()

        self._install_thread = threading.Thread(target=worker, daemon=True)
        self._install_thread.start()
        return True, 'Installation started'

    def install_recommended(self):
        if not self._begin('recommended'):
            return False, 'Another installation is in progress'

        def worker():
            try:
                ids = [key for key, value in DRIVER_PACKAGES.items() if value.get('recommended')]
                packages = []
                for package_id in ids:
                    for package in DRIVER_PACKAGES[package_id]['packages']:
                        if package not in packages and not self._is_package_installed(package):
                            packages.append(package)
                self._log('=== 开始安装推荐组件 ===')

                def install_locked():
                    self._log('步骤1/2: 在全局安装锁内更新软件源')
                    self._apt_update_locked()
                    if self._cancel_event.is_set():
                        return False
                    self._log(f'步骤2/2: 安装 {len(packages)} 个软件包')
                    return self._apt_install_locked(packages)

                ok = True if not packages else self._with_install_lock(install_locked)
                if ok:
                    self._installed.update(ids)
                    self._save_installed()
                    self._log('✓ 推荐组件安装完成')
                    self._refresh()
                else:
                    self._log('✗ 推荐组件安装失败或已安全取消')
            except Exception as exc:
                self._log('安装出错: ' + str(exc))
                logger.exception('Recommended install error')
            finally:
                self._finish()

        self._install_thread = threading.Thread(target=worker, daemon=True)
        self._install_thread.start()
        return True, 'Installing recommended packages'

    def force_reset(self):
        """Cancel only EasyPrinter's tracked subprocess; never use global process-name kills or delete locks."""
        self._log('⚠ 正在取消 EasyPrinter 当前驱动安装...')
        self._cancel_event.set()
        with self._lock:
            process = self._active_process
        if process and process.poll() is None:
            try:
                process.terminate()
                process.wait(timeout=8)
            except subprocess.TimeoutExpired:
                try:
                    process.kill()
                except Exception:
                    pass
            except Exception:
                pass
            return True, 'EasyPrinter installation process cancellation requested'
        if not self._installing:
            self._finish()
        return True, 'No EasyPrinter apt/dpkg subprocess is running'

    def _run_cmd(self, command):
        def execute():
            try:
                result = subprocess.run(command, capture_output=True, text=True, timeout=300)
                return result.returncode == 0, (result.stdout or '') + (result.stderr or '')
            except Exception as exc:
                return False, str(exc)
        if command and command[0] in ('apt', 'apt-get', 'dpkg', 'dpkg-query'):
            try:
                with driver_install_lock(timeout=300):
                    return execute()
            except DriverInstallBusy as exc:
                return False, str(exc)
        return execute()


driver_pkg_mgr = DriverPackageManager()


def _install_cups_package_hook():
    """Route the legacy CupsManager package helper through the serialized manager."""
    try:
        from cups_manager import cups_mgr
        from driver_strategy import package_for_brand

        def install_driver_package_locked(brand):
            return driver_pkg_mgr.install_package(package_for_brand(brand))

        cups_mgr.install_driver_package = install_driver_package_locked
    except Exception as exc:
        logger.warning('Unable to route legacy driver package install through global lock: %s', exc)


_install_cups_package_hook()

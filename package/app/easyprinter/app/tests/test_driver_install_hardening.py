import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

APP_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

import driver_bundle
import driver_installer
import fnos_driver_install_hardening as hardening
from driver_validation import DriverValidationError


class HardeningTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='ep-driver-hardening-')
        self.old_root = driver_bundle.DRIVER_ROOT
        self.old_bundles = driver_bundle.BUNDLES_ROOT
        self.old_model = driver_installer.CUPS_MODEL_DIR
        driver_bundle.DRIVER_ROOT = os.path.join(self.tmp, 'data', 'drivers')
        driver_bundle.BUNDLES_ROOT = os.path.join(driver_bundle.DRIVER_ROOT, 'bundles')
        driver_installer.CUPS_MODEL_DIR = os.path.join(self.tmp, 'cups-model')
        os.makedirs(driver_installer.CUPS_MODEL_DIR, exist_ok=True)

    def tearDown(self):
        driver_bundle.DRIVER_ROOT = self.old_root
        driver_bundle.BUNDLES_ROOT = self.old_bundles
        driver_installer.CUPS_MODEL_DIR = self.old_model
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write(self, rel, data=b'x', mode=0o644):
        path = os.path.join(self.tmp, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'wb') as handle:
            handle.write(data)
        os.chmod(path, mode)
        return path

    def manifest(self, bundle_id='bundle-test'):
        driver_bundle.ensure_bundle_dirs(bundle_id)
        return {
            'bundle_id': bundle_id,
            'original_filename': 'driver.zip',
            'sha256': '0' * 64,
            'format': 'archive',
            'vendor': 'Vendor',
            'package_names': [],
            'package_versions': {},
            'architecture': 'x86_64',
            'depends': {},
            'installed_at': 0,
            'ppd_files': [],
            'required_filters': [],
            'backends': [],
            'dependency_status': 'unchecked',
            'validation_state': 'UPLOADED',
            'print_verification': 'not_run',
            'source_files': [],
            'bound_printers': [],
        }

    def test_same_content_is_reused_but_different_content_never_overwrites(self):
        source = self.write('source/filter', b'vendor-filter', 0o755)
        destination = os.path.join(self.tmp, 'cups', 'filter', 'vendor-filter')

        installed, created = hardening._install_no_overwrite(
            source, destination, 0o755, 'filter')
        self.assertEqual(installed, destination)
        self.assertTrue(created)
        self.assertEqual(open(destination, 'rb').read(), b'vendor-filter')

        _installed, created_again = hardening._install_no_overwrite(
            source, destination, 0o755, 'filter')
        self.assertFalse(created_again)

        different = self.write('other/filter', b'other-vendor-filter', 0o755)
        with self.assertRaises(DriverValidationError) as ctx:
            hardening._install_no_overwrite(different, destination, 0o755, 'filter')
        self.assertEqual(ctx.exception.code, 'DRIVER_INSTALL_CONFLICT')
        self.assertEqual(open(destination, 'rb').read(), b'vendor-filter')

    def test_ppd_bundle_refuses_existing_different_filter(self):
        ppd = self.write('pkg/driver.ppd', b'ppd')
        candidate = self.write('pkg/filter/vendorfilter', b'new-filter', 0o755)
        filter_dir = os.path.join(self.tmp, 'cups', 'filter')
        backend_dir = os.path.join(self.tmp, 'cups', 'backend')
        os.makedirs(filter_dir, exist_ok=True)
        os.makedirs(backend_dir, exist_ok=True)
        existing = os.path.join(filter_dir, 'vendorfilter')
        with open(existing, 'wb') as handle:
            handle.write(b'existing-filter')
        os.chmod(existing, 0o755)

        manifest = self.manifest()
        driver_bundle.write_manifest(manifest)
        with mock.patch.object(driver_installer, 'validate_ppd_syntax', return_value=True), \
             mock.patch.object(driver_installer, 'parse_ppd', return_value={
                 'manufacturer': 'Vendor', 'model_name': 'Printer', 'nickname': 'Printer',
                 'required_filters': ['vendorfilter']}), \
             mock.patch.object(driver_installer, 'validate_binary', return_value={'architecture': 'script'}), \
             mock.patch.object(driver_installer, 'cups_program_dir',
                               side_effect=lambda kind: filter_dir if kind == 'filter' else backend_dir):
            with self.assertRaises(DriverValidationError) as ctx:
                hardening._install_ppd_bundle_hardened(
                    [ppd], manifest, [], candidate_filters={'vendorfilter': candidate})
        self.assertEqual(ctx.exception.code, 'DRIVER_INSTALL_CONFLICT')
        self.assertEqual(open(existing, 'rb').read(), b'existing-filter')

    def test_failed_late_validation_rolls_back_only_new_cups_files(self):
        ppd = self.write('pkg2/driver.ppd', b'ppd')
        candidate = self.write('pkg2/filter/vendorfilter', b'new-filter', 0o755)
        filter_dir = os.path.join(self.tmp, 'cups2', 'filter')
        backend_dir = os.path.join(self.tmp, 'cups2', 'backend')
        os.makedirs(filter_dir, exist_ok=True)
        os.makedirs(backend_dir, exist_ok=True)
        manifest = self.manifest('bundle-rollback')
        driver_bundle.write_manifest(manifest)

        with mock.patch.object(driver_installer, 'validate_ppd_syntax', return_value=True), \
             mock.patch.object(driver_installer, 'parse_ppd', return_value={
                 'manufacturer': 'Vendor', 'model_name': 'Printer', 'nickname': 'Printer',
                 'required_filters': ['vendorfilter']}), \
             mock.patch.object(driver_installer, 'validate_binary', return_value={'architecture': 'script'}), \
             mock.patch.object(driver_installer, 'validate_ppd_dependencies', return_value={
                 'manufacturer': 'Vendor', 'model_name': 'Printer', 'nickname': 'Printer'}), \
             mock.patch.object(driver_installer, 'discover_model_for_ppd', return_value=''), \
             mock.patch.object(driver_installer, 'require_cups_ready', return_value=None), \
             mock.patch.object(driver_installer, 'cups_program_dir',
                               side_effect=lambda kind: filter_dir if kind == 'filter' else backend_dir):
            with self.assertRaises(DriverValidationError) as ctx:
                hardening._install_ppd_bundle_hardened(
                    [ppd], manifest, [], candidate_filters={'vendorfilter': candidate})
        self.assertEqual(ctx.exception.code, 'DRIVER_NOT_DISCOVERABLE')
        self.assertFalse(os.path.exists(os.path.join(filter_dir, 'vendorfilter')))
        expected_ppd = driver_installer._ppd_system_path('bundle-rollback', 'driver.ppd')
        self.assertFalse(os.path.exists(expected_ppd))

    def test_dependency_resolution_failure_updates_apt_once_then_retries(self):
        deb = self.write('vendor.deb', b'deb')
        commands = []
        install_count = {'value': 0}

        def fake_run(command, timeout=0, cwd=None):
            commands.append(list(command))
            if command[:2] == ['apt-get', 'install']:
                install_count['value'] += 1
                if install_count['value'] == 1:
                    return 100, '', 'E: Unable to locate package libvendor1'
                return 0, 'Setting up vendor', ''
            if command[:2] == ['apt-get', 'update']:
                return 0, 'Hit: repository', ''
            return 0, '', ''

        with mock.patch.object(driver_installer, '_run', side_effect=fake_run), \
             mock.patch.object(driver_installer, '_repair_dpkg') as repair:
            hardening._apt_install_debs_hardened([deb], [])
        self.assertEqual(install_count['value'], 2)
        self.assertEqual(sum(1 for cmd in commands if cmd[:2] == ['apt-get', 'update']), 1)
        repair.assert_not_called()

    def test_maintainer_script_failure_is_not_blindly_retried(self):
        deb = self.write('vendor-script.deb', b'deb')
        commands = []

        def fake_run(command, timeout=0, cwd=None):
            commands.append(list(command))
            if command[:2] == ['apt-get', 'install']:
                return 100, '', 'dpkg: error processing package vendor (--configure): installed post-installation script returned error exit status 1'
            return 0, '', ''

        with mock.patch.object(driver_installer, '_run', side_effect=fake_run), \
             mock.patch.object(driver_installer, '_repair_dpkg', return_value=True) as repair:
            with self.assertRaises(DriverValidationError) as ctx:
                hardening._apt_install_debs_hardened([deb], [])
        self.assertEqual(ctx.exception.code, 'DRIVER_INSTALL_FAILED')
        self.assertEqual(sum(1 for cmd in commands if cmd[:2] == ['apt-get', 'install']), 1)
        self.assertEqual(sum(1 for cmd in commands if cmd[:2] == ['apt-get', 'update']), 0)
        repair.assert_called_once()

    def test_restore_skips_reinstall_when_exact_deb_is_already_installed(self):
        bundle_id = 'deb-exact'
        root = driver_bundle.ensure_bundle_dirs(bundle_id)
        deb = os.path.join(root, 'source', 'vendor.deb')
        with open(deb, 'wb') as handle:
            handle.write(b'deb')
        manifest = self.manifest(bundle_id)
        manifest.update({
            'format': 'deb',
            'package_names': ['vendor-driver'],
            'package_versions': {'vendor-driver': '1.2.3'},
            'architecture': 'amd64',
            'source_files': ['source/vendor.deb'],
        })
        driver_bundle.write_manifest(manifest)

        with mock.patch.object(driver_installer, '_precheck_deb', return_value={
                 'package': 'vendor-driver', 'version': '1.2.3', 'architecture': 'amd64', 'depends': ''}), \
             mock.patch.object(driver_installer, '_package_status', return_value={
                 'version': '1.2.3', 'architecture': 'amd64'}), \
             mock.patch.object(driver_installer, '_apt_install_debs') as install, \
             mock.patch.object(driver_installer, 'require_cups_ready', return_value=None), \
             mock.patch.object(driver_installer, '_validate_installed_package_files', return_value={
                 'ppd_files': [{'name': 'vendor.ppd', 'model_name': 'vendor/vendor.ppd'}],
                 'required_filters': [], 'backends': [], 'vendor': 'Vendor', 'package_files': {}}):
            restored = hardening._restore_deb_bundle_hardened(manifest, [])
        install.assert_not_called()
        self.assertEqual(restored['validation_state'], 'CUPS_VALIDATED')
        self.assertEqual(restored['print_verification'], 'not_run_after_restore')

    def test_restore_reinstalls_when_package_is_missing(self):
        bundle_id = 'deb-missing'
        root = driver_bundle.ensure_bundle_dirs(bundle_id)
        deb = os.path.join(root, 'source', 'vendor.deb')
        with open(deb, 'wb') as handle:
            handle.write(b'deb')
        manifest = self.manifest(bundle_id)
        manifest.update({
            'format': 'deb',
            'package_names': ['vendor-driver'],
            'package_versions': {'vendor-driver': '1.2.3'},
            'architecture': 'amd64',
            'source_files': ['source/vendor.deb'],
        })
        driver_bundle.write_manifest(manifest)

        statuses = [
            DriverValidationError('DRIVER_INSTALL_FAILED', 'missing'),
            {'version': '1.2.3', 'architecture': 'amd64'},
        ]
        with mock.patch.object(driver_installer, '_precheck_deb', return_value={
                 'package': 'vendor-driver', 'version': '1.2.3', 'architecture': 'amd64', 'depends': ''}), \
             mock.patch.object(driver_installer, '_package_status', side_effect=statuses), \
             mock.patch.object(driver_installer, '_apt_install_debs') as install, \
             mock.patch.object(driver_installer, 'require_cups_ready', return_value=None), \
             mock.patch.object(driver_installer, '_validate_installed_package_files', return_value={
                 'ppd_files': [{'name': 'vendor.ppd', 'model_name': 'vendor/vendor.ppd'}],
                 'required_filters': [], 'backends': [], 'vendor': 'Vendor', 'package_files': {}}):
            restored = hardening._restore_deb_bundle_hardened(manifest, [])
        install.assert_called_once_with([deb], mock.ANY)
        self.assertEqual(restored['validation_state'], 'CUPS_VALIDATED')


if __name__ == '__main__':
    unittest.main(verbosity=2)

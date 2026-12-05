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
import fnos_driver_restore_hardening as restore_hardening
from driver_validation import DriverValidationError


class RestoreHardeningTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='ep-driver-restore-')
        self.old_root = driver_bundle.DRIVER_ROOT
        self.old_bundles = driver_bundle.BUNDLES_ROOT
        self.old_model = driver_installer.CUPS_MODEL_DIR
        driver_bundle.DRIVER_ROOT = os.path.join(self.tmp, 'data', 'drivers')
        driver_bundle.BUNDLES_ROOT = os.path.join(driver_bundle.DRIVER_ROOT, 'bundles')
        driver_installer.CUPS_MODEL_DIR = os.path.join(self.tmp, 'cups-model')
        os.makedirs(driver_installer.CUPS_MODEL_DIR, exist_ok=True)
        self.filter_dir = os.path.join(self.tmp, 'cups', 'filter')
        self.backend_dir = os.path.join(self.tmp, 'cups', 'backend')
        os.makedirs(self.filter_dir, exist_ok=True)
        os.makedirs(self.backend_dir, exist_ok=True)

    def tearDown(self):
        driver_bundle.DRIVER_ROOT = self.old_root
        driver_bundle.BUNDLES_ROOT = self.old_bundles
        driver_installer.CUPS_MODEL_DIR = self.old_model
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write(self, path, data, mode=0o644):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'wb') as handle:
            handle.write(data)
        os.chmod(path, mode)
        return path

    def make_bundle(self, bundle_id='restore-bundle', state='PRINT_VERIFIED', bound=True):
        root = driver_bundle.ensure_bundle_dirs(bundle_id)
        filter_path = self.write(
            os.path.join(root, 'filter', 'vendorfilter'), b'bundle-filter', 0o755)
        ppd_path = self.write(
            os.path.join(root, 'ppd', 'vendor.ppd'), b'ppd', 0o644)
        manifest = {
            'bundle_id': bundle_id,
            'original_filename': 'vendor.zip',
            'sha256': '1' * 64,
            'format': 'archive',
            'vendor': 'Vendor',
            'package_names': [],
            'package_versions': {},
            'architecture': 'x86_64',
            'installed_at': 1,
            'ppd_files': [{
                'name': 'vendor.ppd',
                'persistent_path': ppd_path,
                'system_path': '',
                'model_name': 'vendor-custom/old/vendor.ppd',
            }],
            'required_filters': ['vendorfilter'],
            'backends': [],
            'dependency_status': 'validated',
            'validation_state': state,
            'print_verification': 'passed' if state == 'PRINT_VERIFIED' else 'not_run',
            'source_files': [],
            'bound_printers': ([{'printer_name': 'Queue1', 'driver_name': 'vendor.ppd'}]
                               if bound else []),
        }
        driver_bundle.write_manifest(manifest)
        return manifest, filter_path, ppd_path

    def common_patches(self, discover='vendor-custom/restore-bundle/vendor.ppd'):
        return (
            mock.patch.object(
                driver_installer, 'cups_program_dir',
                side_effect=lambda kind: self.filter_dir if kind == 'filter' else self.backend_dir),
            mock.patch.object(driver_installer, 'validate_binary', return_value={'architecture': 'script'}),
            mock.patch.object(driver_installer, 'validate_ppd_syntax', return_value=True),
            mock.patch.object(driver_installer, 'validate_ppd_dependencies', return_value={
                'manufacturer': 'Vendor', 'model_name': 'Model', 'nickname': 'Vendor Model'}),
            mock.patch.object(driver_installer, 'discover_model_for_ppd', return_value=discover),
        )

    def test_restore_refuses_different_existing_filter(self):
        manifest, _filter_path, _ppd_path = self.make_bundle()
        existing = self.write(
            os.path.join(self.filter_dir, 'vendorfilter'), b'other-vendor-filter', 0o755)
        patches = self.common_patches()
        with patches[0], patches[1], patches[2], patches[3], patches[4]:
            with self.assertRaises(DriverValidationError) as ctx:
                restore_hardening._restore_file_bundle_hardened(manifest, [])
        self.assertEqual(ctx.exception.code, 'DRIVER_INSTALL_CONFLICT')
        self.assertEqual(open(existing, 'rb').read(), b'other-vendor-filter')

    def test_restore_reuses_same_filter_and_invalidates_old_print_proof(self):
        manifest, filter_path, _ppd_path = self.make_bundle()
        existing = self.write(
            os.path.join(self.filter_dir, 'vendorfilter'), open(filter_path, 'rb').read(), 0o755)
        patches = self.common_patches()
        with patches[0], patches[1], patches[2], patches[3], patches[4]:
            restored = restore_hardening._restore_file_bundle_hardened(manifest, [])
        self.assertEqual(open(existing, 'rb').read(), b'bundle-filter')
        self.assertEqual(restored['validation_state'], 'BOUND')
        self.assertEqual(restored['print_verification'], 'not_run_after_restore')
        self.assertTrue(os.path.isfile(driver_installer._ppd_system_path('restore-bundle', 'vendor.ppd')))

    def test_restore_rolls_back_new_files_when_ppd_is_not_discoverable(self):
        manifest, _filter_path, _ppd_path = self.make_bundle('rollback-restore')
        patches = self.common_patches(discover='')
        with patches[0], patches[1], patches[2], patches[3], patches[4]:
            with self.assertRaises(DriverValidationError) as ctx:
                restore_hardening._restore_file_bundle_hardened(manifest, [])
        self.assertEqual(ctx.exception.code, 'DRIVER_NOT_DISCOVERABLE')
        self.assertFalse(os.path.exists(os.path.join(self.filter_dir, 'vendorfilter')))
        self.assertFalse(os.path.exists(
            driver_installer._ppd_system_path('rollback-restore', 'vendor.ppd')))


if __name__ == '__main__':
    unittest.main(verbosity=2)

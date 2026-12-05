import os
import shutil
import sys
import tempfile
import time
import unittest
from unittest import mock

APP_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

import driver_bundle
import driver_installer
import fnos_driver_review_blockers as review
from driver_validation import DriverValidationError


class ReviewBlockerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='ep-pr381-review-')
        self.old_root = driver_bundle.DRIVER_ROOT
        self.old_bundles = driver_bundle.BUNDLES_ROOT
        self.old_model = driver_installer.CUPS_MODEL_DIR
        self.old_ppd = driver_installer.CUPS_PPD_DIR
        driver_bundle.DRIVER_ROOT = os.path.join(self.tmp, 'data', 'drivers')
        driver_bundle.BUNDLES_ROOT = os.path.join(driver_bundle.DRIVER_ROOT, 'bundles')
        driver_installer.CUPS_MODEL_DIR = os.path.join(self.tmp, 'cups-model')
        driver_installer.CUPS_PPD_DIR = os.path.join(self.tmp, 'ppd')
        os.makedirs(driver_installer.CUPS_MODEL_DIR, exist_ok=True)
        os.makedirs(driver_installer.CUPS_PPD_DIR, exist_ok=True)

    def tearDown(self):
        driver_bundle.DRIVER_ROOT = self.old_root
        driver_bundle.BUNDLES_ROOT = self.old_bundles
        driver_installer.CUPS_MODEL_DIR = self.old_model
        driver_installer.CUPS_PPD_DIR = self.old_ppd
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write(self, rel, data=b'x'):
        path = os.path.join(self.tmp, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'wb') as handle:
            handle.write(data)
        return path

    def manifest(self, bundle_id, state='CUPS_VALIDATED', bound=None):
        item = {
            'bundle_id': bundle_id,
            'original_filename': bundle_id + '.ppd',
            'sha256': bundle_id.ljust(64, '0')[:64],
            'format': 'ppd',
            'vendor': 'Vendor',
            'package_names': [],
            'package_versions': {},
            'architecture': 'x86_64',
            'installed_at': time.time(),
            'ppd_files': [],
            'required_filters': [],
            'backends': [],
            'dependency_status': 'validated',
            'validation_state': state,
            'print_verification': 'not_run',
            'source_files': [],
            'bound_printers': list(bound or []),
            'print_verifications': {},
        }
        driver_bundle.write_manifest(item)
        return item

    def test_cups_completed_only_enters_pending_physical_confirmation(self):
        self.manifest('bundle-a')
        self.assertTrue(review.mark_bundle_bound_unique('bundle-a', 'Queue1', 'vendor.ppd'))
        out = review.start_physical_confirmation(
            'Queue1', 'bundle-a', 42,
            {'cups_state': 'completed', 'cups_job_id': 42})
        self.assertEqual(out['validation_state'], 'BOUND')
        self.assertEqual(out['print_verification'], 'pending_physical_confirmation')
        self.assertEqual(out['pending_physical_confirmation']['cups_job_id'], 42)
        self.assertNotEqual(out['validation_state'], 'PRINT_VERIFIED')

    def test_positive_physical_confirmation_promotes_exact_tuple(self):
        self.manifest('bundle-a')
        review.mark_bundle_bound_unique('bundle-a', 'Queue1', 'vendor.ppd')
        review.start_physical_confirmation('Queue1', 'bundle-a', 42, {'cups_state': 'completed'})
        out = review.confirm_physical_verification('Queue1', 'bundle-a', 42, True)
        self.assertEqual(out['validation_state'], 'PRINT_VERIFIED')
        self.assertEqual(out['print_verifications']['Queue1']['status'], 'passed')
        self.assertTrue(out['print_verifications']['Queue1']['physical_output_correct'])
        self.assertNotIn('pending_physical_confirmation', out)

    def test_negative_physical_confirmation_returns_bound_failed(self):
        self.manifest('bundle-a')
        review.mark_bundle_bound_unique('bundle-a', 'Queue1', 'vendor.ppd')
        review.start_physical_confirmation('Queue1', 'bundle-a', 42, {'cups_state': 'completed'})
        out = review.confirm_physical_verification('Queue1', 'bundle-a', 42, False)
        self.assertEqual(out['validation_state'], 'BOUND')
        self.assertEqual(out['print_verification'], 'failed')
        self.assertEqual(out['last_error_code'], 'DRIVER_PHYSICAL_OUTPUT_FAILED')

    def test_stale_job_or_bundle_cannot_confirm(self):
        self.manifest('bundle-a')
        review.mark_bundle_bound_unique('bundle-a', 'Queue1', 'vendor.ppd')
        review.start_physical_confirmation('Queue1', 'bundle-a', 42, {'cups_state': 'completed'})
        with self.assertRaises(DriverValidationError) as ctx:
            review.confirm_physical_verification('Queue1', 'bundle-a', 43, True)
        self.assertEqual(ctx.exception.code, 'DRIVER_PHYSICAL_CONFIRMATION_STALE')
        self.manifest('bundle-b')
        review.mark_bundle_bound_unique('bundle-b', 'Queue1', 'vendor-b.ppd')
        with self.assertRaises(DriverValidationError) as ctx2:
            review.confirm_physical_verification('Queue1', 'bundle-a', 42, True)
        self.assertEqual(ctx2.exception.code, 'DRIVER_BUNDLE_BINDING_MISMATCH')

    def test_mark_print_verification_true_is_guarded_not_direct_verified(self):
        self.manifest('bundle-a')
        review.mark_bundle_bound_unique('bundle-a', 'Queue1', 'vendor.ppd')
        out = review.mark_print_verification_guarded(
            'Queue1', True, {'cups_state': 'completed', 'cups_job_id': 99})
        self.assertEqual(out['validation_state'], 'BOUND')
        self.assertEqual(out['print_verification'], 'pending_physical_confirmation')

    def test_rebind_removes_queue_from_old_bundle(self):
        self.manifest('bundle-a')
        self.manifest('bundle-b')
        review.mark_bundle_bound_unique('bundle-a', 'Queue1', 'a.ppd')
        review.mark_bundle_bound_unique('bundle-b', 'Queue1', 'b.ppd')
        a = driver_bundle.load_manifest('bundle-a')
        b = driver_bundle.load_manifest('bundle-b')
        self.assertFalse(any(x.get('printer_name') == 'Queue1' for x in a['bound_printers']))
        self.assertTrue(any(x.get('printer_name') == 'Queue1' for x in b['bound_printers']))
        self.assertEqual(review.bundle_for_printer_unique('Queue1')['bundle_id'], 'bundle-b')

    def test_delete_recreate_rebind_cannot_verify_old_bundle(self):
        self.manifest('bundle-a')
        self.manifest('bundle-b')
        review.mark_bundle_bound_unique('bundle-a', 'Queue1', 'a.ppd')
        self.assertEqual(review.unbind_printer('Queue1'), 1)
        self.assertIsNone(review.bundle_for_printer_unique('Queue1'))
        review.mark_bundle_bound_unique('bundle-b', 'Queue1', 'b.ppd')
        review.start_physical_confirmation('Queue1', 'bundle-b', 7, {'cups_state': 'completed'})
        with self.assertRaises(DriverValidationError):
            review.confirm_physical_verification('Queue1', 'bundle-a', 7, True)
        self.assertEqual(review.bundle_for_printer_unique('Queue1')['bundle_id'], 'bundle-b')

    def test_normalize_duplicate_legacy_binding_keeps_latest_only(self):
        self.manifest('bundle-a', 'BOUND', [{'printer_name': 'Queue1', 'bound_at': 10}])
        self.manifest('bundle-b', 'BOUND', [{'printer_name': 'Queue1', 'bound_at': 20}])
        self.assertEqual(review.normalize_unique_bindings(), 1)
        self.assertEqual(review.bundle_for_printer_unique('Queue1')['bundle_id'], 'bundle-b')

    def test_archive_duplicate_basename_debs_persist_to_distinct_assets(self):
        first = self.write('a/vendor.deb', b'first-deb')
        second = self.write('b/vendor.deb', b'second-deb')
        self.manifest('deb-bundle', 'UPLOADED')
        manifest = driver_bundle.load_manifest('deb-bundle')
        infos = [
            {'package': 'pkg-a', 'version': '1', 'architecture': 'amd64', 'depends': ''},
            {'package': 'pkg-b', 'version': '1', 'architecture': 'amd64', 'depends': ''},
        ]
        with mock.patch.object(driver_installer, '_precheck_deb', side_effect=infos), \
             mock.patch.object(driver_installer, '_apt_install_debs'), \
             mock.patch.object(review, 'available_models', side_effect=[[], []]), \
             mock.patch.object(review, '_candidate_model_names_from_package_files', return_value=(set(), set())), \
             mock.patch.object(driver_installer, '_package_status', return_value={'version': '1', 'architecture': 'amd64'}), \
             mock.patch.object(driver_installer, 'require_cups_ready'), \
             mock.patch.object(driver_installer, '_validate_installed_package_files', return_value={
                 'ppd_files': [{'name': 'p.ppd', 'model_name': 'vendor/p.ppd'}],
                 'required_filters': [], 'backends': [], 'vendor': 'Vendor', 'package_files': {}}):
            out = review.install_deb_bundle_quarantined([first, second], manifest, [], persist_embedded=True)
        deb_rels = [x for x in out['source_files'] if x.lower().endswith('.deb')]
        self.assertEqual(len(deb_rels), 2)
        self.assertEqual(len(set(deb_rels)), 2)
        payloads = {open(os.path.join(driver_bundle.bundle_dir('deb-bundle'), rel), 'rb').read() for rel in deb_rels}
        self.assertEqual(payloads, {b'first-deb', b'second-deb'})

    def test_apt_success_validation_failure_persists_quarantine(self):
        deb = self.write('vendor.deb', b'deb')
        self.manifest('bad-deb', 'UPLOADED')
        manifest = driver_bundle.load_manifest('bad-deb')
        info = {'package': 'bad-pkg', 'version': '1', 'architecture': 'amd64', 'depends': ''}
        with mock.patch.object(driver_installer, '_precheck_deb', return_value=info), \
             mock.patch.object(driver_installer, '_apt_install_debs'), \
             mock.patch.object(review, 'available_models', side_effect=[[], ['drv:///bad/vendor.ppd']]), \
             mock.patch.object(review, '_candidate_model_names_from_package_files', return_value=({'drv:///bad/vendor.ppd'}, {'/usr/share/ppd/bad.ppd'})), \
             mock.patch.object(driver_installer, '_package_status', return_value={'version': '1', 'architecture': 'amd64'}), \
             mock.patch.object(driver_installer, 'require_cups_ready'), \
             mock.patch.object(driver_installer, '_validate_installed_package_files', side_effect=DriverValidationError('DRIVER_FILTER_MISSING', 'missing filter')):
            with self.assertRaises(DriverValidationError):
                review.install_deb_bundle_quarantined([deb], manifest, [], persist_embedded=False)
        failed = driver_bundle.load_manifest('bad-deb')
        self.assertIn('drv:///bad/vendor.ppd', failed['quarantined_models'])
        self.assertIn(os.path.realpath('/usr/share/ppd/bad.ppd'), [os.path.realpath(x) for x in failed['quarantined_ppd_paths']])
        self.assertEqual(failed['quarantine_reason'], 'installed_pending_cups_validation')

    def test_quarantined_model_is_filtered_from_cups_candidates(self):
        manifest = self.manifest('bad-deb', 'INSTALLED')
        manifest['quarantined_models'] = ['drv:///bad/vendor.ppd']
        driver_bundle.write_manifest(manifest)

        class DummyManager:
            def _get_available_ppds(self, *args, **kwargs):
                return ['drv:///bad/vendor.ppd', 'drv:///good/vendor.ppd']
            def delete_printer(self, name):
                return True

        class DummyModule:
            CupsManager = DummyManager

        review._patch_cups_manager(DummyModule)
        self.assertEqual(DummyManager()._get_available_ppds(), ['drv:///good/vendor.ppd'])

    def test_successful_deb_validation_clears_quarantine(self):
        deb = self.write('vendor.deb', b'deb')
        self.manifest('good-deb', 'UPLOADED')
        manifest = driver_bundle.load_manifest('good-deb')
        info = {'package': 'good-pkg', 'version': '1', 'architecture': 'amd64', 'depends': ''}
        with mock.patch.object(driver_installer, '_precheck_deb', return_value=info), \
             mock.patch.object(driver_installer, '_apt_install_debs'), \
             mock.patch.object(review, 'available_models', side_effect=[[], ['drv:///good/vendor.ppd']]), \
             mock.patch.object(review, '_candidate_model_names_from_package_files', return_value=({'drv:///good/vendor.ppd'}, set())), \
             mock.patch.object(driver_installer, '_package_status', return_value={'version': '1', 'architecture': 'amd64'}), \
             mock.patch.object(driver_installer, 'require_cups_ready'), \
             mock.patch.object(driver_installer, '_validate_installed_package_files', return_value={
                 'ppd_files': [{'name': 'p.ppd', 'model_name': 'drv:///good/vendor.ppd'}],
                 'required_filters': [], 'backends': [], 'vendor': 'Vendor', 'package_files': {}}):
            out = review.install_deb_bundle_quarantined([deb], manifest, [], persist_embedded=False)
        self.assertEqual(out['validation_state'], 'CUPS_VALIDATED')
        self.assertEqual(out['quarantined_models'], [])
        self.assertEqual(out['quarantined_ppd_paths'], [])


if __name__ == '__main__':
    unittest.main(verbosity=2)

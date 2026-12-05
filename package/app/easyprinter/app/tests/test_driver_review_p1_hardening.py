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
import driver_strategy
import fnos_driver_multi_queue_verification_hardening as multi
import fnos_driver_review_p1_hardening as p1
import fnos_vendor_driver_import as vendor_import


class DriverReviewP1HardeningTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='ep-driver-review-p1-')
        self.old_root = driver_bundle.DRIVER_ROOT
        self.old_bundles = driver_bundle.BUNDLES_ROOT
        self.old_file_restore = p1._ORIGINAL_FILE_RESTORE
        self.old_deb_restore = p1._ORIGINAL_DEB_RESTORE
        self.old_runtime_token_path = p1._RUNTIME_TOKEN_PATH
        driver_bundle.DRIVER_ROOT = os.path.join(self.tmp, 'data', 'drivers')
        driver_bundle.BUNDLES_ROOT = os.path.join(driver_bundle.DRIVER_ROOT, 'bundles')
        p1._RUNTIME_TOKEN_PATH = os.path.join(self.tmp, 'run', 'easyprinter-driver-runtime-id')

    def tearDown(self):
        driver_bundle.DRIVER_ROOT = self.old_root
        driver_bundle.BUNDLES_ROOT = self.old_bundles
        p1._ORIGINAL_FILE_RESTORE = self.old_file_restore
        p1._ORIGINAL_DEB_RESTORE = self.old_deb_restore
        p1._RUNTIME_TOKEN_PATH = self.old_runtime_token_path
        shutil.rmtree(self.tmp, ignore_errors=True)

    def manifest(self, bundle_id, state='BOUND', packages=None, versions=None, ppds=None,
                 quarantine_models=None, quarantine_paths=None, supersedes=None,
                 fmt='deb'):
        driver_bundle.ensure_bundle_dirs(bundle_id)
        item = {
            'bundle_id': bundle_id,
            'original_filename': bundle_id + ('.deb' if fmt == 'deb' else '.ppd'),
            'sha256': bundle_id.ljust(64, '0')[:64],
            'format': fmt,
            'vendor': 'Vendor',
            'package_names': list(packages or []),
            'package_versions': dict(versions or {}),
            'architecture': 'amd64' if packages else 'x86_64',
            'installed_at': time.time(),
            'ppd_files': list(ppds or []),
            'required_filters': [],
            'backends': [],
            'dependency_status': 'validated' if state in ('CUPS_VALIDATED', 'BOUND', 'PRINT_VERIFIED') else 'installed',
            'validation_state': state,
            'print_verification': 'not_run',
            'source_files': [],
            'bound_printers': [],
            'print_verifications': {},
            'quarantined_models': list(quarantine_models or []),
            'quarantined_ppd_paths': list(quarantine_paths or []),
        }
        if supersedes:
            item['supersedes_bundle_ids'] = list(supersedes)
        driver_bundle.write_manifest(item)
        return item

    @staticmethod
    def package_status(version_by_package):
        def status(package):
            version = version_by_package.get(package)
            if not version:
                raise RuntimeError('package not installed')
            return {'version': version, 'architecture': 'amd64'}
        return status

    def verified_two_queue_manifest(self, bundle_id):
        item = self.manifest(bundle_id, state='PRINT_VERIFIED')
        item['bound_printers'] = [
            {'printer_name': 'Queue1', 'driver_name': 'vendor.ppd', 'bound_at': 1},
            {'printer_name': 'Queue2', 'driver_name': 'vendor.ppd', 'bound_at': 2},
        ]
        item['print_verifications'] = {
            'Queue1': {'status': 'passed', 'cups_job_id': 101, 'physical_confirmed_at': 11},
            'Queue2': {'status': 'passed', 'cups_job_id': 102, 'physical_confirmed_at': 12},
        }
        item['pending_physical_confirmation'] = {
            'printer_name': 'Queue2', 'bundle_id': bundle_id, 'cups_job_id': 999}
        item['last_verified_at'] = 13
        item['last_print_verification'] = {'printer_name': 'Queue2', 'status': 'passed'}
        item['print_verification'] = 'passed'
        driver_bundle.write_manifest(item)
        return item

    @staticmethod
    def fake_restore(manifest, _log):
        manifest['validation_state'] = 'BOUND' if manifest.get('bound_printers') else 'CUPS_VALIDATED'
        manifest['print_verification'] = 'not_run_after_restore'
        driver_bundle.write_manifest(manifest)
        return manifest

    def assert_restore_requires_both_queues_to_reverify(self, restored):
        self.assertEqual(restored['validation_state'], 'BOUND')
        self.assertEqual(restored['print_verification'], 'not_run_after_restore')
        self.assertEqual(restored['print_verifications'], {})
        self.assertNotIn('pending_physical_confirmation', restored)
        self.assertNotIn('last_verified_at', restored)
        self.assertNotIn('last_print_verification', restored)
        self.assertEqual(restored['restore_generation'], 1)

        restored['print_verifications']['Queue1'] = {
            'status': 'passed', 'cups_job_id': 201, 'physical_confirmed_at': 21}
        multi.recompute_bundle_verification_state(restored)
        self.assertEqual(restored['validation_state'], 'BOUND')
        self.assertEqual(restored['print_verification'], 'partial')

        restored['print_verifications']['Queue2'] = {
            'status': 'passed', 'cups_job_id': 202, 'physical_confirmed_at': 22}
        multi.recompute_bundle_verification_state(restored)
        self.assertEqual(restored['validation_state'], 'PRINT_VERIFIED')
        self.assertEqual(restored['print_verification'], 'passed')

    def test_archive_ppd_restore_invalidates_all_old_queue_physical_proofs(self):
        manifest = self.verified_two_queue_manifest('archive-restore')
        p1._ORIGINAL_FILE_RESTORE = self.fake_restore
        restored = p1._restore_file_bundle_p1(manifest, [])
        self.assert_restore_requires_both_queues_to_reverify(restored)

    def test_deb_restore_invalidates_all_old_queue_physical_proofs(self):
        manifest = self.verified_two_queue_manifest('deb-restore')
        p1._ORIGINAL_DEB_RESTORE = self.fake_restore
        restored = p1._restore_deb_bundle_p1(manifest, [])
        self.assert_restore_requires_both_queues_to_reverify(restored)

    def test_repeat_restore_same_runtime_keeps_generation_and_clears_old_proofs(self):
        manifest = self.verified_two_queue_manifest('generation-restore')
        first = p1._restore_with_proof_invalidation(self.fake_restore, manifest, [])
        self.assertEqual(first['restore_generation'], 1)
        first['print_verifications']['Queue1'] = {'status': 'passed'}
        first['pending_physical_confirmation'] = {
            'printer_name': 'Queue1', 'bundle_id': 'generation-restore', 'cups_job_id': 301}
        first['last_verified_at'] = 31
        first['last_print_verification'] = {'printer_name': 'Queue1', 'status': 'passed'}
        first['print_verification'] = 'passed'
        driver_bundle.write_manifest(first)

        second = p1._restore_with_proof_invalidation(self.fake_restore, first, [])
        self.assertEqual(second['restore_generation'], 1)
        self.assertEqual(second['print_verifications'], {})
        self.assertNotIn('pending_physical_confirmation', second)
        self.assertNotIn('last_verified_at', second)
        self.assertNotIn('last_print_verification', second)
        self.assertEqual(second['print_verification'], 'not_run_after_restore')
        self.assertEqual(second['validation_state'], 'BOUND')

    def test_new_validated_bundle_supersedes_old_failed_quarantine_same_owner(self):
        model = 'drv:///vendor/model.ppd'
        path = '/usr/share/ppd/vendor/model.ppd'
        failed = self.manifest(
            'vendor-v1-failed', state='INSTALLED', packages=['vendor-driver'],
            versions={'vendor-driver': '1.0'},
            quarantine_models=[model], quarantine_paths=[path])
        validated = self.manifest(
            'vendor-v2-good', state='CUPS_VALIDATED', packages=['vendor-driver'],
            versions={'vendor-driver': '2.0'},
            ppds=[{'name': 'model.ppd', 'model_name': model, 'system_path': path}])

        with mock.patch.object(
                driver_installer, '_package_status',
                side_effect=self.package_status({'vendor-driver': '2.0'})):
            self.assertNotIn(model, p1.effective_quarantined_driver_models())
            self.assertNotIn(os.path.realpath(path), p1.effective_quarantined_driver_paths())
            self.assertFalse(p1.is_driver_model_quarantined_effective(model))
            self.assertFalse(p1.is_driver_path_quarantined_effective(path))

        failed_after = driver_bundle.load_manifest(failed['bundle_id'])
        good_after = driver_bundle.load_manifest(validated['bundle_id'])
        self.assertEqual(failed_after['validation_state'], 'INSTALLED')
        self.assertIn(model, failed_after['quarantined_models'])
        self.assertIn(path, failed_after['quarantined_ppd_paths'])
        self.assertEqual(good_after['validation_state'], 'CUPS_VALIDATED')

    def test_old_validated_v2_cannot_clear_new_failed_v3_quarantine(self):
        model = 'drv:///vendor/model.ppd'
        path = '/usr/share/ppd/vendor/model.ppd'
        self.manifest(
            'vendor-v2-good', state='CUPS_VALIDATED', packages=['vendor-driver'],
            versions={'vendor-driver': '2.0'},
            ppds=[{'name': 'model.ppd', 'model_name': model, 'system_path': path}])
        failed = self.manifest(
            'vendor-v3-failed', state='INSTALLED', packages=['vendor-driver'],
            versions={'vendor-driver': '3.0'},
            quarantine_models=[model], quarantine_paths=[path])

        with mock.patch.object(
                driver_installer, '_package_status',
                side_effect=self.package_status({'vendor-driver': '3.0'})):
            self.assertIn(model, p1.effective_quarantined_driver_models())
            self.assertIn(os.path.realpath(path), p1.effective_quarantined_driver_paths())
            self.assertTrue(p1.is_driver_model_quarantined_effective(model))
            self.assertTrue(p1.is_driver_path_quarantined_effective(path))

        old = driver_bundle.load_manifest('vendor-v2-good')
        failed_after = driver_bundle.load_manifest(failed['bundle_id'])
        self.assertEqual(old['validation_state'], 'CUPS_VALIDATED')
        self.assertIn(model, failed_after['quarantined_models'])
        self.assertIn(path, failed_after['quarantined_ppd_paths'])

    def test_failed_new_version_is_removed_from_candidate_sources_and_safe_auto(self):
        model = 'drv:///vendor/model-3000.ppd'
        path = '/usr/share/ppd/vendor/model-3000.ppd'
        self.manifest(
            'vendor-v2-good', state='CUPS_VALIDATED', packages=['vendor-driver'],
            versions={'vendor-driver': '2.0'},
            ppds=[{'name': 'model.ppd', 'model_name': model, 'system_path': path}])
        self.manifest(
            'vendor-v3-failed', state='INSTALLED', packages=['vendor-driver'],
            versions={'vendor-driver': '3.0'},
            quarantine_models=[model], quarantine_paths=[path])

        with mock.patch.object(
                driver_installer, '_package_status',
                side_effect=self.package_status({'vendor-driver': '3.0'})), \
             mock.patch.object(vendor_import, '_validated_custom_ppds', return_value={
                 model: {'path': path, 'bundle_id': 'vendor-v2-good'}}):
            with mock.patch.object(driver_installer, 'quarantined_driver_models', side_effect=p1.effective_quarantined_driver_models, create=True), \
                 mock.patch.object(driver_installer, 'quarantined_driver_paths', side_effect=p1.effective_quarantined_driver_paths, create=True):
                visible = vendor_import._quarantine_filtered_custom_ppds()
                base = vendor_import._filter_quarantined_models([model])
                candidates = vendor_import._merge_unique(list(visible.keys()), base)
                plan = driver_strategy.candidates('Vendor Model 3000', 'usb://Vendor/Model_3000', candidates)

        self.assertNotIn(model, visible)
        self.assertNotIn(model, base)
        self.assertFalse(plan['safe_auto_add'])
        self.assertFalse(any(item.get('driver') == model for item in plan['candidates']))

    def test_failed_new_version_rejects_explicit_model_and_path_binding(self):
        model = 'drv:///vendor/model.ppd'
        path = '/usr/share/ppd/vendor/model.ppd'
        self.manifest(
            'vendor-v2-good', state='CUPS_VALIDATED', packages=['vendor-driver'],
            versions={'vendor-driver': '2.0'},
            ppds=[{'name': 'model.ppd', 'model_name': model, 'system_path': path}])
        self.manifest(
            'vendor-v3-failed', state='INSTALLED', packages=['vendor-driver'],
            versions={'vendor-driver': '3.0'},
            quarantine_models=[model], quarantine_paths=[path])

        with mock.patch.object(
                driver_installer, '_package_status',
                side_effect=self.package_status({'vendor-driver': '3.0'})):
            with mock.patch.object(driver_installer, 'is_driver_model_quarantined', side_effect=p1.is_driver_model_quarantined_effective, create=True), \
                 mock.patch.object(driver_installer, 'is_driver_path_quarantined', side_effect=p1.is_driver_path_quarantined_effective, create=True):
                self.assertIn('禁止绑定', vendor_import._quarantine_bind_error(driver_name=model))
                self.assertIn('禁止绑定', vendor_import._quarantine_bind_error(ppd_file=path))

    def test_new_current_validated_v31_can_resolve_v3_failed_quarantine(self):
        model = 'drv:///vendor/model.ppd'
        path = '/usr/share/ppd/vendor/model.ppd'
        failed = self.manifest(
            'vendor-v3-failed', state='INSTALLED', packages=['vendor-driver'],
            versions={'vendor-driver': '3.0'},
            quarantine_models=[model], quarantine_paths=[path])
        self.manifest(
            'vendor-v31-good', state='CUPS_VALIDATED', packages=['vendor-driver'],
            versions={'vendor-driver': '3.1'},
            ppds=[{'name': 'model.ppd', 'model_name': model, 'system_path': path}])

        with mock.patch.object(
                driver_installer, '_package_status',
                side_effect=self.package_status({'vendor-driver': '3.1'})):
            self.assertNotIn(model, p1.effective_quarantined_driver_models())
            self.assertNotIn(os.path.realpath(path), p1.effective_quarantined_driver_paths())

        failed_after = driver_bundle.load_manifest(failed['bundle_id'])
        self.assertIn(model, failed_after['quarantined_models'])
        self.assertIn(path, failed_after['quarantined_ppd_paths'])

    def test_old_validated_version_mismatch_is_not_current_owner(self):
        manifest = self.manifest(
            'vendor-v2-good', state='CUPS_VALIDATED', packages=['vendor-driver'],
            versions={'vendor-driver': '2.0'})
        with mock.patch.object(
                driver_installer, '_package_status',
                side_effect=self.package_status({'vendor-driver': '3.0'})):
            self.assertFalse(p1._is_current_package_owner(manifest))
            self.assertEqual(p1._validated_owners([manifest]), [])

    def test_exact_current_validated_version_is_current_owner(self):
        manifest = self.manifest(
            'vendor-v31-good', state='CUPS_VALIDATED', packages=['vendor-driver'],
            versions={'vendor-driver': '3.1'})
        with mock.patch.object(
                driver_installer, '_package_status',
                side_effect=self.package_status({'vendor-driver': '3.1'})):
            self.assertTrue(p1._is_current_package_owner(manifest))
            owners = p1._validated_owners([manifest])
        self.assertEqual(len(owners), 1)
        self.assertEqual(owners[0]['versions']['vendor-driver'], '3.1')

    def test_multi_package_owner_requires_every_uploaded_package_to_match(self):
        manifest = self.manifest(
            'vendor-multi-good', state='CUPS_VALIDATED',
            packages=['vendor-core', 'vendor-filter'],
            versions={'vendor-core': '3.1', 'vendor-filter': '3.1'})
        with mock.patch.object(
                driver_installer, '_package_status',
                side_effect=self.package_status({
                    'vendor-core': '3.1', 'vendor-filter': '3.0'})):
            self.assertFalse(p1._is_current_package_owner(manifest))

    def test_unrelated_validated_bundle_does_not_resolve_failed_quarantine(self):
        model = 'drv:///vendor/model.ppd'
        failed_path = '/usr/share/ppd/vendor/model.ppd'
        self.manifest(
            'vendor-v1-failed', state='INSTALLED', packages=['vendor-driver'],
            versions={'vendor-driver': '1.0'},
            quarantine_models=[model], quarantine_paths=[failed_path])
        self.manifest(
            'unrelated-good', state='CUPS_VALIDATED', packages=['other-driver'],
            versions={'other-driver': '9.0'},
            ppds=[{'name': 'other.ppd', 'model_name': model,
                   'system_path': '/usr/share/ppd/other/model.ppd'}])

        with mock.patch.object(
                driver_installer, '_package_status',
                side_effect=self.package_status({'other-driver': '9.0'})):
            self.assertIn(model, p1.effective_quarantined_driver_models())
            self.assertIn(os.path.realpath(failed_path), p1.effective_quarantined_driver_paths())

    def test_same_path_package_rename_cannot_resolve_without_explicit_directional_proof(self):
        model = 'drv:///vendor/model.ppd'
        path = '/usr/share/ppd/vendor/model.ppd'
        self.manifest(
            'vendor-old-failed', state='INSTALLED', packages=['vendor-driver-old'],
            versions={'vendor-driver-old': '1.0'},
            quarantine_models=[model], quarantine_paths=[path])
        self.manifest(
            'vendor-new-good', state='BOUND', packages=['vendor-driver-new'],
            versions={'vendor-driver-new': '2.0'},
            ppds=[{'name': 'model.ppd', 'model_name': model, 'system_path': path}])

        with mock.patch.object(
                driver_installer, '_package_status',
                side_effect=self.package_status({'vendor-driver-new': '2.0'})):
            self.assertIn(model, p1.effective_quarantined_driver_models())
            self.assertIn(os.path.realpath(path), p1.effective_quarantined_driver_paths())

    def test_current_validated_custom_driver_chooses_current_package_owner_only(self):
        model = 'drv:///vendor/model.ppd'
        current_path = os.path.join(self.tmp, 'model.ppd')
        with open(current_path, 'wb') as handle:
            handle.write(b'current-v31-ppd')
        self.manifest(
            'vendor-v2-good', state='CUPS_VALIDATED', packages=['vendor-driver'],
            versions={'vendor-driver': '2.0'},
            ppds=[{'name': 'model.ppd', 'model_name': model, 'system_path': current_path}])
        self.manifest(
            'vendor-v31-good', state='CUPS_VALIDATED', packages=['vendor-driver'],
            versions={'vendor-driver': '3.1'},
            ppds=[{'name': 'model.ppd', 'model_name': model, 'system_path': current_path}])

        with mock.patch.object(
                driver_installer, '_package_status',
                side_effect=self.package_status({'vendor-driver': '3.1'})):
            visible = p1.current_validated_custom_drivers()
        self.assertEqual(visible[model]['bundle_id'], 'vendor-v31-good')


if __name__ == '__main__':
    unittest.main(verbosity=2)
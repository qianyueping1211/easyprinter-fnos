import contextlib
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
import driver_validation
import fnos_driver_review_p1_hardening as p1


class LpinfoModelParsingTests(unittest.TestCase):
    def test_plain_ppd_model(self):
        self.assertEqual(
            driver_validation._parse_lpinfo_model_line(
                'normal-driver.ppd Vendor Model'),
            'normal-driver.ppd')

    def test_subdirectory_ppd_model(self):
        self.assertEqual(
            driver_validation._parse_lpinfo_model_line(
                'subdir/normal-driver.ppd Vendor Model'),
            'subdir/normal-driver.ppd')

    def test_ppd_filename_with_one_space(self):
        line = 'konicaminolta/KONICA MINOLTA-bizhub 2202MF-Series.ppd KONICA MINOLTA bizhub 2202MF'
        self.assertEqual(
            driver_validation._parse_lpinfo_model_line(line),
            'konicaminolta/KONICA MINOLTA-bizhub 2202MF-Series.ppd')

    def test_ppd_filename_with_multiple_spaces(self):
        line = 'foo/Model Name With Multiple Spaces.ppd Vendor Model'
        self.assertEqual(
            driver_validation._parse_lpinfo_model_line(line),
            'foo/Model Name With Multiple Spaces.ppd')

    def test_ppd_gz_filename_with_spaces(self):
        line = 'foo/Model Name.ppd.gz Vendor Model'
        self.assertEqual(
            driver_validation._parse_lpinfo_model_line(line),
            'foo/Model Name.ppd.gz')

    def test_normal_non_file_uri_keeps_first_token_semantics(self):
        self.assertEqual(
            driver_validation._parse_lpinfo_model_line(
                'foomatic:0/ppd/vendor-driver Vendor Model'),
            'foomatic:0/ppd/vendor-driver')

    def test_malformed_prose_line_is_rejected(self):
        self.assertEqual(
            driver_validation._parse_lpinfo_model_line(
                'this is not a CUPS model URI'),
            '')
        self.assertEqual(
            driver_validation._parse_lpinfo_model_line(
                'Vendor Model Name.ppd description'),
            '')

    def test_available_models_uses_spaced_ppd_parser(self):
        output = (
            'normal-driver.ppd Vendor Model\n'
            'konicaminolta/KONICA MINOLTA-bizhub 2202MF-Series.ppd KONICA MINOLTA\n'
            'malformed prose line\n'
        )
        with mock.patch.object(
                driver_validation, 'run', return_value=(0, output, '')):
            self.assertEqual(driver_validation.available_models(), [
                'normal-driver.ppd',
                'konicaminolta/KONICA MINOLTA-bizhub 2202MF-Series.ppd',
            ])

    def test_discover_model_matches_spaced_ppd_exact_path(self):
        path = '/usr/share/ppd/konicaminolta/KONICA MINOLTA-bizhub 2202MF-Series.ppd'
        model = 'konicaminolta/KONICA MINOLTA-bizhub 2202MF-Series.ppd'
        with mock.patch.object(
                driver_validation, 'available_models', return_value=[model]):
            self.assertEqual(driver_validation.discover_model_for_ppd(path), model)

    def test_discover_model_accepts_standard_lsb_usr_prefix(self):
        path = '/usr/share/ppd/konicaminolta/KONICA MINOLTA-bizhub 2202MF-Series.ppd'
        model = 'lsb/usr/konicaminolta/KONICA MINOLTA-bizhub 2202MF-Series.ppd'
        with mock.patch.object(
                driver_validation, 'available_models', return_value=[model]):
            self.assertEqual(driver_validation.discover_model_for_ppd(path), model)

    def test_similar_suffix_or_wrong_path_is_not_discoverable(self):
        path = '/usr/share/ppd/konicaminolta/KONICA MINOLTA-bizhub 2202MF-Series.ppd'
        similar = [
            'other/konicaminolta/KONICA MINOLTA-bizhub 2202MF-Series.ppd',
            'konicaminolta/KONICA MINOLTA-bizhub 2202MF-Series-v2.ppd',
            'konicaminolta/KONICA MINOLTA-bizhub 2202MF-Series.ppd.gz',
        ]
        with mock.patch.object(
                driver_validation, 'available_models', return_value=similar):
            self.assertEqual(driver_validation.discover_model_for_ppd(path), '')


class RestoreProofInvalidationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='ep-restore-proof-')
        self.old_root = driver_bundle.DRIVER_ROOT
        self.old_bundles = driver_bundle.BUNDLES_ROOT
        self.old_token_path = p1._RUNTIME_TOKEN_PATH
        self.old_file_restore = p1._ORIGINAL_FILE_RESTORE
        driver_bundle.DRIVER_ROOT = os.path.join(self.tmp, 'drivers')
        driver_bundle.BUNDLES_ROOT = os.path.join(driver_bundle.DRIVER_ROOT, 'bundles')
        p1._RUNTIME_TOKEN_PATH = os.path.join(self.tmp, 'run', 'runtime-id')

    def tearDown(self):
        driver_bundle.DRIVER_ROOT = self.old_root
        driver_bundle.BUNDLES_ROOT = self.old_bundles
        p1._RUNTIME_TOKEN_PATH = self.old_token_path
        p1._ORIGINAL_FILE_RESTORE = self.old_file_restore
        shutil.rmtree(self.tmp, ignore_errors=True)

    def verified_manifest(self, bundle_id='restore-proof'):
        driver_bundle.ensure_bundle_dirs(bundle_id)
        item = {
            'bundle_id': bundle_id,
            'original_filename': 'vendor.ppd',
            'sha256': '1' * 64,
            'format': 'ppd',
            'vendor': 'Vendor',
            'package_names': [],
            'package_versions': {},
            'architecture': 'x86_64',
            'installed_at': 1,
            'ppd_files': [],
            'required_filters': [],
            'backends': [],
            'dependency_status': 'validated',
            'validation_state': 'PRINT_VERIFIED',
            'print_verification': 'passed',
            'source_files': [],
            'bound_printers': [
                {'printer_name': 'Queue1', 'driver_name': 'vendor.ppd', 'bound_at': 1}
            ],
            'print_verifications': {
                'Queue1': {
                    'status': 'passed',
                    'cups_job_id': 101,
                    'physical_confirmed_at': 10,
                }
            },
            'pending_physical_confirmation': {
                'printer_name': 'Queue1',
                'bundle_id': bundle_id,
                'cups_job_id': 102,
            },
            'last_verified_at': 11,
            'last_print_verification': {'status': 'passed'},
        }
        driver_bundle.write_manifest(item)
        return item

    @staticmethod
    def successful_restore(manifest, _log):
        manifest['validation_state'] = (
            'BOUND' if manifest.get('bound_printers') else 'CUPS_VALIDATED')
        manifest['print_verification'] = 'not_run_after_restore'
        driver_bundle.write_manifest(manifest)
        return manifest

    @staticmethod
    def failed_restore(_manifest, _log):
        raise driver_validation.DriverValidationError(
            'DRIVER_NOT_DISCOVERABLE', 'spaced PPD not discoverable')

    def assert_old_proof_cleared(self, manifest):
        self.assertNotEqual(manifest.get('print_verification'), 'passed')
        self.assertEqual(manifest.get('print_verifications'), {})
        self.assertNotIn('pending_physical_confirmation', manifest)
        self.assertNotIn('last_verified_at', manifest)
        self.assertNotIn('last_print_verification', manifest)

    def test_successful_restore_invalidates_before_validation(self):
        manifest = self.verified_manifest('success')
        restored = p1._restore_with_proof_invalidation(
            self.successful_restore, manifest, [])
        self.assertEqual(restored['validation_state'], 'BOUND')
        self.assertEqual(restored['print_verification'], 'not_run_after_restore')
        self.assertEqual(restored['restore_generation'], 1)
        self.assert_old_proof_cleared(restored)

    def test_failed_restore_reaches_degraded_with_old_proof_already_invalid(self):
        manifest = self.verified_manifest('failed')
        p1._ORIGINAL_FILE_RESTORE = self.failed_restore

        def wrapped_restore(item, log):
            return p1._restore_file_bundle_p1(item, log)

        with mock.patch.object(driver_installer, 'require_cups_ready', return_value=None), \
             mock.patch.object(driver_installer, '_migrate_legacy_flat_ppds', return_value=0), \
             mock.patch.object(driver_installer, 'list_manifests', return_value=[manifest]), \
             mock.patch.object(driver_installer, 'driver_install_lock',
                               side_effect=lambda timeout=300: contextlib.nullcontext()), \
             mock.patch.object(driver_installer, '_restore_file_bundle',
                               side_effect=wrapped_restore):
            result = driver_installer.restore_persistent_drivers()

        self.assertEqual(result['degraded'], 1)
        failed = driver_bundle.load_manifest('failed')
        self.assertEqual(failed['validation_state'], 'DEGRADED')
        self.assertEqual(failed['restore_generation'], 1)
        self.assert_old_proof_cleared(failed)

    def test_failed_then_successful_retry_same_runtime_does_not_double_generation(self):
        manifest = self.verified_manifest('retry')
        with self.assertRaises(driver_validation.DriverValidationError):
            p1._restore_with_proof_invalidation(self.failed_restore, manifest, [])

        after_fail = driver_bundle.load_manifest('retry')
        self.assertEqual(after_fail['restore_generation'], 1)
        self.assert_old_proof_cleared(after_fail)
        after_fail['validation_state'] = 'DEGRADED'
        driver_bundle.write_manifest(after_fail)

        restored = p1._restore_with_proof_invalidation(
            self.successful_restore, after_fail, [])
        self.assertEqual(restored['restore_generation'], 1)
        self.assertEqual(restored['validation_state'], 'BOUND')
        self.assertEqual(restored['print_verification'], 'not_run_after_restore')
        self.assert_old_proof_cleared(restored)

    def test_new_container_runtime_advances_generation_once(self):
        manifest = self.verified_manifest('new-runtime')
        first = p1._restore_with_proof_invalidation(
            self.successful_restore, manifest, [])
        self.assertEqual(first['restore_generation'], 1)

        os.unlink(p1._RUNTIME_TOKEN_PATH)
        second = p1._restore_with_proof_invalidation(
            self.successful_restore, first, [])
        self.assertEqual(second['restore_generation'], 2)
        third = p1._restore_with_proof_invalidation(
            self.successful_restore, second, [])
        self.assertEqual(third['restore_generation'], 2)


if __name__ == '__main__':
    unittest.main(verbosity=2)

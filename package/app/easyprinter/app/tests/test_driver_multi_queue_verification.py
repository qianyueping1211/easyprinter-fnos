import os
import shutil
import sys
import tempfile
import time
import unittest

APP_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

import driver_bundle
import driver_installer
import fnos_driver_review_blockers as review
import fnos_driver_multi_queue_verification_hardening as multi


class MultiQueuePhysicalVerificationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='ep-multi-queue-')
        self.old_root = driver_bundle.DRIVER_ROOT
        self.old_bundles = driver_bundle.BUNDLES_ROOT
        driver_bundle.DRIVER_ROOT = os.path.join(self.tmp, 'drivers')
        driver_bundle.BUNDLES_ROOT = os.path.join(driver_bundle.DRIVER_ROOT, 'bundles')
        self.old_confirm = multi._ORIGINAL_CONFIRM
        multi._ORIGINAL_CONFIRM = review.confirm_physical_verification
        review._recompute_state = multi.recompute_bundle_verification_state

    def tearDown(self):
        multi._ORIGINAL_CONFIRM = self.old_confirm
        driver_bundle.DRIVER_ROOT = self.old_root
        driver_bundle.BUNDLES_ROOT = self.old_bundles
        shutil.rmtree(self.tmp, ignore_errors=True)

    def manifest(self):
        item = {
            'bundle_id': 'bundle-shared',
            'original_filename': 'shared.ppd',
            'sha256': '1' * 64,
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
            'validation_state': 'CUPS_VALIDATED',
            'print_verification': 'not_run',
            'source_files': [],
            'bound_printers': [],
            'print_verifications': {},
        }
        driver_bundle.write_manifest(item)
        return item

    def test_bundle_requires_every_bound_queue_to_pass(self):
        self.manifest()
        self.assertTrue(review.mark_bundle_bound_unique('bundle-shared', 'Queue1', 'shared.ppd'))
        self.assertTrue(review.mark_bundle_bound_unique('bundle-shared', 'Queue2', 'shared.ppd'))

        review.start_physical_confirmation('Queue1', 'bundle-shared', 101, {'cups_state': 'completed'})
        first = multi.confirm_physical_verification_all_queues(
            'Queue1', 'bundle-shared', 101, True)
        self.assertEqual(first['validation_state'], 'BOUND')
        self.assertEqual(first['print_verification'], 'partial')
        self.assertEqual(first['print_verifications']['Queue1']['status'], 'passed')

        review.start_physical_confirmation('Queue2', 'bundle-shared', 102, {'cups_state': 'completed'})
        second = multi.confirm_physical_verification_all_queues(
            'Queue2', 'bundle-shared', 102, True)
        self.assertEqual(second['validation_state'], 'PRINT_VERIFIED')
        self.assertEqual(second['print_verification'], 'passed')
        self.assertEqual(second['print_verifications']['Queue2']['status'], 'passed')

    def test_adding_new_queue_invalidates_bundle_level_verified_state(self):
        self.manifest()
        review.mark_bundle_bound_unique('bundle-shared', 'Queue1', 'shared.ppd')
        review.start_physical_confirmation('Queue1', 'bundle-shared', 201, {'cups_state': 'completed'})
        passed = multi.confirm_physical_verification_all_queues(
            'Queue1', 'bundle-shared', 201, True)
        self.assertEqual(passed['validation_state'], 'PRINT_VERIFIED')

        review.mark_bundle_bound_unique('bundle-shared', 'Queue2', 'shared.ppd')
        current = driver_bundle.load_manifest('bundle-shared')
        self.assertEqual(current['validation_state'], 'BOUND')
        self.assertEqual(current['print_verification'], 'partial')


if __name__ == '__main__':
    unittest.main(verbosity=2)

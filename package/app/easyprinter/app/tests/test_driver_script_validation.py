import os
import sys
import tempfile
import unittest
from unittest import mock

APP_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

import driver_validation


class DriverScriptValidationTests(unittest.TestCase):
    def make_script(self, first_line):
        fd, path = tempfile.mkstemp(prefix='ep-filter-', suffix='.py')
        os.close(fd)
        with open(path, 'w', encoding='utf-8') as handle:
            handle.write(first_line + '\nexit 0\n')
        os.chmod(path, 0o755)
        self.addCleanup(lambda: os.path.exists(path) and os.unlink(path))
        return path

    def test_env_shebang_requires_real_interpreter(self):
        path = self.make_script('#!/usr/bin/env vendor-python-not-installed')

        def fake_which(name):
            if name in ('file', 'env'):
                return '/usr/bin/' + name
            return None

        with mock.patch.object(driver_validation.shutil, 'which', side_effect=fake_which), \
             mock.patch.object(driver_validation, 'run', return_value=(0, 'POSIX shell script', '')):
            with self.assertRaises(driver_validation.DriverValidationError) as ctx:
                driver_validation.validate_binary(path, 'vendor filter')
        self.assertEqual(ctx.exception.code, 'DRIVER_LIBRARY_MISSING')
        self.assertIn('vendor-python-not-installed', str(ctx.exception))

    def test_env_shebang_passes_when_real_interpreter_exists(self):
        path = self.make_script('#!/usr/bin/env python3')

        def fake_which(name):
            if name == 'file':
                return '/usr/bin/file'
            if name == 'python3':
                return '/usr/bin/python3'
            if name == 'env':
                return '/usr/bin/env'
            return None

        with mock.patch.object(driver_validation.shutil, 'which', side_effect=fake_which), \
             mock.patch.object(driver_validation, 'run', return_value=(0, 'Python script', '')):
            info = driver_validation.validate_binary(path, 'vendor filter')
        self.assertEqual(info['architecture'], 'script')
        self.assertEqual(info['interpreter'], 'python3')

    def test_env_S_shebang_extracts_command(self):
        launcher, required = driver_validation._script_command('#!/usr/bin/env -S python3 -u')
        self.assertEqual(launcher, '/usr/bin/env')
        self.assertEqual(required, 'python3')


if __name__ == '__main__':
    unittest.main(verbosity=2)

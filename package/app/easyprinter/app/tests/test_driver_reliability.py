import gzip
import io
import os
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest
import zipfile
from unittest import mock

APP_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

import driver_bundle
import driver_install_lock
import driver_installer
import driver_packages
import driver_strategy
import driver_validation
import fnos_driver_review_blockers as review

VALID_PPD = b'''*PPD-Adobe: "4.3"\n*FormatVersion: "4.3"\n*FileVersion: "1.0"\n*LanguageVersion: English\n*LanguageEncoding: ISOLatin1\n*PCFileName: "TEST.PPD"\n*Manufacturer: "Example"\n*Product: "(Example 1234)"\n*ModelName: "Example 1234"\n*NickName: "Example 1234 Vendor"\n*PSVersion: "(3010.000) 0"\n*LanguageLevel: "3"\n*ColorDevice: False\n*DefaultColorSpace: Gray\n*FileSystem: False\n*Throughput: "1"\n*LandscapeOrientation: Plus90\n*VariablePaperSize: False\n*TTRasterizer: Type42\n'''


def ppd_with_filter(name='vendorfilter', cups2=False):
    key = b'*cupsFilter2:' if cups2 else b'*cupsFilter:'
    value = (b'"application/pdf application/vnd.cups-raster 0 ' + name.encode() + b'"\n'
             if cups2 else b'"application/vnd.cups-raster 0 ' + name.encode() + b'"\n')
    return VALID_PPD + key + b' ' + value


def inspect_source(obj):
    import inspect
    return inspect.getsource(obj)


class TempLayout(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='ep-driver-test-')
        self.data = os.path.join(self.tmp, 'data')
        self.model = os.path.join(self.tmp, 'usr-share-cups-model')
        self.ppdroot = os.path.join(self.tmp, 'usr-share-ppd')
        os.makedirs(self.model, exist_ok=True)
        os.makedirs(self.ppdroot, exist_ok=True)
        self.old = {
            'bundle_root': driver_bundle.DRIVER_ROOT,
            'bundles_root': driver_bundle.BUNDLES_ROOT,
            'lock': driver_install_lock.LOCK_PATH,
            'model': driver_installer.CUPS_MODEL_DIR,
            'ppdroot': driver_installer.CUPS_PPD_DIR,
            'storage': driver_installer.CUSTOM_DRIVER_STORAGE,
            'legacy_ppd': driver_installer.LEGACY_PPDS_DIR,
            'legacy_filter': driver_installer.LEGACY_FILTERS_DIR,
            'legacy_backend': driver_installer.LEGACY_BACKENDS_DIR,
            'pkg_data': driver_packages.DRIVER_DATA_DIR,
            'pkg_file': driver_packages.INSTALLED_PACKAGES_FILE,
        }
        driver_bundle.DRIVER_ROOT = self.data
        driver_bundle.BUNDLES_ROOT = os.path.join(self.data, 'bundles')
        driver_install_lock.LOCK_PATH = os.path.join(self.data, '.install.lock')
        driver_installer.CUSTOM_DRIVER_STORAGE = self.data
        driver_installer.CUPS_MODEL_DIR = self.model
        driver_installer.CUPS_PPD_DIR = self.ppdroot
        driver_installer.LEGACY_PPDS_DIR = os.path.join(self.data, 'ppd')
        driver_installer.LEGACY_FILTERS_DIR = os.path.join(self.data, 'filter')
        driver_installer.LEGACY_BACKENDS_DIR = os.path.join(self.data, 'backend')
        driver_packages.DRIVER_DATA_DIR = self.data
        driver_packages.INSTALLED_PACKAGES_FILE = os.path.join(self.data, 'installed_packages.json')

    def tearDown(self):
        driver_bundle.DRIVER_ROOT = self.old['bundle_root']
        driver_bundle.BUNDLES_ROOT = self.old['bundles_root']
        driver_install_lock.LOCK_PATH = self.old['lock']
        driver_installer.CUPS_MODEL_DIR = self.old['model']
        driver_installer.CUPS_PPD_DIR = self.old['ppdroot']
        driver_installer.CUSTOM_DRIVER_STORAGE = self.old['storage']
        driver_installer.LEGACY_PPDS_DIR = self.old['legacy_ppd']
        driver_installer.LEGACY_FILTERS_DIR = self.old['legacy_filter']
        driver_installer.LEGACY_BACKENDS_DIR = self.old['legacy_backend']
        driver_packages.DRIVER_DATA_DIR = self.old['pkg_data']
        driver_packages.INSTALLED_PACKAGES_FILE = self.old['pkg_file']
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write(self, name, data=VALID_PPD, mode=0o644):
        path = os.path.join(self.tmp, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'wb') as handle:
            handle.write(data)
        os.chmod(path, mode)
        return path

    def build_deb(self, arch='amd64', package='easyprinter-test-driver', version='1.0', depends=''):
        root = tempfile.mkdtemp(dir=self.tmp)
        debian = os.path.join(root, 'DEBIAN')
        os.makedirs(debian)
        control = [
            f'Package: {package}', f'Version: {version}', 'Section: misc', 'Priority: optional',
            f'Architecture: {arch}', 'Maintainer: EasyPrinter Test <test@example.invalid>',
            'Description: EasyPrinter driver test package',
        ]
        if depends:
            control.append('Depends: ' + depends)
        with open(os.path.join(debian, 'control'), 'w', encoding='utf-8') as handle:
            handle.write('\n'.join(control) + '\n')
        out = os.path.join(self.tmp, f'{package}_{version}_{arch}.deb')
        subprocess.run(['dpkg-deb', '--build', root, out], check=True, capture_output=True)
        return out


class PpdValidationTests(TempLayout):
    def test_valid_ppd_passes(self):
        path = self.write('valid.ppd')
        with mock.patch.object(driver_validation.shutil, 'which', return_value=None):
            self.assertTrue(driver_validation.validate_ppd_syntax(path))

    def test_invalid_ppd_fails(self):
        path = self.write('bad.ppd', b'not a ppd')
        with self.assertRaises(driver_validation.DriverValidationError) as ctx:
            driver_validation.validate_ppd_syntax(path)
        self.assertEqual(ctx.exception.code, 'DRIVER_PPD_INVALID')

    def test_missing_cupsfilter_fails(self):
        path = self.write('filter.ppd', ppd_with_filter())
        with mock.patch.object(driver_validation, 'validate_ppd_syntax', return_value=True), \
             mock.patch.object(driver_validation, 'find_cups_program', return_value=None):
            with self.assertRaises(driver_validation.DriverValidationError) as ctx:
                driver_validation.validate_ppd_dependencies(path)
        self.assertEqual(ctx.exception.code, 'DRIVER_FILTER_MISSING')

    def test_existing_filter_passes(self):
        path = self.write('filter.ppd', ppd_with_filter())
        filt = self.write('vendorfilter', b'#!/bin/sh\nexit 0\n', 0o755)
        with mock.patch.object(driver_validation, 'validate_ppd_syntax', return_value=True), \
             mock.patch.object(driver_validation, 'find_cups_program', return_value=filt):
            meta = driver_validation.validate_ppd_dependencies(path)
        self.assertEqual(meta['required_filters'], ['vendorfilter'])

    def test_non_executable_filter_fails(self):
        path = self.write('filter.ppd', ppd_with_filter())
        filt = self.write('vendorfilter', b'#!/bin/sh\nexit 0\n', 0o644)
        with mock.patch.object(driver_validation, 'validate_ppd_syntax', return_value=True), \
             mock.patch.object(driver_validation, 'find_cups_program', return_value=filt):
            with self.assertRaises(driver_validation.DriverValidationError) as ctx:
                driver_validation.validate_ppd_dependencies(path)
        self.assertEqual(ctx.exception.code, 'DRIVER_FILTER_MISSING')

    def test_wrong_arch_fails(self):
        head = bytearray(64); head[:4] = b'\x7fELF'; head[4] = 2; head[5] = 1
        head[18:20] = (183).to_bytes(2, 'little')
        path = self.write('armfilter', bytes(head), 0o755)
        with self.assertRaises(driver_validation.DriverValidationError) as ctx:
            driver_validation.validate_binary(path)
        self.assertEqual(ctx.exception.code, 'DRIVER_ARCH_MISMATCH')

    def test_ldd_missing_dependency_fails(self):
        head = bytearray(64); head[:4] = b'\x7fELF'; head[4] = 2; head[5] = 1
        head[18:20] = (62).to_bytes(2, 'little')
        path = self.write('x64filter', bytes(head), 0o755)
        def fake_run(cmd, timeout=60, cwd=None):
            if cmd[0] == 'file': return 0, 'ELF 64-bit LSB executable', ''
            if cmd[0] == 'ldd': return 0, 'libvendor.so => not found\nlibc.so.6 => /lib/libc.so.6', ''
            return 0, '', ''
        with mock.patch.object(driver_validation.shutil, 'which', return_value='/usr/bin/tool'), \
             mock.patch.object(driver_validation, 'run', side_effect=fake_run):
            with self.assertRaises(driver_validation.DriverValidationError) as ctx:
                driver_validation.validate_binary(path)
        self.assertEqual(ctx.exception.code, 'DRIVER_LIBRARY_MISSING')
        self.assertIn('libvendor.so', str(ctx.exception))

    def test_gzip_ppd_works(self):
        path = os.path.join(self.tmp, 'valid.ppd.gz')
        with gzip.open(path, 'wb') as handle: handle.write(VALID_PPD)
        self.assertEqual(driver_validation.parse_ppd(path)['model_name'], 'Example 1234')

    def test_cupsfilter2_is_parsed(self):
        path = self.write('filter2.ppd', ppd_with_filter('filter2bin', cups2=True))
        self.assertEqual(driver_validation.parse_ppd(path)['required_filters'], ['filter2bin'])


class DebTests(TempLayout):
    def test_amd64_deb_precheck(self): self.assertEqual(driver_installer._precheck_deb(self.build_deb('amd64'))['architecture'], 'amd64')
    def test_all_deb_precheck(self): self.assertEqual(driver_installer._precheck_deb(self.build_deb('all', package='easyprinter-test-all'))['architecture'], 'all')
    def test_arm64_deb_rejected(self):
        with self.assertRaises(driver_validation.DriverValidationError) as ctx:
            driver_installer._precheck_deb(self.build_deb('arm64', package='easyprinter-test-arm'))
        self.assertEqual(ctx.exception.code, 'DRIVER_ARCH_MISMATCH')
    def test_malformed_deb_rejected(self):
        with self.assertRaises(driver_validation.DriverValidationError) as ctx:
            driver_installer._precheck_deb(self.write('broken.deb', b'not-deb'))
        self.assertEqual(ctx.exception.code, 'DRIVER_PACKAGE_INVALID')
    def test_failed_package_install_is_false(self):
        path = self.build_deb()
        with mock.patch.object(driver_installer, '_apt_install_debs', side_effect=driver_validation.DriverValidationError('DRIVER_INSTALL_FAILED', 'boom')):
            result = driver_installer.install_driver_file(path, 'vendor.deb')
        self.assertFalse(result['success']); self.assertEqual(result['error_code'], 'DRIVER_INSTALL_FAILED')
    def test_dependency_failure_is_false(self):
        path = self.build_deb()
        with mock.patch.object(driver_installer, '_apt_install_debs', side_effect=driver_validation.DriverValidationError('DRIVER_DEPENDENCY_FAILED', 'missing dep')):
            result = driver_installer.install_driver_file(path, 'vendor.deb')
        self.assertFalse(result['success']); self.assertEqual(result['error_code'], 'DRIVER_DEPENDENCY_FAILED')
    def test_half_configured_not_success(self):
        path = self.build_deb()
        with mock.patch.object(driver_installer, '_apt_install_debs', return_value=None), \
             mock.patch.object(driver_installer, '_package_status', side_effect=driver_validation.DriverValidationError('DRIVER_INSTALL_FAILED', 'half-configured')):
            self.assertFalse(driver_installer.install_driver_file(path, 'vendor.deb')['success'])
    def test_dpkg_query_success_status(self):
        with mock.patch.object(driver_installer, '_run', return_value=(0, 'install ok installed\t1.2\tamd64', '')):
            status = driver_installer._package_status('vendor')
        self.assertEqual(status['version'], '1.2'); self.assertEqual(status['architecture'], 'amd64')
    def test_package_provided_ppd_filter_validated(self):
        ppd = self.write('pkg.ppd'); backend = self.write('usr/lib/cups/backend/pkgbackend', b'#!/bin/sh\nexit 0\n', 0o755)
        with mock.patch.object(driver_installer, '_package_files', return_value=[ppd, backend]), \
             mock.patch.object(driver_installer, 'validate_ppd_dependencies', return_value={'manufacturer':'Vendor','required_filters':['vf']}), \
             mock.patch.object(driver_installer, 'discover_model_for_ppd', return_value='vendor-custom/pkg.ppd'), \
             mock.patch.object(driver_installer, 'validate_backend', return_value={'architecture':'script'}):
            data = driver_installer._validate_installed_package_files([{'package':'vendor'}])
        self.assertEqual(data['required_filters'], ['vf']); self.assertEqual(data['vendor'], 'Vendor'); self.assertEqual(len(data['backends']), 1)
    def test_deb_failure_has_no_extract_fallback(self):
        source = inspect_source(driver_installer); self.assertNotIn("dpkg-deb', '-x", source); self.assertNotIn('rpm2cpio', source)


class ArchiveTests(TempLayout):
    def test_safe_zip_extracts(self):
        path=os.path.join(self.tmp,'safe.zip')
        with zipfile.ZipFile(path,'w') as zf: zf.writestr('driver/test.ppd',VALID_PPD)
        out=os.path.join(self.tmp,'zipout');os.makedirs(out);driver_installer._safe_extract_archive(path,out)
        self.assertTrue(os.path.isfile(os.path.join(out,'driver','test.ppd')))
    def test_safe_tar_extracts(self):
        path=os.path.join(self.tmp,'safe.tar')
        with tarfile.open(path,'w') as tf:
            info=tarfile.TarInfo('driver/test.ppd');info.size=len(VALID_PPD);tf.addfile(info,io.BytesIO(VALID_PPD))
        out=os.path.join(self.tmp,'tarout');os.makedirs(out);driver_installer._safe_extract_archive(path,out)
        self.assertTrue(os.path.isfile(os.path.join(out,'driver','test.ppd')))
    def test_path_traversal_rejected(self):
        path=os.path.join(self.tmp,'traversal.zip')
        with zipfile.ZipFile(path,'w') as zf: zf.writestr('../escape.ppd',VALID_PPD)
        out=os.path.join(self.tmp,'o1');os.makedirs(out)
        with self.assertRaises(driver_validation.DriverValidationError): driver_installer._safe_extract_archive(path,out)
    def test_absolute_path_rejected(self):
        with self.assertRaises(driver_validation.DriverValidationError): driver_installer._archive_member_name('/etc/passwd')
    def test_zip_symlink_rejected(self):
        path=os.path.join(self.tmp,'link.zip');info=zipfile.ZipInfo('driver/link');info.create_system=3;info.external_attr=(stat.S_IFLNK|0o777)<<16
        with zipfile.ZipFile(path,'w') as zf: zf.writestr(info,'../../etc/passwd')
        out=os.path.join(self.tmp,'o2');os.makedirs(out)
        with self.assertRaises(driver_validation.DriverValidationError): driver_installer._safe_extract_archive(path,out)
    def test_tar_symlink_rejected(self):
        path=os.path.join(self.tmp,'symlink.tar')
        with tarfile.open(path,'w') as tf: info=tarfile.TarInfo('link');info.type=tarfile.SYMTYPE;info.linkname='/etc/passwd';tf.addfile(info)
        out=os.path.join(self.tmp,'o3');os.makedirs(out)
        with self.assertRaises(driver_validation.DriverValidationError): driver_installer._safe_extract_archive(path,out)
    def test_tar_hardlink_rejected(self):
        path=os.path.join(self.tmp,'hard.tar')
        with tarfile.open(path,'w') as tf: info=tarfile.TarInfo('hard');info.type=tarfile.LNKTYPE;info.linkname='target';tf.addfile(info)
        out=os.path.join(self.tmp,'o4');os.makedirs(out)
        with self.assertRaises(driver_validation.DriverValidationError): driver_installer._safe_extract_archive(path,out)
    def test_tar_device_rejected(self):
        path=os.path.join(self.tmp,'device.tar')
        with tarfile.open(path,'w') as tf: info=tarfile.TarInfo('device');info.type=tarfile.CHRTYPE;info.devmajor=1;info.devminor=3;tf.addfile(info)
        out=os.path.join(self.tmp,'o5');os.makedirs(out)
        with self.assertRaises(driver_validation.DriverValidationError): driver_installer._safe_extract_archive(path,out)
    def test_tar_fifo_rejected(self):
        path=os.path.join(self.tmp,'fifo.tar')
        with tarfile.open(path,'w') as tf: info=tarfile.TarInfo('fifo');info.type=tarfile.FIFOTYPE;tf.addfile(info)
        out=os.path.join(self.tmp,'o6');os.makedirs(out)
        with self.assertRaises(driver_validation.DriverValidationError): driver_installer._safe_extract_archive(path,out)
    def test_too_many_files_rejected(self):
        path=os.path.join(self.tmp,'many.zip')
        with zipfile.ZipFile(path,'w') as zf: zf.writestr('a','1');zf.writestr('b','2')
        out=os.path.join(self.tmp,'o7');os.makedirs(out)
        with mock.patch.object(driver_installer,'MAX_ARCHIVE_FILES',1):
            with self.assertRaises(driver_validation.DriverValidationError): driver_installer._safe_extract_archive(path,out)
    def test_expansion_size_limit(self):
        path=os.path.join(self.tmp,'large.zip')
        with zipfile.ZipFile(path,'w') as zf: zf.writestr('a',b'12345')
        out=os.path.join(self.tmp,'o8');os.makedirs(out)
        with mock.patch.object(driver_installer,'MAX_ARCHIVE_TOTAL',4):
            with self.assertRaises(driver_validation.DriverValidationError): driver_installer._safe_extract_archive(path,out)
    def test_single_file_size_limit(self):
        path=os.path.join(self.tmp,'single.zip')
        with zipfile.ZipFile(path,'w') as zf: zf.writestr('a',b'12345')
        out=os.path.join(self.tmp,'o9');os.makedirs(out)
        with mock.patch.object(driver_installer,'MAX_ARCHIVE_SINGLE',4):
            with self.assertRaises(driver_validation.DriverValidationError): driver_installer._safe_extract_archive(path,out)
    def test_archive_multiple_debs_installed_as_group(self):
        archive=self.write('bundle.zip',b'x');manifest={'bundle_id':'x','source_files':[]}
        def fake_extract(_path,dest):
            open(os.path.join(dest,'a.deb'),'wb').write(b'a');open(os.path.join(dest,'b.deb'),'wb').write(b'b')
        with mock.patch.object(driver_installer,'_safe_extract_archive',side_effect=fake_extract),mock.patch.object(driver_installer,'_install_deb_bundle',return_value={'ok':True}) as install:
            self.assertEqual(driver_installer._install_archive_bundle(archive,manifest,[]),{'ok':True})
        self.assertEqual(len(install.call_args.args[0]),2)
    def test_archive_install_sh_not_executed(self):
        path=os.path.join(self.tmp,'shell.zip')
        with zipfile.ZipFile(path,'w') as zf: zf.writestr('install.sh','#!/bin/sh\ntouch /tmp/should-not-run\n')
        with mock.patch.object(driver_installer,'_run') as run:
            with self.assertRaises(driver_validation.DriverValidationError): driver_installer._install_archive_bundle(path,{'bundle_id':'x','source_files':[]},[])
        self.assertFalse(any(call.args and call.args[0] and call.args[0][0]=='bash' for call in run.call_args_list))


class UnsupportedTests(TempLayout):
    def test_rpm_rejected_clearly(self):
        result=driver_installer.install_driver_file(self.write('vendor.rpm',b'rpm'),'vendor.rpm');self.assertFalse(result['success']);self.assertEqual(result['error_code'],'DRIVER_FORMAT_UNSUPPORTED')
    def test_sh_rejected_clearly(self):
        result=driver_installer.install_driver_file(self.write('install.sh',b'#!/bin/sh\nexit 0\n',0o755),'install.sh');self.assertFalse(result['success']);self.assertEqual(result['error_code'],'DRIVER_FORMAT_UNSUPPORTED')


class AutoMatchingTests(unittest.TestCase):
    def test_exact_model_works(self):
        ppds=['drv:///hp/hp-laserjet-1188a.ppd'];plan=driver_strategy.candidates('HP LaserJet 1188a','usb://HP/LaserJet_1188a',ppds);self.assertTrue(plan['safe_auto_add']);self.assertEqual(plan['candidates'][0]['driver'],ppds[0])
    def test_explicit_compatible_rule_works(self):
        plan=driver_strategy.candidates('Brother HL-2260D','usb://Brother/HL-2260D',['drv:///brlaser/Brother-HL-2220-br2220.ppd']);self.assertTrue(plan['safe_auto_add']);self.assertIn('br2220',plan['candidates'][0]['driver'].lower())
    def test_same_brand_wrong_model_does_not_auto_add(self): self.assertFalse(driver_strategy.candidates('HP LaserJet 1188a','usb://HP/LaserJet_1188a',['drv:///hp/hpcups-hp-laserjet-1020.ppd'])['safe_auto_add'])
    def test_cross_brand_does_not_auto_add(self): self.assertFalse(driver_strategy.candidates('HP LaserJet 1188a','usb://HP/LaserJet_1188a',['drv:///brother/brlaser-hl-2260.ppd'])['safe_auto_add'])
    def test_unknown_model_requires_manual(self): self.assertFalse(driver_strategy.candidates('Mystery Printer XQZ','usb://Unknown/XQZ',['drv:///sample.drv/generpcl.ppd'])['safe_auto_add'])
    def test_vendor_custom_is_manual_only(self): self.assertFalse(driver_strategy.candidates('Vendor 1234','usb://Vendor/1234',['vendor-custom/bundle/vendor-9999.ppd'])['safe_auto_add'])


class PersistenceAndBindingTests(TempLayout):
    def make_manifest(self,state='CUPS_VALIDATED'):
        source=self.write('p.ppd');bid,digest=driver_bundle.bundle_id_for(source,'p.ppd');driver_bundle.ensure_bundle_dirs(bid);ppath=driver_bundle.copy_into_bundle(bid,'ppd',source)
        manifest={'bundle_id':bid,'original_filename':'p.ppd','sha256':digest,'format':'ppd','vendor':'Vendor','package_names':[],'package_versions':{},'architecture':'x86_64','installed_at':time.time(),'ppd_files':[{'name':'p.ppd','system_path':source,'persistent_path':ppath,'model_name':'vendor-custom/%s/p.ppd'%bid}],'required_filters':[],'backends':[],'dependency_status':'validated','validation_state':state,'bound_printers':[],'print_verification':'not_run','source_files':[]}
        driver_bundle.write_manifest(manifest);return manifest
    def test_collision_safe_bundle_ids(self):
        a=self.write('a/printer.ppd',VALID_PPD);b=self.write('b/printer.ppd',VALID_PPD+b'\n*% different\n');self.assertNotEqual(driver_bundle.bundle_id_for(a,'printer.ppd')[0],driver_bundle.bundle_id_for(b,'printer.ppd')[0])
    def test_manifest_round_trip(self): self.assertEqual(driver_bundle.load_manifest(self.make_manifest()['bundle_id'])['validation_state'],'CUPS_VALIDATED')
    def test_only_validated_custom_is_selectable(self):
        good=self.make_manifest('CUPS_VALIDATED');bad=dict(good);bad['bundle_id']=good['bundle_id']+'-bad';bad['validation_state']='UPLOADED';bp=dict(good['ppd_files'][0]);bp['model_name']='vendor-custom/bad/p.ppd';bad['ppd_files']=[bp];driver_bundle.ensure_bundle_dirs(bad['bundle_id']);driver_bundle.write_manifest(bad);rows=driver_installer.validated_custom_drivers();self.assertIn(good['ppd_files'][0]['model_name'],rows);self.assertNotIn(bp['model_name'],rows)
    def test_mark_bound_preserves_exact_choice(self):
        m=self.make_manifest();self.assertTrue(driver_installer.mark_bundle_bound(m['bundle_id'],'Queue1',m['ppd_files'][0]['model_name']));loaded=driver_bundle.load_manifest(m['bundle_id']);self.assertEqual(loaded['validation_state'],'BOUND');self.assertEqual(loaded['bound_printers'][0]['driver_name'],m['ppd_files'][0]['model_name'])
    def test_cups_completed_requires_physical_confirmation(self):
        m=self.make_manifest();review.mark_bundle_bound_unique(m['bundle_id'],'Queue1','vendor-custom/x');out=review.mark_print_verification_guarded('Queue1',True,{'cups_state':'completed','cups_job_id':123});self.assertEqual(out['validation_state'],'BOUND');self.assertEqual(out['print_verification'],'pending_physical_confirmation');confirmed=review.confirm_physical_verification('Queue1',m['bundle_id'],123,True);self.assertEqual(confirmed['validation_state'],'PRINT_VERIFIED')
    def test_failed_print_returns_to_bound(self):
        m=self.make_manifest();review.mark_bundle_bound_unique(m['bundle_id'],'Queue1','vendor-custom/x');out=review.mark_print_verification_guarded('Queue1',False,{'cups_state':'aborted'});self.assertEqual(out['validation_state'],'BOUND');self.assertEqual(out['print_verification'],'failed')
    def test_file_bundle_restore_revalidates(self):
        m=self.make_manifest('PRINT_VERIFIED')
        with mock.patch.object(driver_installer,'validate_ppd_syntax',return_value=True),mock.patch.object(driver_installer,'validate_ppd_dependencies',return_value={'manufacturer':'Vendor','model_name':'P','nickname':'P'}),mock.patch.object(driver_installer,'discover_model_for_ppd',return_value=m['ppd_files'][0]['model_name']):out=driver_installer._restore_file_bundle(m,[])
        self.assertEqual(out['validation_state'],'CUPS_VALIDATED');self.assertEqual(out['print_verification'],'not_run_after_restore')
    def test_deb_restore_reinstalls_source(self):
        deb=self.build_deb();bid,digest=driver_bundle.bundle_id_for(deb,'vendor.deb');driver_bundle.ensure_bundle_dirs(bid);saved=driver_bundle.copy_into_bundle(bid,'source',deb);manifest={'bundle_id':bid,'original_filename':'vendor.deb','sha256':digest,'format':'deb','package_names':['easyprinter-test-driver'],'package_versions':{'easyprinter-test-driver':'1.0'},'architecture':'amd64','ppd_files':[],'required_filters':[],'backends':[],'dependency_status':'validated','validation_state':'CUPS_VALIDATED','bound_printers':[],'source_files':[os.path.relpath(saved,driver_bundle.bundle_dir(bid))]}
        with mock.patch.object(driver_installer,'_apt_install_debs') as apt,mock.patch.object(driver_installer,'_package_status',return_value={'version':'1.0','architecture':'amd64'}),mock.patch.object(driver_installer,'require_cups_ready',return_value=None),mock.patch.object(driver_installer,'_validate_installed_package_files',return_value={'ppd_files':[{'name':'p.ppd'}],'required_filters':[],'backends':[],'vendor':'Vendor','package_files':{}}):out=driver_installer._restore_deb_bundle(manifest,[])
        apt.assert_called_once();self.assertEqual(out['validation_state'],'CUPS_VALIDATED')


class ConcurrencyTests(TempLayout):
    def test_global_lock_blocks_second_installer(self):
        entered=threading.Event();release=threading.Event()
        def holder():
            with driver_install_lock.driver_install_lock(timeout=1):entered.set();release.wait(1)
        thread=threading.Thread(target=holder);thread.start();self.assertTrue(entered.wait(1))
        try:
            with self.assertRaises(driver_install_lock.DriverInstallBusy):
                with driver_install_lock.driver_install_lock(timeout=.05,poll_interval=.01):pass
        finally:release.set();thread.join(1)
    def test_reset_does_not_kill_unrelated_process(self):
        mgr=driver_packages.DriverPackageManager();proc=subprocess.Popen([sys.executable,'-c','import time;time.sleep(5)'])
        try:mgr.force_reset();self.assertIsNone(proc.poll())
        finally:
            proc.terminate()
            try:proc.wait(timeout=2)
            except subprocess.TimeoutExpired:proc.kill()
    def test_reset_source_has_no_global_pkill(self):
        source=inspect_source(driver_packages.DriverPackageManager.force_reset);self.assertNotIn("['pkill'",source);self.assertNotIn('/var/lib/dpkg/lock',source)
    def test_package_and_upload_use_same_lock_path(self):
        self.assertEqual(driver_install_lock.LOCK_PATH,os.path.join(self.data,'.install.lock'));self.assertIn('driver_install_lock',inspect_source(driver_packages.DriverPackageManager._with_install_lock));self.assertIn('driver_install_lock',inspect_source(driver_installer.install_driver_file))


class RealPrintStateTests(unittest.TestCase):
    def test_completed_is_only_cups_stage_completion(self): self.assertTrue(driver_installer.print_result_is_verified({'success':True,'cups_state':'completed'}))
    def test_aborted_fails(self): self.assertFalse(driver_installer.print_result_is_verified({'success':False,'cups_state':'aborted'}))
    def test_stopped_fails(self): self.assertFalse(driver_installer.print_result_is_verified({'success':False,'cups_state':'stopped'}))
    def test_timeout_fails(self): self.assertFalse(driver_installer.print_result_is_verified({'success':False,'cups_state':'unknown','message':'timeout'}))
    def test_filter_failure_fails(self): self.assertFalse(driver_installer.print_result_is_verified({'success':False,'cups_state':'stopped','message':'filter failed'}))
    def test_backend_failure_fails(self): self.assertFalse(driver_installer.print_result_is_verified({'success':False,'cups_state':'aborted','message':'backend failed'}))


class SecuritySourceTests(unittest.TestCase):
    def test_no_user_shell_execution_in_installer(self): source=inspect_source(driver_installer);self.assertNotIn("['bash'",source);self.assertNotIn('install.sh 返回码',source)
    def test_no_rpm_extractor(self): source=inspect_source(driver_installer);self.assertNotIn('rpm2cpio',source);self.assertNotIn("['cpio'",source)
    def test_no_deb_extract_fake_install(self): self.assertNotIn("['dpkg-deb', '-x'",inspect_source(driver_installer))
    def test_no_manual_dpkg_lock_delete(self): self.assertNotIn("rm', '-f', '/var/lib/dpkg/lock",inspect_source(driver_packages))
    def test_supported_uploads_do_not_include_rpm_or_sh(self): self.assertNotIn('.rpm',driver_installer.SUPPORTED_UPLOADS);self.assertNotIn('.sh',driver_installer.SUPPORTED_UPLOADS)


if __name__ == '__main__':
    unittest.main(verbosity=2)

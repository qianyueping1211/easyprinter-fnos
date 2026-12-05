# fnOS Driver Reliability Acceptance

This checklist is the release gate for vendor driver installation. It is intentionally stricter than “CUPS accepted the queue”.

## Automated gate

Run from the repository root:

```bash
python3 -m compileall -q fnos/app/docker/app
python3 -m unittest discover -s fnos/app/docker/app/tests -p 'test_driver*.py' -v
python3 tests/fnos_vendor_driver_import_selftest.py
```

Expected result: all tests PASS. The GitHub workflow `.github/workflows/fnos-uninstall-safety.yml` runs the same driver suite when a GitHub-hosted runner is available.

## fnOS container gate

Inside the running EasyPrinter container, confirm:

```bash
uname -m
cat /etc/os-release
command -v dpkg-deb apt-get dpkg-query lpinfo lpstat cupstestppd ldd
lpstat -r
```

Expected baseline:

- architecture: `x86_64`
- Debian Bookworm based image
- CUPS scheduler running
- `dpkg-deb`, `apt-get`, `dpkg-query`, `lpinfo`, `lpstat`, `ldd` available

## Vendor DEB acceptance

Use only a trusted official vendor Linux DEB. DEB maintainer scripts run as root through Debian package management, so unknown/untrusted packages are not acceptable test inputs.

1. Upload the DEB from **驱动管理**.
2. Confirm the reported chain reaches `CUPS_VALIDATED`.
3. Confirm the manifest under `/data/drivers/bundles/<bundle_id>/manifest.json` contains the original DEB source, package/version/architecture, PPDs, required filters/backends and validation state.
4. Confirm package state:

```bash
dpkg-query -W -f='${Status}\t${Version}\t${Architecture}\n' <package-name>
```

It must begin with `install ok installed` and architecture must be `amd64` or `all`.

5. Confirm the selected PPD is visible to CUPS:

```bash
lpinfo -m | grep -F '<validated-model-name>'
```

6. For each vendor filter/backend, verify executable architecture and dependencies:

```bash
file /usr/lib/cups/filter/<filter>
ldd /usr/lib/cups/filter/<filter>
```

There must be no `not found` libraries and no non-x86_64 ELF.

7. If apt succeeds but any later PPD/filter/backend/discoverability validation fails, all package-introduced driver models must remain in the failed bundle quarantine/denylist. They must not be returned by `_get_available_ppds()`, auto-selected, or explicitly bound until the failed asset is validated successfully or a provably current validated successor supersedes it under the current-owner and directional-supersession rules.

## PPD / archive acceptance

- `.ppd`, `.ppd.gz`, `.zip`, `.tar`, `.tar.gz`, `.tgz`, `.tar.bz2`, `.tbz2`, `.tar.xz`, `.txz` are accepted only after validation.
- `.rpm` and ordinary `.sh` are rejected.
- `install.sh`, `setup.sh` or other shell installers contained in archives are never executed.
- Existing CUPS filter/backend files with the same name but different bytes must cause `DRIVER_INSTALL_CONFLICT`; they must never be overwritten.
- Multiple DEBs inside one archive must be persisted as distinct source assets even when their basenames are identical. A container rebuild must be able to reconstruct the exact original DEB set.

## Binding gate

After `CUPS_VALIDATED`:

1. Open **打印机管理**.
2. Explicitly select the validated vendor PPD when automatic matching is not exact/explicitly compatible.
3. Add the printer.
4. Confirm the custom bundle reaches `BOUND`.
5. A queue name may be bound to exactly one driver bundle. Binding Queue1 to Bundle B must first remove Queue1 from every other bundle.
6. Deleting a CUPS queue must remove its bundle binding and any pending/physical verification proof.
7. Delete -> recreate -> rebind with the same queue name must resolve only to the new bundle; an old bundle must never receive the new queue's print proof.
8. An unvalidated/degraded/quarantined custom or package-owned driver must not be selectable/bindable.

## Real EasyPrinter print gate

Do not use **CUPS基础连接测试** as the final acceptance test.

Use **EasyPrinter真实打印测试** for the target queue. It generates `EasyPrinter_Driver_Verification.pdf` containing:

- Chinese text
- English text
- black text
- simple black geometry
- one A4 page

The file is submitted through the same `PrintEngine.execute_file_job()` path used by EasyPrinter managed printing.

Verification is deliberately two-stage:

1. `PrintEngine` must finish with CUPS terminal state `completed` for the currently bound `bundle_id + printer + cups_job_id`. This produces `PENDING_PHYSICAL_CONFIRMATION` only; it is **not** `PRINT_VERIFIED`.
2. The UI then requires an explicit user decision after inspecting the actual paper. Only “验证页打印正确” for the exact same `bundle_id + printer + cups_job_id` promotes the queue/bundle proof to `PRINT_VERIFIED`.
3. “验证页有问题”, a stale job id, a changed bundle binding, a deleted/recreated queue, or any non-completed CUPS result must remain `BOUND`/failed and must never produce `PRINT_VERIFIED`.

Physical acceptance requires checking the actual page: text must be legible, Chinese must render correctly, geometry must not be blank/corrupted, paper/orientation must be correct, and no extra/blank pages may appear.

## Persistence / rebuild gate

After a successful vendor-driver print:

1. Preserve `/data`.
2. Recreate the EasyPrinter container from the target image.
3. Start EasyPrinter.
4. Confirm the bundle is restored from `/data/drivers/bundles/<bundle_id>/`.
5. For DEB bundles, the original DEB set must be reinstalled only when the exact package/version is missing; an already installed exact version is revalidated without needless reinstall.
6. Any restore failure must set the bundle to `DEGRADED` rather than silently treating it as usable.
7. A container/image recreation invalidates previous physical print proof. Run **EasyPrinter真实打印测试** again, wait for `PENDING_PHYSICAL_CONFIRMATION`, inspect the physical page, and explicitly confirm it before requiring `PRINT_VERIFIED`.

## Release decision

The driver path is release-ready only when all applicable gates above pass on the target fnOS image and at least one real vendor DEB+filter printer has completed the two-stage real print and rebuild/reprint checks.

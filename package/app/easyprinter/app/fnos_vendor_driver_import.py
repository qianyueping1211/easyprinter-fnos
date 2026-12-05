"""Expose only CUPS-validated vendor PPDs to fnOS printer setup.

Validated bundle manifests are the source of truth. Legacy flat files are never
made bindable merely because they exist under /data/drivers.
"""
import os

_PATCHED = False


def _validated_custom_ppds():
    try:
        import driver_installer
        return driver_installer.validated_custom_drivers()
    except Exception:
        return {}


def _merge_unique(first, second):
    merged = []
    seen = set()
    for item in list(first or []) + list(second or []):
        if item and item not in seen:
            seen.add(item)
            merged.append(item)
    return merged


def _quarantine_filtered_custom_ppds():
    """Defense-in-depth: never expose a custom model/path while quarantine is active."""
    import driver_installer
    validated = dict(_validated_custom_ppds() or {})
    denied_models = set(driver_installer.quarantined_driver_models())
    denied_paths = {
        os.path.realpath(str(path))
        for path in driver_installer.quarantined_driver_paths() if path
    }
    visible = {}
    for model, item in validated.items():
        path = str((item or {}).get('path') or '')
        if model in denied_models:
            continue
        if path and os.path.realpath(path) in denied_paths:
            continue
        visible[model] = item
    return visible


def _filter_quarantined_models(items):
    import driver_installer
    denied = set(driver_installer.quarantined_driver_models())
    return [item for item in list(items or []) if item not in denied]


def _quarantine_bind_error(driver_name=None, ppd_file=None):
    import driver_installer
    if driver_name and driver_installer.is_driver_model_quarantined(driver_name):
        return '所选驱动来自未通过完整验证的 DEB，当前处于隔离状态，禁止绑定'
    if ppd_file and driver_installer.is_driver_path_quarantined(ppd_file):
        return '所选 PPD 来自未通过完整验证的 DEB，当前处于隔离状态，禁止绑定'
    return ''


def apply_vendor_driver_import_fix():
    global _PATCHED
    if _PATCHED:
        return

    import cups_manager
    import driver_installer
    from fnos_driver_install_hardening import apply_driver_install_hardening
    from fnos_driver_package_reset_hardening import apply_driver_package_reset_hardening
    from fnos_driver_restore_hardening import apply_driver_restore_hardening
    from fnos_driver_review_blockers import apply_driver_review_blockers
    from fnos_driver_multi_queue_verification_hardening import apply_multi_queue_verification_hardening
    from fnos_driver_review_p1_hardening import apply_driver_review_p1_hardening

    # runtime_entry invokes this before base_app.initialize(), so installation,
    # startup restore, review-blocker quarantine/binding semantics and
    # EasyPrinter-owned apt cancellation are all active before persistent
    # bundle recovery or user requests can run.
    apply_driver_install_hardening()
    apply_driver_restore_hardening()
    apply_driver_package_reset_hardening()
    apply_driver_review_blockers(cups_manager)
    apply_multi_queue_verification_hardening()
    # Must be last among driver lifecycle patches: it wraps the already-hardened
    # file/DEB restore functions and replaces quarantine reads plus validated
    # custom-driver exposure with current-owner-aware semantics.
    apply_driver_review_p1_hardening()

    original_get_ppd_drivers = cups_manager.CupsManager.get_ppd_drivers
    original_get_driver_plan = cups_manager.CupsManager.get_driver_plan
    original_add_printer = cups_manager.CupsManager.add_printer

    def get_ppd_drivers_fixed(self):
        custom = list(_quarantine_filtered_custom_ppds().keys())
        base = _filter_quarantined_models(original_get_ppd_drivers(self))
        return _merge_unique(custom, base)

    def get_driver_plan_fixed(self, make_model='', device_uri=''):
        custom = list(_quarantine_filtered_custom_ppds().keys())
        try:
            base = _filter_quarantined_models(self._get_available_ppds() or [])
            candidates = _merge_unique(custom, base)
            return cups_manager.driver_candidates(make_model, device_uri, candidates)
        except Exception:
            plan = original_get_driver_plan(self, make_model, device_uri)
            denied = set(driver_installer.quarantined_driver_models())
            filtered = [item for item in list((plan or {}).get('candidates') or [])
                        if item.get('driver') not in denied]
            if isinstance(plan, dict):
                plan = dict(plan)
                plan['candidates'] = filtered
                first = filtered[0] if filtered else {}
                plan['safe_auto_add'] = bool(
                    first and float(first.get('confidence') or 0) >= 0.80
                    and not first.get('manual_only'))
                if not filtered:
                    plan['warning'] = '可用候选均处于失败驱动隔离状态，请修复/重新导入驱动。'
            return plan

    def add_printer_fixed(self, name, device_uri, ppd_file=None, driver_name=None,
                          location='', description=''):
        validated = _quarantine_filtered_custom_ppds()
        selected = validated.get(driver_name or '') if driver_name else None

        quarantine_error = _quarantine_bind_error(driver_name, ppd_file)
        if quarantine_error:
            return False, quarantine_error

        if driver_name and str(driver_name).startswith('vendor-custom/'):
            if not selected:
                return False, '所选厂商自定义驱动尚未通过 CUPS 验证，请重新导入并验证'
        if selected and not ppd_file:
            path = selected.get('path') or ''
            if not path or not os.path.isfile(path):
                return False, '已验证厂商驱动文件不存在，请在驱动管理中执行恢复/重新导入'
            ok, message = original_add_printer(
                self, name, device_uri,
                ppd_file=path,
                driver_name=None,
                location=location,
                description=description,
            )
            if ok:
                driver_installer.mark_bundle_bound(
                    selected.get('bundle_id', ''), name, driver_name=driver_name)
            return ok, message

        if ppd_file:
            real = os.path.realpath(str(ppd_file))
            custom_root = os.path.realpath('/data/drivers')
            try:
                under_custom = os.path.commonpath([custom_root, real]) == custom_root
            except ValueError:
                under_custom = False
            if under_custom:
                match = next((item for item in validated.values()
                              if os.path.realpath(item.get('path') or '') == real), None)
                if not match:
                    return False, '未验证的自定义 PPD 禁止绑定'
                ok, message = original_add_printer(
                    self, name, device_uri,
                    ppd_file=real,
                    driver_name=None,
                    location=location,
                    description=description,
                )
                if ok:
                    driver_installer.mark_bundle_bound(
                        match.get('bundle_id', ''), name,
                        driver_name=driver_name or os.path.basename(real))
                return ok, message

        return original_add_printer(
            self, name, device_uri,
            ppd_file=ppd_file,
            driver_name=driver_name,
            location=location,
            description=description,
        )

    cups_manager.CupsManager.get_ppd_drivers = get_ppd_drivers_fixed
    cups_manager.CupsManager.get_driver_plan = get_driver_plan_fixed
    cups_manager.CupsManager.add_printer = add_printer_fixed
    try:
        import app as base_app
        from fnos_driver_reliability import apply_driver_reliability
        apply_driver_reliability(base_app.app, base_app)
    except Exception:
        import logging
        logging.getLogger(__name__).exception('Unable to attach driver reliability HTTP integration')
    _PATCHED = True

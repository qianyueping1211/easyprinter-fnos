import json
import os
import sys
import time

from hotfix_bootstrap import CURRENT_DIR, apply_persistent_hotfix

# `/app` is image-owned and is recreated by a container restart. Restore the
# verified persistent overlay before importing any application modules. A
# corrupt overlay must never brick the appliance: quarantine it and continue on
# the known-good Docker image.
try:
    apply_persistent_hotfix()
except Exception as exc:
    try:
        quarantine = CURRENT_DIR + '.invalid-' + time.strftime('%Y%m%d-%H%M%S')
        if os.path.isdir(CURRENT_DIR):
            os.replace(CURRENT_DIR, quarantine)
        error_path = os.path.join(os.environ.get('DATA_DIR', '/data'), 'update', 'hotfix-bootstrap-error.json')
        os.makedirs(os.path.dirname(error_path), exist_ok=True)
        with open(error_path, 'w', encoding='utf-8') as handle:
            json.dump({'error': str(exc)[:500], 'quarantine': quarantine,
                       'time': time.strftime('%Y-%m-%d %H:%M:%S')}, handle, ensure_ascii=False, indent=2)
    except Exception:
        pass
    print('[EasyPrinter] hotfix overlay rejected; starting Docker base image: {}'.format(exc), file=sys.stderr)

import threading
from flask import request

import cloud_account_app as account_app
import fnos_update_manager as update_module
from fnos_account_lifecycle import apply_account_lifecycle_hardening
from fnos_binding_repair import apply_binding_repair
from fnos_cloud_status_reliability import apply_cloud_status_reliability
from fnos_cloud_update_policy import apply_cloud_update_policy
from fnos_customer_experience import apply_customer_experience
from fnos_hplip_uri_hardening import apply_hplip_uri_hardening
from fnos_launch_security import apply_security_hardening
from fnos_local_ui_fixes import apply_local_ui_fixes
from fnos_photo_orientation import apply_photo_auto_orientation
from fnos_print_diagnostics import register_print_diagnostics_routes
from fnos_printer_observability import apply_printer_observability
from fnos_production_polish import apply_production_polish
from fnos_runtime_fixes import apply_patches
from fnos_startup_reliability import apply_startup_reliability, fast_initialize, health_gate_status
from fnos_update_ui_enhancement import apply_update_ui_enhancement
from fnos_user_guidance import apply_user_guidance
from fnos_vendor_driver_import import apply_vendor_driver_import_fix
from fnos_version_runtime import apply_runtime_version
from fnos_virtual_client_admin_ui import apply_virtual_client_admin_ui
from fnos_virtual_client_mdns import attach_virtual_client_mdns
from print_submission_hardening import apply_print_submission_hardening
from retention_runtime import start_retention_worker
from specialty_runtime_compat import apply_specialty_compat
from virtual_client_hardening import apply_virtual_client_hardening
from virtual_client_idempotency import apply_virtual_client_history_idempotency
from virtual_client_join_guard import apply_virtual_client_join_guard
from virtual_client_print_policy import apply_virtual_client_print_policy
from virtual_client_service import register_virtual_client_service

apply_patches()
apply_vendor_driver_import_fix()
# The specialty compatibility layer is the single authority for already-
# processed upstream results.  It requires the explicit provider metadata
# before bypassing local enhancement, so do not stack a looser bypass on top.
apply_specialty_compat()
apply_photo_auto_orientation()
apply_cloud_status_reliability()
apply_printer_observability()
apply_runtime_version(account_app.base_app, account_app.account_session)
apply_binding_repair(account_app.account_session, account_app.base_app)
apply_account_lifecycle_hardening(account_app.account_session, account_app.base_app, account_app.app)
apply_security_hardening(account_app.app)
register_print_diagnostics_routes(account_app.app, account_app.base_app)
apply_cloud_update_policy(update_module)
update_module.register_fnos_update_routes(account_app.app, account_app.base_app)
apply_production_polish(account_app.app, account_app.base_app)
apply_update_ui_enhancement(account_app.app, update_module)
apply_customer_experience(account_app.app, account_app.base_app)
apply_hplip_uri_hardening(account_app.base_app)
apply_local_ui_fixes(account_app.app, account_app.base_app)
apply_user_guidance(account_app.app, account_app.base_app)
apply_print_submission_hardening(account_app.base_app)
apply_virtual_client_print_policy(account_app.base_app)
virtual_client_service = register_virtual_client_service(
    account_app.app, account_app.base_app, account_app.account_session)
virtual_client_mdns = attach_virtual_client_mdns(virtual_client_service)
apply_virtual_client_join_guard(virtual_client_service)
apply_virtual_client_admin_ui(account_app.app, virtual_client_service)
apply_virtual_client_hardening(virtual_client_service, account_app.base_app)
apply_virtual_client_history_idempotency(virtual_client_service)
apply_startup_reliability(account_app.app, account_app.base_app)


@account_app.app.after_request
def fnos_full_health_gate(response):
    # Web UI is intentionally available before CUPS, but deployment/update
    # health must keep its historical meaning: HTTP 200 means the print stack
    # is actually ready, not merely that Waitress is listening on port 6310.
    if request.path == '/api/health':
        response.status_code = health_gate_status(
            account_app.base_app, response.status_code
        )
    return response


if __name__ == '__main__':
    if os.environ.get('EASYPRINTER_FAST_BOOT', '').strip().lower() in ('1', 'true', 'yes', 'on'):
        fast_initialize(account_app.base_app)
    else:
        account_app.base_app.initialize()
    virtual_client_service.start()
    # Keep the existing Avahi static-service publication for compatibility, and
    # add a narrow native responder dedicated to Virtual Client discovery.  It
    # does not touch CUPS/AirPrint or any print submission path.
    virtual_client_mdns.start()
    start_retention_worker()
    threading.Thread(
        target=account_app.account_session.startup_reconcile,
        name='fnos-account-binding-reconcile',
        daemon=True,
    ).start()
    from waitress import serve
    serve(account_app.app,
          host=account_app.base_app.config.HOST,
          port=account_app.base_app.config.WEB_PORT,
          threads=8)

"""Keep bundle-level PRINT_VERIFIED honest when one bundle serves multiple queues."""
import driver_bundle
import driver_installer
import fnos_driver_review_blockers as review

_PATCHED = False
_ORIGINAL_CONFIRM = None


def recompute_bundle_verification_state(manifest):
    state = str(manifest.get('validation_state') or '')
    if state not in ('CUPS_VALIDATED', 'BOUND', 'PRINT_VERIFIED'):
        return manifest
    bindings = [
        item for item in (manifest.get('bound_printers') or [])
        if isinstance(item, dict) and item.get('printer_name')
    ]
    proofs = manifest.get('print_verifications') or {}
    bound_names = [item['printer_name'] for item in bindings]
    all_passed = bool(bound_names) and all(
        isinstance(proofs.get(name), dict)
        and proofs[name].get('status') == 'passed'
        for name in bound_names
    )
    any_pending = any(
        isinstance(proofs.get(name), dict)
        and proofs[name].get('status') == 'pending_physical_confirmation'
        for name in bound_names
    )
    any_failed = any(
        isinstance(proofs.get(name), dict)
        and proofs[name].get('status') == 'failed'
        for name in bound_names
    )
    if all_passed:
        manifest['validation_state'] = 'PRINT_VERIFIED'
        manifest['print_verification'] = 'passed'
    elif bindings:
        manifest['validation_state'] = 'BOUND'
        manifest['print_verification'] = (
            'pending_physical_confirmation' if any_pending
            else 'failed' if any_failed
            else 'partial' if any(
                isinstance(proofs.get(name), dict)
                and proofs[name].get('status') == 'passed'
                for name in bound_names
            )
            else 'not_run'
        )
    else:
        manifest['validation_state'] = 'CUPS_VALIDATED'
        manifest['print_verification'] = 'not_run'
    return manifest


def confirm_physical_verification_all_queues(printer_name, bundle_id, cups_job_id, correct, details=None):
    manifest = _ORIGINAL_CONFIRM(
        printer_name, bundle_id, cups_job_id, correct, details=details)
    # The original function performs the strict bundle/printer/job tuple check
    # and records this queue's physical proof. Recompute bundle-level state so a
    # single queue can never promote a multi-queue bundle prematurely.
    recompute_bundle_verification_state(manifest)
    driver_bundle.write_manifest(manifest)
    return manifest


def apply_multi_queue_verification_hardening():
    global _PATCHED, _ORIGINAL_CONFIRM
    if _PATCHED:
        return
    _ORIGINAL_CONFIRM = review.confirm_physical_verification
    review._recompute_state = recompute_bundle_verification_state
    review.confirm_physical_verification = confirm_physical_verification_all_queues
    driver_installer.confirm_physical_verification = confirm_physical_verification_all_queues
    _PATCHED = True

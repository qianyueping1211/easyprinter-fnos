"""Narrow HPLIP URI hardening layered after customer printer setup patches."""
import re
import types

_APPLIED = False


def has_malformed_percent_escape(value):
    return bool(re.search(r'%(?![0-9A-Fa-f]{2})', str(value or '')))


def apply_hplip_uri_hardening(base_app):
    """Reject malformed percent escapes without changing non-HPLIP validation."""
    global _APPLIED
    if _APPLIED:
        return
    _APPLIED = True
    cups = base_app.cups_mgr
    previous = cups.validate_device_uri

    def validate(self, uri):
        raw = str(uri or '')
        if raw.lower().startswith('hp:/usb/') and has_malformed_percent_escape(raw):
            return False
        return previous(raw)

    cups.validate_device_uri = types.MethodType(validate, cups)

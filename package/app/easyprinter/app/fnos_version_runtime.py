import os


def apply_runtime_version(base_app, account_session=None):
    """Use the package/image version as the canonical fnOS runtime version.

    Older fnOS sources carried 1.6.9 literals in several Python modules.  Keep
    them backward compatible but override the live module globals/session user
    agents from EASYPRINTER_VERSION so Docker/package releases have one source
    of truth without rewriting large legacy modules.
    """
    # Official images must set EASYPRINTER_VERSION at build time.  Do not show
    # a historical literal when a malformed custom image omits it.
    version = str(os.environ.get('EASYPRINTER_VERSION', '') or '').strip() or 'unknown'
    try:
        base_app.app.jinja_env.globals['APP_VERSION'] = version
    except Exception:
        pass
    try:
        import cloud_client
        cloud_client.APP_VERSION = version
        base_app.cloud_client._session.headers.update({'User-Agent': 'EasyPrinter-fnOS/' + version})
    except Exception:
        pass
    try:
        if account_session is not None:
            account_session._session.headers.update({'User-Agent': 'EasyPrinter-fnOS/' + version})
    except Exception:
        pass
    return version

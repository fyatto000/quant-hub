"""Quant Hub backend."""
import os
from pathlib import Path


def _configure_windows_curl():
    # Some Windows curl builds cannot open non-ASCII CA filenames (curl 77).
    # Keep the exact trust bundle, and only adjust curl's default for this process.
    if os.name != "nt" or any(os.environ.get(k) for k in
                             ("SSL_CERT_FILE", "CURL_CA_BUNDLE", "REQUESTS_CA_BUNDLE")):
        return
    root = Path(__file__).resolve().parent.parent
    if str(root).isascii() or Path.cwd().resolve() != root:
        return
    try:
        import certifi
        from curl_cffi import curl
        bundle = Path(certifi.where()).resolve()
        relative = bundle.relative_to(root)
        if (str(relative).isascii() and relative.samefile(bundle)
                and Path(curl.DEFAULT_CACERT).samefile(bundle)):
            curl.DEFAULT_CACERT = str(relative)
    except (ImportError, AttributeError, OSError, ValueError):
        return


_configure_windows_curl()

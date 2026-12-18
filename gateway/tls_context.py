"""TLS client context with an explicit minimum protocol version."""

from __future__ import annotations

import ssl


def tls_context(cafile: str | None = None) -> ssl.SSLContext:
    """Default verifying client context, floor TLS 1.2.

    Hostname checking and CERT_REQUIRED stay on (the defaults).
    """
    ctx = ssl.create_default_context(cafile=cafile)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    return ctx

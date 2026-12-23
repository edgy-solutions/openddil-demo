"""The sign-in check that a person's token carries the same identity the
upstream provider vouched for. Pure: no I/O, no logging."""
from __future__ import annotations

_ABSENT = object()


def link_mismatch(claims: dict) -> dict | None:
    """None when the sign-in may go on; otherwise the extra fields for the
    refusal's decision record.

    `upstream_sub` absent or JSON null: no check (a person signing in at
    their home tier has no such claim). A string equal to `sub`, compared
    exactly: fine. Anything else (different string, empty string, or a value
    that is not a string) is a mismatch. A non-string value is reported by
    type name only, never by value."""
    up = claims.get("upstream_sub", _ABSENT)
    if up is _ABSENT or up is None:
        return None
    sub = claims.get("sub")
    if isinstance(up, str):
        if up == sub:
            return None
        return {"token_sub": sub, "upstream_sub": up}
    return {"token_sub": sub, "upstream_sub_type": type(up).__name__}

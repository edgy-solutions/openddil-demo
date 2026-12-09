"""canonical.py -- RFC 8785 (JSON Canonicalization Scheme), stdlib only.

`canonical_bytes(value)` is the UTF-8 encoding of the canonical form of a
decoded JSON value: no whitespace, object members sorted by the UTF-16 code
units of their names, strings escaped per RFC 8785 section 3.2.2.2, and
numbers written by the ECMAScript Number-to-String rules (RFC 8785 section
3.2.2.3). `sha256_hex(value)` is the SHA-256 of those bytes.

The hand-off hashes every record and every manifest through this module, so a
far side can recompute a digest from the bytes it received without trusting
our JSON writer.

Integers are written as integers. A finite float is written with the shortest
digits that round-trip (what `repr` gives), laid out in the ECMAScript form.
NaN and the infinities have no JSON form and raise `ValueError`.
"""
from __future__ import annotations

import hashlib
import math
from decimal import Decimal
from typing import Any

_SHORT_ESCAPES = {
    0x08: "\\b", 0x09: "\\t", 0x0A: "\\n", 0x0C: "\\f", 0x0D: "\\r",
    0x22: '\\"', 0x5C: "\\\\",
}


def _string(value: str) -> str:
    out = ['"']
    for ch in value:
        code = ord(ch)
        short = _SHORT_ESCAPES.get(code)
        if short is not None:
            out.append(short)
        elif code < 0x20:
            out.append("\\u%04x" % code)
        else:
            out.append(ch)
    out.append('"')
    return "".join(out)


def _number(value: float) -> str:
    if not math.isfinite(value):
        raise ValueError("NaN and Infinity have no canonical JSON form")
    if value == 0:
        return "0"  # also -0
    sign = "-" if value < 0 else ""
    # repr() is the shortest round-trip decimal; take its digits and exponent.
    sign_, digit_tuple, exp = Decimal(repr(abs(value))).as_tuple()
    digits = "".join(map(str, digit_tuple)).rstrip("0") or "0"
    # Trailing zeros dropped from the digits move into the exponent.
    stripped = len(digit_tuple) - len(digits)
    k = len(digits)
    n = k + exp + stripped  # the value is 0.<digits> * 10**n
    if k <= n <= 21:
        body = digits + "0" * (n - k)
    elif 0 < n <= 21:
        body = digits[:n] + "." + digits[n:]
    elif -6 < n <= 0:
        body = "0." + "0" * (-n) + digits
    else:
        e = n - 1
        mantissa = digits[0] + ("." + digits[1:] if k > 1 else "")
        body = mantissa + "e" + ("+" if e >= 0 else "-") + str(abs(e))
    return sign + body


def _encode(value: Any, out: list[str]) -> None:
    if value is None:
        out.append("null")
    elif value is True:
        out.append("true")
    elif value is False:
        out.append("false")
    elif isinstance(value, int):
        out.append(str(value))
    elif isinstance(value, float):
        out.append(_number(value))
    elif isinstance(value, str):
        out.append(_string(value))
    elif isinstance(value, (list, tuple)):
        out.append("[")
        for i, item in enumerate(value):
            if i:
                out.append(",")
            _encode(item, out)
        out.append("]")
    elif isinstance(value, dict):
        out.append("{")
        for name in value:
            if not isinstance(name, str):
                raise TypeError(f"object member names must be strings, got {type(name).__name__}")
        # UTF-16 big-endian bytes compare exactly as UTF-16 code units do.
        for i, name in enumerate(sorted(value, key=lambda k: k.encode("utf-16-be", "surrogatepass"))):
            if i:
                out.append(",")
            out.append(_string(name))
            out.append(":")
            _encode(value[name], out)
        out.append("}")
    else:
        raise TypeError(f"not a JSON value: {type(value).__name__}")


def canonical_bytes(value: Any) -> bytes:
    out: list[str] = []
    _encode(value, out)
    return "".join(out).encode("utf-8")


def sha256_hex(value: Any) -> str:
    return hashlib.sha256(canonical_bytes(value)).hexdigest()

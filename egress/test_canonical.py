"""Tests for egress/canonical.py (RFC 8785). Stdlib only; no broker, no database."""
from __future__ import annotations

import hashlib
import math
import struct
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from canonical import canonical_bytes, sha256_hex  # noqa: E402

BS = chr(92)  # a backslash, spelled so no layer of quoting can eat it
EURO, EACUTE, FULLWIDTH_TILDE, DALET = chr(0x20AC), chr(0xE9), chr(0xFF5E), chr(0xFB33)
OUML, EMOJI = chr(0xF6), chr(0x1F600)


def _double(bits: int) -> float:
    return struct.unpack(">d", struct.pack(">Q", bits))[0]


# RFC 8785 Appendix B (IEEE 754 double -> canonical text), the rows cited from the RFC.
APPENDIX_B = [
    (0x0000000000000000, "0"),
    (0x8000000000000000, "0"),
    (0x0000000000000001, "5e-324"),
    (0x8000000000000001, "-5e-324"),
    (0x7FEFFFFFFFFFFFFF, "1.7976931348623157e+308"),
    (0xFFEFFFFFFFFFFFFF, "-1.7976931348623157e+308"),
    (0x4340000000000000, "9007199254740992"),
    (0xC340000000000000, "-9007199254740992"),
    (0x4430000000000000, "295147905179352830000"),
    (0x44B52D02C7E14AF5, "9.999999999999997e+22"),
    (0x44B52D02C7E14AF6, "1e+23"),
    (0x44B52D02C7E14AF7, "1.0000000000000001e+23"),
    (0x444B1AE4D6E2EF50, "1e+21"),
    (0x444B1AE4D6E2EF51, "1.0000000000000001e+21"),
    (0x3EB0C6F7A0B5ED8D, "0.000001"),
    (0x3EB0C6F7A0B5ED8C, "9.999999999999997e-7"),
]


@pytest.mark.parametrize("bits,text", APPENDIX_B)
def test_appendix_b_number_rows(bits, text):
    assert canonical_bytes(_double(bits)).decode() == text


def test_integers_are_written_as_integers_and_integral_floats_lose_the_point():
    assert canonical_bytes(0) == b"0"
    assert canonical_bytes(-17) == b"-17"
    assert canonical_bytes(10**15) == b"1000000000000000"
    assert canonical_bytes(1.0) == b"1"
    assert canonical_bytes(100.0) == b"100"
    assert canonical_bytes(1.5) == b"1.5"
    assert canonical_bytes(0.1) == b"0.1"


@pytest.mark.parametrize("bad", [math.nan, math.inf, -math.inf])
def test_nan_and_infinity_raise(bad):
    with pytest.raises(ValueError):
        canonical_bytes(bad)


def test_literals_and_booleans_are_not_numbers():
    assert canonical_bytes([True, False, None, 1]) == b"[true,false,null,1]"


def test_keys_sort_by_utf16_code_units_not_code_points():
    # U+FF5E sorts below U+1F600 by code point but above it by UTF-16 code
    # unit (the emoji is the surrogate pair D83D DE00).
    value = {FULLWIDTH_TILDE: 1, EMOJI: 2, "b": 3, "a": 4, EACUTE: 5}
    expected = '{"a":4,"b":3,"%s":5,"%s":2,"%s":1}' % (EACUTE, EMOJI, FULLWIDTH_TILDE)
    assert canonical_bytes(value).decode("utf-8") == expected


def test_rfc_8785_section_3_2_3_sorting_example():
    keys = [EURO, "\r", DALET, "1", EMOJI, "\x80", OUML]
    value = {k: keys.index(k) for k in keys}
    order = ["\r", "1", "\x80", OUML, EURO, EMOJI, DALET]
    name = lambda k: BS + "r" if k == "\r" else k  # noqa: E731
    expected = "{" + ",".join('"%s":%d' % (name(k), keys.index(k)) for k in order) + "}"
    assert canonical_bytes(value).decode("utf-8") == expected


def test_control_characters_and_quotes_are_escaped_as_the_rfc_says():
    assert canonical_bytes("\b\t\n\f\r").decode() == '"' + BS + "b" + BS + "t" + BS + "n" + BS + "f" + BS + 'r"'
    assert canonical_bytes('"' + BS).decode() == '"' + BS + '"' + BS + BS + '"'
    assert canonical_bytes("\x00\x01\x1f").decode() == '"' + BS + "u0000" + BS + "u0001" + BS + 'u001f"'
    # DEL, '/', and non-ASCII are written as themselves.
    assert canonical_bytes("\x7f/" + EACUTE) == ('"\x7f/' + EACUTE + '"').encode("utf-8")


def test_nested_arrays_and_objects_have_no_whitespace_and_sorted_members():
    value = {"b": [3, {"z": 1, "a": [None, {}]}, []], "a": {"y": "x", "x": 1.25}}
    assert canonical_bytes(value) == b'{"a":{"x":1.25,"y":"x"},"b":[3,{"a":[null,{}],"z":1},[]]}'


def test_rfc_8785_section_3_2_4_example():
    text = EURO + "$" + chr(0x0F) + chr(10) + "A'B" + '"' + BS + BS + '"/'
    value = {
        "numbers": [333333333.33333329, 1e30, 4.50, 2e-3, 0.000000000000000000000000001],
        "string": text,
        "literals": [None, True, False],
    }
    escaped = EURO + "$" + BS + "u000f" + BS + "n" + "A'B" + BS + '"' + BS + BS + BS + BS + BS + '"/'
    expected = (
        '{"literals":[null,true,false],"numbers":[333333333.3333333,1e+30,4.5,0.002,1e-27],'
        '"string":"' + escaped + '"}')
    assert canonical_bytes(value).decode("utf-8") == expected


def test_sha256_hex_is_the_digest_of_the_canonical_bytes():
    value = {"b": 1, "a": [1, 2]}
    assert sha256_hex(value) == hashlib.sha256(b'{"a":[1,2],"b":1}').hexdigest()
    assert sha256_hex({"a": [1, 2], "b": 1}) == sha256_hex(value)


def test_a_non_json_value_raises():
    with pytest.raises(TypeError):
        canonical_bytes({"a": object()})
    with pytest.raises(TypeError):
        canonical_bytes({1: "x"})

"""The record: a 32-byte header, then filler up to the record's size."""
import os
import struct

MAGIC = b"ET"
VERSION = 1
TYPE_CODES = {"A": 1, "B": 2, "C": 3, "D": 4, "H": 5}  # H is the link heartbeat
TYPE_NAMES = {v: k for k, v in TYPE_CODES.items()}
# magic, version, type, source index, sequence, send time ns, 8 reserved bytes
HEADER = struct.Struct(">2sBBIQQ8x")
HEADER_SIZE = HEADER.size
assert HEADER_SIZE == 32

_TEXT = b'{"id":"asset-00042","temp_c":21.37,"state":"nominal","seq":1234567,"ok":true,"tags":["a","b","c"]}'


class Filler:
    """A pool built once and reused by slicing. kind is "random" or "text"."""

    def __init__(self, kind="random", max_size=1 << 16):
        n = max(1 << 20, max_size * 4)
        if kind == "random":
            self.pool = os.urandom(n)
        elif kind == "text":
            self.pool = (_TEXT * (n // len(_TEXT) + 1))[:n]
        else:
            raise ValueError(f"filler must be random or text, not {kind!r}")
        self.n = n
        self.off = 0

    def take(self, size):
        if size <= 0:
            return b""
        if self.off + size > self.n:
            self.off = 0
        b = self.pool[self.off:self.off + size]
        self.off += 4099  # step so successive records differ
        return b


def key(type_label, index):
    return f"{type_label}-{index:05d}".encode()


def encode(type_label, index, seq, send_ns, size, filler):
    """A value of exactly size bytes."""
    if size < HEADER_SIZE:
        raise ValueError(f"size {size} is below the {HEADER_SIZE}-byte header")
    return HEADER.pack(MAGIC, VERSION, TYPE_CODES[type_label], index, seq, send_ns) + filler.take(size - HEADER_SIZE)


def decode(value):
    magic, version, tcode, index, seq, send_ns = HEADER.unpack_from(value)
    if magic != MAGIC:
        raise ValueError("bad magic")
    return {"version": version, "type": TYPE_NAMES[tcode], "index": index, "seq": seq, "send_ns": send_ns}

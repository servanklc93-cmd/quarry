"""Byte-level pieces of the index format: varints, packed integer blocks and the
one-byte document length."""

import sys
from array import array

BLOCK = 128  # postings per block

_TYPES = (None, "B", "H", "I")  # width code -> array type
_SIZES = (0, 1, 2, 4)
_SWAP = sys.byteorder == "big"


class CorruptIndex(Exception):
    pass


def put_varint(out, n):
    while n > 127:
        out.append(n & 127 | 128)
        n >>= 7
    out.append(n)


def get_varint(buf, at):
    n = shift = 0
    while True:
        b = buf[at]
        at += 1
        n |= (b & 127) << shift
        if b < 128:
            return n, at
        shift += 7
        if shift > 63:
            raise CorruptIndex("varint too long")


def pack(values):
    """(width code, bytes). Every value takes the same 0, 1, 2 or 4 bytes: a little
    larger than bit packing, but array() unpacks it without a Python loop."""
    top = max(values, default=0)
    code = 0 if top == 0 else 1 if top < 1 << 8 else 2 if top < 1 << 16 else 3
    if code == 0:
        return 0, b""
    a = array(_TYPES[code], values)
    if _SWAP:
        a.byteswap()
    return code, a.tobytes()


def unpack(buf, at, code, count):
    """(values, offset after them)"""
    if code == 0:
        return [0] * count, at
    end = at + count * _SIZES[code]
    a = array(_TYPES[code])
    data = buf[at:end]
    if len(data) != end - at:
        raise CorruptIndex("block runs past the end of the file")
    a.frombytes(data)
    if _SWAP:
        a.byteswap()
    return a, end


# Document lengths are kept in one byte, the way Lucene does it: exact up to 40,
# then with four significant bits. Scoring can then look the length part up in a
# table of 256 entries, and scores match Lucene's and Tantivy's.

def _byte4_to_int(b):
    if b < 24:
        return b
    b -= 24
    bits, shift = b & 7, (b >> 3) - 1
    return 24 + (bits if shift < 0 else (bits | 8) << shift)


LENGTHS = [_byte4_to_int(b) for b in range(256)]


def length_to_byte(n):
    """The largest b with LENGTHS[b] <= n."""
    if n < 24:
        return n
    n -= 24
    if n < 8:
        return 24 + n
    shift = n.bit_length() - 4
    return min(24 + ((shift + 1) << 3 | (n >> shift) & 7), 255)

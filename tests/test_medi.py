"""Tests for media (`medi`) conversion."""

import pathlib
import struct
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from src.convert import tags  # noqa: E402
from src.convert.tags import medi  # noqa: E402

NONE = b"\xff" * 4


def body(groups, local, extra=b""):
    """A TFL media body laid out like the stock ``wate``: flags, collection,
    16 projectile-group slots, tint, local group, waves."""
    slots = b"".join(groups) + NONE * (16 - len(groups))
    head = struct.pack(">L4s", 0, b"wate") + struct.pack(">HH", 2, 7) + NONE * 3
    out = bytearray(head + slots)
    out += bytes(0x58 - len(out))
    out += struct.pack(">h", 192) + bytes(8) + struct.pack(">h", 0) + local
    out += struct.pack(">6h", 32, 32, 32, 512, 512, 512)
    out += bytes(256 - len(out))
    return bytes(out) + extra


class TestMedia(unittest.TestCase):
    def test_registered(self):
        self.assertIs(medi, tags.converter_for(b"medi"))

    def test_zero_local_group_becomes_none(self):
        converted, warnings = medi.convert(body([b"wass", b"wasm"], bytes(4)))
        self.assertEqual([], warnings)
        self.assertEqual(NONE, converted[0x64:0x68])

    def test_zero_group_slots_become_none_and_named_ones_are_kept(self):
        converted, _ = medi.convert(body([b"wass", bytes(4), b"wasl"], b"labu"))
        groups = [converted[0x18 + 4 * k : 0x1C + 4 * k] for k in range(3)]
        self.assertEqual([b"wass", NONE, b"wasl"], groups)
        self.assertEqual(b"labu", converted[0x64:0x68])

    def test_everything_else_is_kept(self):
        source = body([b"wass"], bytes(4))
        converted, _ = medi.convert(source)
        self.assertEqual(source[:0x18], converted[:0x18])
        self.assertEqual(source[0x58:0x64], converted[0x58:0x64])
        self.assertEqual(source[0x68:], converted[0x68:])

    def test_a_zero_tail_is_dropped(self):
        converted, warnings = medi.convert(body([b"wass"], bytes(4), bytes(16)))
        self.assertEqual(256, len(converted))
        self.assertEqual([], warnings)

    def test_a_tail_that_is_not_zero_is_kept_and_reported(self):
        converted, warnings = medi.convert(body([b"wass"], bytes(4), b"\x01" + bytes(15)))
        self.assertEqual(272, len(converted))
        self.assertTrue(warnings)

    def test_a_short_body_is_left_alone(self):
        converted, warnings = medi.convert(bytes(100))
        self.assertEqual(bytes(100), converted)
        self.assertTrue(warnings)


if __name__ == "__main__":
    unittest.main()

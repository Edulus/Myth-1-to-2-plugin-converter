"""Tests for object (`obje`) conversion and the per-monster objects."""

import pathlib
import struct
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from src import mons, reader  # noqa: E402
from src.convert import plugin as convert_plugin  # noqa: E402
from src.convert.tags import obje  # noqa: E402

from . import fixtures  # noqa: E402
from .test_mons import _tfl_mons_body  # noqa: E402


def unpack(body):
    flags, gravity, elasticity, terminal, vit, vit_d, scale, scale_d = struct.unpack_from(">8h", body)
    effects = struct.unpack_from(">9h", body, 16)
    return flags, (gravity, elasticity, terminal), (vit, vit_d), (scale, scale_d), effects


class TestObjectConversion(unittest.TestCase):
    def test_physics_kept_and_scale_never_zero(self):
        """A TFL object read as Myth II's has scale 0 -- in-engine, every unit
        and tree was invisible."""
        converted, warnings = obje.convert(struct.pack(">hhh", -2, 0x80, 0) + bytes(10))
        self.assertEqual(64, len(converted))
        self.assertEqual([], warnings)
        flags, physics, vitality, scale, effects = unpack(converted)
        self.assertEqual((-2, 0x80, 0), physics)
        self.assertEqual((0x100, 0), scale)
        self.assertEqual((0x100, 0), vitality)
        self.assertEqual((0x100,) * 9, effects)

    def test_a_body_of_another_size_is_left_alone(self):
        converted, warnings = obje.convert(bytes(64))
        self.assertEqual(bytes(64), converted)
        self.assertTrue(warnings)


class TestMonsterObjects(unittest.TestCase):
    def convert(self, **mons_fields):
        tags = [(b"warrior", b"mons", b"warr", _tfl_mons_body(**mons_fields))]
        tfl = reader.read_bytes(fixtures.build_tfl_mono(tags))
        return convert_plugin.convert_container(tfl)

    def test_each_monster_gets_its_own_object_with_its_tfl_values(self):
        effects = struct.pack(">7h", 256, 256, 128, 256, 256, 288, 256) + bytes(10)
        sb, report = self.convert(
            maximum_vitality=1408,
            object_scale_lower_bound=239,
            object_scale_delta=18,
            effect_modifiers=effects,
        )
        warrior = next(t for t in sb.tags if t.tag_type == b"mons")
        object_tag = mons.SBMonsHeader.unpack(warrior.body).object_tag
        objects = {t.tag_id: t.body for t in sb.tags if t.tag_type == b"obje"}
        self.assertIn(object_tag, objects)

        flags, _physics, vitality, scale, carried = unpack(objects[object_tag])
        self.assertEqual(3, flags)
        self.assertEqual((1408, 0), vitality)
        self.assertEqual(obje.monster_scale(239, 18), scale)
        self.assertEqual((256, 256, 128, 256, 256, 288, 256, 256, 256), carried)

    def test_scale_matches_bungies_for_the_tfl_sprites_myth_ii_ships(self):
        """Myth II's stock tags carry these TFL collections with the same
        pixels; Bungie's object scales for them, against TFL's monster scales.
        Copied verbatim, converted units were drawn about a third too large."""
        bungie = {  # unit: (TFL lower bound, delta) -> Myth II's
            "thrall": ((239, 33), (174, 3)),
            "dwarf": ((239, 30), (174, 2)),
            "ghol": ((239, 30), (174, 2)),
            "spider": ((204, 26), (151, 3)),
            "balor": ((304, 0), (225, 0)),
        }
        for unit, (tfl, sb) in bungie.items():
            with self.subTest(unit):
                lower, delta = obje.monster_scale(*tfl)
                self.assertLessEqual(abs(lower - sb[0]), 4)  # within 0.016
                self.assertLessEqual(abs(delta - sb[1]), 1)

    def test_carried_fields_are_no_longer_reported_as_dropped(self):
        _, report = self.convert(maximum_vitality=1408)
        warnings = [w for o in report.outcomes if o.tag_type == b"mons" for w in o.warnings]
        self.assertFalse([w for w in warnings if "maximum_vitality" in w])

    def test_an_object_id_already_taken_is_not_reused(self):
        self.assertEqual(b"warr", convert_plugin._free_id(b"warr", set()))
        self.assertNotEqual(b"warr", convert_plugin._free_id(b"warr", {b"warr"}))


class TestIndestructibleScenery(unittest.TestCase):
    """TFL scenery with 0 at byte 32 (every stock tree and large stone) gets an
    immune object, as Bungie's own Myth II ports of TFL trees and stones have."""

    BAOB = struct.pack(">hhh", -2, 0x80, 0) + bytes(10)

    def scenery(self, word, flags=0x7):
        body = bytearray(128)
        body[0:4] = flags.to_bytes(4, "big")
        body[24:28] = b"baob"
        body[32:34] = word.to_bytes(2, "big")
        return bytes(body)

    def convert(self, *scenery):
        tags = [(b"basic object", b"obje", b"baob", self.BAOB)]
        tags += [(name, b"scen", name[:4], body) for name, body in scenery]
        sb, _report = convert_plugin.convert_container(reader.read_bytes(fixtures.build_tfl_mono(tags)))
        objects = {t.tag_id: t.body for t in sb.tags if t.tag_type == b"obje"}
        return {t.tag_id: objects[t.body[8:12]] for t in sb.tags if t.tag_type == b"scen"}

    def test_a_tree_is_immune_and_a_barrel_is_not(self):
        objects = self.convert((b"tree", self.scenery(0)), (b"barr", self.scenery(31, flags=0x2)))
        self.assertEqual((0,) * 9, unpack(objects[b"tree"])[4])
        self.assertEqual((0x100,) * 9, unpack(objects[b"barr"])[4])

    def test_the_immune_object_keeps_the_physics(self):
        objects = self.convert((b"tree", self.scenery(0)))
        self.assertEqual((-2, 0x80, 0), unpack(objects[b"tree"])[1])

    def test_scenery_sharing_an_object_shares_one_immune_copy(self):
        objects = self.convert((b"tre1", self.scenery(0)), (b"tre2", self.scenery(0)), (b"bush", self.scenery(11)))
        self.assertIs(objects[b"tre1"], objects[b"tre2"])
        self.assertNotEqual(objects[b"tre1"], objects[b"bush"])

    def test_netgame_flags_are_immune_whatever_the_word(self):
        objects = self.convert((b"nef1", self.scenery(2, flags=0x9)))
        self.assertEqual((0,) * 9, unpack(objects[b"nef1"])[4])


if __name__ == "__main__":
    unittest.main()

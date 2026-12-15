# Prior art: Mandrake, a TFL engine ported to Rust

**Where this stands (15 December 2026).** First reading of Mandrake. Nothing
in the converter has changed because of it yet. Its main use to us is as a
reference for what the TFL 1.5 engine actually does, which may help answer
open gameplay questions such as Keep's reports
([units §36](units.md)). It also independently confirms our TFL `mons`
reference offsets (§37.3).

## 37. Mandrake

### 37.1 What it is

- **Repository:** [bbeazley/mandrake](https://github.com/bbeazley/mandrake)
- **License:** MIT OR Apache-2.0
- **Commit studied:** `d0218ba39a26611f9509613b1172c34ca208336f` (15 December 2026)
- **Not cloned into `reference/`** yet; see [../../reference/README.md](../../reference/README.md)

A cross-platform engine, written in Rust, that plays Myth II 1.8.5, TFL 1.5
and Myth III 1.3.1 from the player's own game data. It keeps the games
apart: TFL has its own simulation crate, `mandrake-tfl-sim`, ported function
by function from the TFL 1.5 engine and checked against it. Where the port
reaches behaviour it does not model, it stops with an error instead of
guessing.

It never converts TFL content to Myth II. It plays TFL plugins in a TFL mode
instead, which only helps a player who owns TFL. Our users own Myth II, so
the converter still has a purpose.

### 37.2 What is useful to us

1. **The TFL simulation as a behaviour reference.** `crates/mandrake-tfl-sim/src`
   (about 25,700 lines) reads TFL definitions at raw byte offsets, at the point
   where each rule uses them, for example `mons.tag(0x17c)` for ammunition in
   `damage.rs`. When we need to know how TFL treats a field (scenery
   immunity, healing, detonation), this is a source that follows the real
   engine. Check the relevant file before guessing from the field name.
2. **TFL tag table.** `crates/mandrake-tag/src/tfl/defs.rs` lists 28 TFL tag
   types with version, maximum count, definition size and whether the size is
   fixed (`TFL_TAG_DEFINITIONS`), plus 12 tag-reference offsets
   (`TFL_REFERENCE_FIELDS`).
3. **TFL readers.** `crates/mandrake-tag/src/tfl/` reads `.gor` archives,
   loose tags, version 7 meshes (`TflMesh`), `geom`, `mode`, `mons` and the
   menu tags. Many definitions are kept as raw bytes, not decoded.
4. **A Myth II monolith writer.** `crates/mandrake-tag/src/archive_writer.rs`,
   `write_monolith`. We already have our own (`src/writer.py`); it is noted only
   as a second implementation to compare against. It copies the header
   checksum unchanged; it does not compute one.

### 37.3 Cross-check: TFL `mons` reference offsets

Every tag reference `mandrake-tfl-sim` reads from a TFL `mons` falls on a field
of the same type in our TFL layout in `src/mons.py`:

| Offset | Our field | Our type | Mandrake's use |
|---|---|---|---|
| 0x04 | `collection_tag` | `.256` | collection (`defs.rs` table) |
| 0x90 | `object_tag` | `obje` | object |
| 0x124 | `exploding_projectile_group_tag` | `prgr` | damage group, kind 0x26 |
| 0x130 | `melee_impact_projectile_group_tag` | `prgr` | damage group, kinds 5 and 7 |
| 0x134 | `dying_projectile_group_tag` | `prgr` | damage group, kind 0x25 |
| 0x13c | `names_string_list_tag` | `stli` | unit names |
| 0x174 | `blocked_impact_projectile_group_tag` | `prgr` | damage group |
| 0x178 | `absorbed_impact_projectile_group_tag` | `prgr` | damage group |
| 0x17c | `ammunition_projectile_tag` | `proj` | ammunition |
| 0x1ac | `entrance_projectile_group_tag` | `prgr` | group on appearing |
| 0x1b8 | `exit_projectile_group_tag` | `prgr` | map-action group |

No disagreements. This is independent of mythextract, which our layout came
from.

`proj` and `scen` could not be checked the same way: our `REFERENCES` tables
in `src/convert/tags/proj.py` and `scen.py` give **Myth II** offsets, and
Mandrake's are TFL offsets. Mandrake reads TFL `proj` references at 0x04,
0x10, 0x14, 0x1c, 0x34, 0x40, 0x60 (projectile), 0x64 (group), 0x7c
(artifact) and 0x84, and TFL `scen` references at 0x08 (`core`), 0x18
(`obje`), 0x1c (`proj`) and 0x30 (group). A future check should compare these
with our TFL-side layouts for those two types.

### 37.4 Open questions

- TFL `proj` +0x84 holds a projectile group the engine uses but Mandrake does
  not model (it stops there). What does it do, and does our conversion carry it?
- Mandrake's search order between `ARTSOUND.GOR` and `TAGS.GOR` (they share 31
  interface tags, 5 of which differ) is inferred, not proven, per its own
  `docs/tfl.md`.

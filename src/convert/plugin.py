"""Convert a whole TFL container into a Myth II plugin.

Reads a TFL ``.gor``, converts each tag's header and (where a converter exists)
its body, remaps tag IDs, and hands the result to `src.writer` to be packed into
a Myth II container.

What this does **not** do yet is as important as what it does, and the result
reports both:

* **Bodies of unsupported tag types pass through unchanged.** Where the two
  games' layouts differ (perhaps `lpgr`, `ligh`, `wind`), that produces a correctly-headed tag
  with wrong contents. Every such tag is listed in the report.
* **Container checksums are written as zero.** The algorithm is unknown, and
  measurement showed it does not matter: Myth II 1.8.5 validates neither field
  (documentation/notes/containers.md section 11).

Entrypoints *are* synthesised, one per mesh tag, so converted levels appear in
the game's menu -- see `entrypoints`.
"""

import struct
import sys
from dataclasses import dataclass, field

from .. import (
    audit as audit_module,
    codec,
    formats,
    idmap as idmap_module,
    mesh as mesh_module,
    mons as mons_module,
    reader,
    writer,
)
from . import entrypoints, headers, meshrules, tags as tag_converters
from .tags import geom as geom_converter, mode as mode_converter, obje as obje_converter
from .tags import scen as scen_converter


class ConversionError(ValueError):
    """The input cannot be converted."""


@dataclass
class TagOutcome:
    tag_type: bytes
    tfl_id: bytes
    sb_id: bytes
    name: str
    status: str  # "converted" | "passed-through"
    size_before: int
    size_after: int
    warnings: list = field(default_factory=list)

    @property
    def label(self):
        return f"{codec.decode_string(self.tag_type)}.{codec.decode_string(self.tfl_id)}"

    @property
    def renamed(self):
        return self.tfl_id != self.sb_id


@dataclass
class ConversionReport:
    outcomes: list = field(default_factory=list)
    warnings: list = field(default_factory=list)
    entrypoints: list = field(default_factory=list)
    unresolved: dict = field(default_factory=dict)
    # Field-by-field rows for people to check (src.audit), CSV via audit_csv().
    audit: list = field(default_factory=list)
    source_tags: int = 0
    bundled_stock: int = 0

    def converted(self):
        return [o for o in self.outcomes if o.status == "converted"]

    def passed_through(self):
        return [o for o in self.outcomes if o.status == "passed-through"]

    def unsupported_types(self):
        """Tag types that were passed through, with counts. The honest summary
        of how far from playable the output is."""
        counts = {}
        for outcome in self.passed_through():
            counts[outcome.tag_type] = counts.get(outcome.tag_type, 0) + 1
        return dict(sorted(counts.items()))

    def renamed(self):
        return [o for o in self.outcomes if o.renamed]

    def audit_csv(self):
        return audit_module.to_csv(self.audit)

    def tag_warnings(self):
        return [(o, w) for o in self.outcomes for w in o.warnings]


class ConversionContext:
    """Settings the per-tag-type converters may consult."""

    def __init__(self, use_vtfl=False, mesh_defaults=None, id_map=None):
        self.use_vtfl = use_vtfl
        self.mesh_defaults = mesh_defaults or {}
        self.id_map = id_map
        # TFL model id -> its geometry's (center_x, center_y), for re-placing
        # model markers (see src.convert.meshrules.place_models_by_centre). Filled in by
        # convert_container from the container being converted.
        self.model_centres = {}
        # TFL model id -> how far its geometry reaches from that centre, for
        # the ground beside it (see src.convert.meshrules.lower_ground_beside_models).
        self.model_reaches = {}
        # Ids of the TFL projectiles that heal, so a special ability firing one
        # can be allowed on friendly units (see mons.allow_healing_friendlies).
        self.healing_projectiles = set()


def model_centres(tags):
    """``{mode tag id: (center_x, center_y)}`` for every TFL model in ``tags``
    whose geometry is there too."""
    geometries = {t.tag_id: t.body for t in tags if t.tag_type == b"geom"}
    centres = {}
    for tag in tags:
        if tag.tag_type != b"mode":
            continue
        try:
            model = mode_converter.Model.unpack(tag.body)
            geometry = geom_converter.TFLGeom.unpack(geometries[model.geometry_tag])
        except (KeyError, ValueError):
            continue
        centres[tag.tag_id] = (geometry.center_x, geometry.center_y)
    return centres


def model_reaches(tags):
    """``{mode tag id: reach}`` for every TFL model in ``tags`` whose geometry
    is there too: the furthest its vertices lie from the geometry's centre,
    along x or y, in world units. Facing is not known here, so this is the
    half-width of a square that holds the model whichever way it faces."""
    geometries = {t.tag_id: t.body for t in tags if t.tag_type == b"geom"}
    reaches = {}
    for tag in tags:
        if tag.tag_type != b"mode":
            continue
        try:
            model = mode_converter.Model.unpack(tag.body)
            body = geometries[model.geometry_tag]
            geometry = geom_converter.TFLGeom.unpack(body)
            start = geometry.data_offset + geometry.vertex_offset
            points = [
                struct.unpack_from(">hh", body, start + i * geom_converter.VERTEX_SIZE)
                for i in range(geometry.vertex_count)
            ]
        except (KeyError, ValueError, struct.error):
            continue
        if points:
            reaches[tag.tag_id] = max(
                max(abs(x - geometry.center_x), abs(y - geometry.center_y)) for x, y in points
            )
    return reaches


def unresolved_references(mono, id_map=None):
    """Tags the container's mesh headers, marker palettes, mons tags, and unit
    tags point at but do not contain.

    Returns ``{(tag_type, tag_id): reference_count}``. Covers mesh header
    fields and marker-palette entries (scenery/unit/model/projectile/ambient
    sound/local-projectile-group/animation references -- see
    `src.mesh.MARKER_TYPE_TO_TAG`), plus every `mons` header's direct
    references, its sound-tag list, its attack projectile tags, and a `unit`
    tag's `mons`/`core` references. Still not the full picture: other tag
    types hold references too (mythextract ``tag2local.py`` is the full list),
    so this undercounts, and says so, rather than pretending to be complete.
    Sound and projectile ids in map-action parameter data are walked too
    (`src.mesh.map_action_tag_refs`).
    """
    present = {(t.tag_type, t.tag_id) for t in mono.tags}
    missing = {}

    def note(tag_type, tag_id):
        if tag_type == b"scen" and tag_id in meshrules.MYTH_II_NETGAME_SCENERY:
            return  # Myth II's own are used, not carried
        resolved = id_map.map_id(tag_type, tag_id) if id_map else tag_id
        if (tag_type, resolved) not in present:
            missing[(tag_type, tag_id)] = missing.get((tag_type, tag_id), 0) + 1

    for tag in mono.by_type(b"mesh"):
        try:
            header = mesh_module.parse_header(tag.body, mono.game_version)
        except ValueError:
            continue

        # Resolve through the ID map, but key the result on the *original* ID.
        # Keying on the mapped one would rename the thing the user is being
        # asked about, so a later "did they decide this?" lookup could never
        # match -- and the reference would look permanently undecided.
        for tag_type, tag_id, _field in mesh_module.referenced_tags(
            header, mono.game_version
        ):
            note(tag_type, tag_id)

        trailing = tag.body[mesh_module.MESH_HEADER_SIZE :]
        if header.map_action_count:
            start = header.map_actions_offset
            actions = trailing[start : start + header.map_action_buffer_size]
            try:
                for _at, tag_type, tag_id in mesh_module.map_action_tag_refs(
                    actions, header.map_action_count, mono.game_version
                ):
                    note(tag_type, tag_id)
            except (struct.error, ValueError):
                pass

        if not header.marker_palette_entries:
            continue
        start = header.marker_palette_offset
        end = start + header.marker_palette_size
        try:
            entries = mesh_module.MarkerPaletteEntry.unpack_many(
                trailing[start:end], 0, header.marker_palette_entries
            )
        except (struct.error, ValueError):
            continue
        for entry in entries:
            try:
                marker_type = mesh_module.MarkerType(entry.type)
            except ValueError:
                continue
            tag_type = mesh_module.MARKER_TYPE_TO_TAG.get(marker_type)
            if tag_type is None:
                continue
            if codec.all_on(entry.marker_tag) or codec.all_off(entry.marker_tag):
                continue
            note(tag_type, entry.marker_tag)

    for tag in mono.by_type(b"mons"):
        try:
            header = mons_module.parse_header(tag.body, mono.game_version)
        except ValueError:
            continue

        for tag_type, tag_id, _field in mons_module.referenced_tags(header):
            note(tag_type, tag_id)

        for sound_tag in mons_module.sound_tag_refs(header.sound_tags):
            note(b"soun", sound_tag)

        for projectile_tag in mons_module.attack_projectile_refs(
            header.attacks, mono.game_version, header.number_of_attacks
        ):
            note(b"proj", projectile_tag)

    for tag in mono.by_type(b"unit"):
        try:
            header = mons_module.UnitTag.unpack(tag.body)
        except ValueError:
            continue
        for tag_type, tag_id in ((b"mons", header.mons), (b"core", header.core)):
            if codec.all_on(tag_id) or codec.all_off(tag_id):
                continue
            note(tag_type, tag_id)

    return missing


def convert_container(mono, id_map=None, name=None, description=b"", context=None):
    """Convert a parsed TFL container. Returns ``(sb_monolith, report)``."""
    if not mono.is_tfl:
        raise ConversionError(
            "input is already a Myth II container; nothing to convert"
        )

    id_map = id_map if id_map is not None else idmap_module.default_map()
    context = context if context is not None else ConversionContext()
    # A single source of truth: whatever id_map this call resolved to is what
    # per-tag-type converters see too, regardless of what a caller-supplied
    # context happened to be constructed with.
    context.id_map = id_map
    context.model_centres = model_centres(mono.tags)
    context.model_reaches = model_reaches(mono.tags)
    context.healing_projectiles = mons_module.healing_projectile_ids(mono.tags)
    report = ConversionReport(source_tags=len(mono.tags))

    if len(mono.tags) > headers.INT16_MAX:
        raise ConversionError(
            f"{len(mono.tags)} tags: cannot assign a unique int16 tag identifier "
            f"to each (max {headers.INT16_MAX})"
        )

    converted_tags = []
    for index, tag in enumerate(mono.tags):
        converter = tag_converters.converter_for(tag.tag_type)

        if converter is not None:
            # One odd tag must not cost the whole plugin: community plugins are
            # hand-edited. It is copied as it is and reported, as a mesh's
            # unreadable blocks are.
            try:
                body, body_warnings = converter.convert(tag.body, context)
                status = "converted"
            except (ValueError, struct.error, IndexError, KeyError) as exc:
                body, status = tag.body, "passed-through"
                body_warnings = [
                    f"could not be converted ({type(exc).__name__}: {exc}); copied unchanged"
                ]
        else:
            body, body_warnings = tag.body, []
            status = "passed-through"

        mapped = id_map.lookup(tag.tag_type, tag.tag_id)
        sb_id, mapped_name = mapped if mapped else (tag.tag_id, None)

        header, header_warnings = headers.convert_tag_header(
            tag.header,
            len(body),
            tag_id=sb_id,
            name=mapped_name,
            # Unique within the container, and mirroring the container's own
            # archive type -- both matching what real plugins do (see
            # convert/headers.py SB_DEFAULTS).
            identifier=index + 1,
            archive_type=formats.ArchiveType.PLUGIN,
            converted=status == "converted" and body != tag.body,
        )
        converted_tags.append(reader.Tag(header=header, body=body))

        report.outcomes.append(
            TagOutcome(
                tag_type=tag.tag_type,
                tfl_id=tag.tag_id,
                sb_id=sb_id,
                name=tag.name,
                status=status,
                size_before=len(tag.body),
                size_after=len(body),
                warnings=body_warnings + header_warnings,
            )
        )

    monster_objects = _give_monsters_objects(mono, converted_tags, report)
    _protect_indestructible_scenery(mono, converted_tags, report)
    report.audit = audit_module.build(mono.tags, converted_tags, monster_objects)

    if len(converted_tags) > headers.INT16_MAX:
        raise ConversionError(
            f"{len(converted_tags)} tags: cannot assign a unique int16 tag "
            f"identifier to each (max {headers.INT16_MAX})"
        )

    # Entrypoints have to be built from the mesh tags -- TFL has no equivalent.
    # Done after tag conversion so IDs are already remapped and stli bodies
    # already carry Myth II formatting codes.
    entry_records, entry_warnings = entrypoints.synthesise(
        mono.tags, converted_tags, mono.game_version, id_map=id_map
    )
    report.entrypoints = entry_records
    report.warnings.extend(entry_warnings)

    mono_header, mono_warnings = headers.convert_mono_header(
        mono, tag_count=len(converted_tags), entry_count=len(entry_records),
        name=name, description=description,
    )
    report.warnings.extend(mono_warnings)

    report.unresolved = unresolved_references(mono, id_map=id_map)
    if report.unresolved:
        total = sum(report.unresolved.values())
        report.warnings.append(
            f"{len(report.unresolved)} referenced tags are not in this plugin "
            f"({total} references). A TFL plugin is not self-contained; "
            f"supply them from a converted TFL tagset, or map them with a decisions "
            f"file (--emit-decisions)"
        )

    unsupported = report.unsupported_types()
    if unsupported:
        listed = ", ".join(
            f"{codec.decode_string(t)}x{n}" for t, n in unsupported.items()
        )
        report.warnings.append(
            f"{len(report.passed_through())} tags of {len(unsupported)} types were "
            f"passed through with unconverted bodies: {listed}"
        )

    sb_mono = reader.Monolith(
        game_version=formats.SB,
        header=mono_header,
        tags=converted_tags,
        entrypoints=entry_records,
        filename=mono.filename,
        source=b"",  # built, not read: there is no source layout to preserve
    )
    return sb_mono, report


# TFL fields the mons converter reports as dropped, which _give_monsters_objects
# carries into each monster's own object instead.
_CARRIED_TO_OBJECT = (
    "object_scale_lower_bound",
    "object_scale_delta",
    "maximum_vitality",
    "effect_modifiers",
)


def _give_monsters_objects(mono, converted_tags, report):
    """Give every converted monster an object of its own.

    TFL keeps a monster's scale, vitality and damage-type modifiers on the
    monster and shares one physics-only object between them all; Myth II reads
    those from the object (see `tags.obje`). Each monster gets an object built
    from its TFL header, under the monster's own ID, and its ``object_tag`` is
    pointed at it. Physics come from the object the monster named, when that is
    in this container, and from the stock "basic object" otherwise.

    Returns ``{monster's index: its object's id}``.
    """
    built = {}
    taken = {t.tag_id for t in converted_tags if t.tag_type == b"obje"}
    tfl_objects = {t.tag_id: t.body for t in mono.tags if t.tag_type == b"obje"}
    object_tag_at = next(
        start for _fmt, name, start, _end in mons_module.SBMonsHeader._layout if name == "object_tag"
    )

    for index, source in enumerate(mono.tags):
        if source.tag_type != b"mons":
            continue
        converted = converted_tags[index]
        try:
            tfl = mons_module.TFLMonsHeader.unpack(source.body)
        except (ValueError, struct.error):
            continue
        if len(converted.body) < object_tag_at + 4:
            continue

        object_id = _free_id(converted.tag_id, taken)
        taken.add(object_id)
        built[index] = object_id
        physics = (
            obje_converter.physics_of(tfl_objects[tfl.object_tag])
            if len(tfl_objects.get(tfl.object_tag, b"")) == obje_converter.TFL_SIZE
            else obje_converter.BASIC_OBJECT_PHYSICS
        )
        body = obje_converter.for_monster(tfl, physics)
        name = f"{codec.decode_string(converted.header.name)} object"[:31]
        header = converted.header.replace(
            tag_type=b"obje",
            tag_id=object_id,
            name=codec.encode_string(name, 32),
            identifier=len(converted_tags) + 1,
            tag_data_size=len(body),
        )
        converted_tags.append(reader.Tag(header=header, body=body))

        mons_body = bytearray(converted.body)
        mons_body[object_tag_at : object_tag_at + 4] = object_id
        converted_tags[index] = reader.Tag(header=converted.header, body=bytes(mons_body))

        outcome = report.outcomes[index]
        outcome.warnings = [
            w for w in outcome.warnings
            if not any(f"field {field}=" in w for field in _CARRIED_TO_OBJECT)
        ]
        report.outcomes.append(
            TagOutcome(
                tag_type=b"obje",
                tfl_id=object_id,
                sb_id=object_id,
                name=name,
                status="converted",
                size_before=0,
                size_after=len(body),
                warnings=[
                    f"built for mons.{codec.decode_string(converted.tag_id)} from its "
                    f"TFL scale, vitality and effect modifiers"
                ],
            )
        )
    return built


def _protect_indestructible_scenery(mono, converted_tags, report):
    """Point scenery TFL could not destroy at an immune copy of its object.

    TFL scenery carries a word at byte 32 that the scenery converter has no
    place for (`tags.scen`). It is 0 on every stock tree and large stone, and
    nonzero on what TFL let explosions wreck (barrels 31, bushes 11, the world
    knot 205). Myth II decides damage on the object, and every TFL scenery
    shares a physics-only object (``baob``), which converts with normal damage
    modifiers: converted trees and stones were blown up (Keep, 22 November).
    Bungie's own Myth II port of TFL's trees and stones (mud pine, basic
    willow/chestnut/birch, rhi stones) uses objects with every modifier 0, as
    does every Myth II netgame flag and ball; so these get the same.

    One immune object is built per object they name, keeping its physics.
    """
    objects = {t.tag_id: (i, t) for i, t in enumerate(converted_tags) if t.tag_type == b"obje"}
    taken = set(objects)
    immune = {}

    for index, source in enumerate(mono.tags):
        if source.tag_type != b"scen" or len(source.body) != scen_converter.SIZE:
            continue
        converted = converted_tags[index]
        if not scen_converter.is_indestructible(source.body):
            continue
        at = scen_converter.SB_OBJECT_AT
        object_id = converted.body[at : at + 4]
        if codec.all_on(object_id):
            continue

        if object_id not in immune:
            original = objects.get(object_id)
            if original is not None and len(original[1].body) == obje_converter.SB_SIZE:
                body = obje_converter.immune(original[1].body)
                header = original[1].header
                name = codec.decode_string(header.name)
            else:
                body = obje_converter.immune(obje_converter.basic())
                header = converted.header
                name = codec.decode_string(object_id)
            new_id = _free_id(object_id, taken)
            taken.add(new_id)
            immune[object_id] = new_id
            name = f"{name} (indestructible)"[:31]
            converted_tags.append(
                reader.Tag(
                    header=header.replace(
                        tag_type=b"obje",
                        tag_id=new_id,
                        name=codec.encode_string(name, 32),
                        identifier=len(converted_tags) + 1,
                        tag_data_size=len(body),
                    ),
                    body=body,
                )
            )
            report.outcomes.append(
                TagOutcome(
                    tag_type=b"obje",
                    tfl_id=new_id,
                    sb_id=new_id,
                    name=name,
                    status="converted",
                    size_before=0,
                    size_after=len(body),
                    warnings=[
                        f"built from obje.{codec.decode_string(object_id)} with every damage "
                        f"modifier 0, for scenery TFL could not destroy"
                    ],
                )
            )

        scen_body = bytearray(converted.body)
        scen_body[at : at + 4] = immune[object_id]
        converted_tags[index] = reader.Tag(header=converted.header, body=bytes(scen_body))


def _free_id(wanted, taken):
    """``wanted``, or a variant of it no tag of the type already uses."""
    if wanted not in taken:
        return wanted
    for ch in b"0123456789#$%&@!":
        candidate = wanted[:3] + bytes([ch])
        if candidate not in taken:
            return candidate
    raise ConversionError(f"no free obje id near {codec.decode_string(wanted)}")


# Myth II silently ignores a plugin whose filename is longer than this. Verified
# in-engine: a 33-character file did not appear in the Campaign list at all, and
# appeared immediately when renamed to 20, with no change to its contents. Same
# width as the container's internal `name` field. See documentation/notes/containers.md section 11.
MAX_PLUGIN_FILENAME = 32


def convert_file(
    in_path, out_path, id_map=None, name=None, description=b"", context=None,
    stock_paths=None, all_stock=False,
):
    """Convert a TFL container file into a Myth II plugin file.

    Returns ``(report, bytes_written)``. ``name`` -- the name Myth II identifies
    the plugin by -- defaults to the output file's name, as `convert_tagset`'s
    does: defaulting to the *source* file's name let two plugins converted from
    one source hide each other in-engine.

    ``stock_paths`` -- TFL archives (``TAGS.GOR``, ``ARTSOUND.GOR``) -- are
    bundled into the plugin by `bundle_stock`, making it self-contained: only
    the stock tags it uses, or all of them with ``all_stock``.
    """
    mono = reader.read(in_path)
    name = name or _name_from(out_path)
    bundled = 0
    if stock_paths:
        mono, bundled = bundle_stock(
            mono, stock_paths, only_used=not all_stock, id_map=id_map
        )
    sb_mono, report = convert_container(
        mono, id_map=id_map, name=name, description=description, context=context
    )
    report.bundled_stock = bundled
    return report, _write_plugin(sb_mono, out_path, report)


def bundle_stock(mono, stock_paths, only_used=True, id_map=None):
    """Fold the stock TFL tags into a plugin's container, so the converted
    plugin is self-contained and needs no separate tagset.

    The stock tags are added the way `convert_tagset` would add them -- first
    archive wins, engine-facing tags left for Myth II's own -- except that the
    plugin's own tag always beats a stock tag of the same ID, and stock ``mesh``
    tags (TFL's own levels) are left out so they do not become entrypoints of
    this plugin.

    With ``only_used``, just the stock tags the plugin can reach go in (see
    `_reachable_stock`), which roughly halved *Sir Mauriac's Tale*. Otherwise
    the whole stock set goes in. ``id_map`` targets count as reached, since
    the plugin will point at them once converted.

    Returns ``(combined_container, number_of_stock_tags_added)``.
    """
    taken = {(tag.tag_type, tag.tag_id) for tag in mono.tags}
    added = []
    for path in stock_paths:
        stock = reader.read(path)
        if not stock.is_tfl:
            raise ConversionError(f"{path} is not a TFL archive")
        for tag in stock.tags:
            key = (tag.tag_type, tag.tag_id)
            if key in taken or tag.tag_type == b"mesh" or is_engine_facing(tag):
                continue
            taken.add(key)
            added.append(tag)
    if only_used:
        extra = {sb_id for _key, (sb_id, _name) in id_map.items()} if id_map else set()
        added = _reachable_stock(mono.tags, added, extra)
    combined = reader.Monolith(
        game_version=mono.game_version,
        header=mono.header,
        tags=list(mono.tags) + added,
        entrypoints=[],
        filename=mono.filename,
        source=b"",
    )
    return combined, len(added)


# Tag types that hold sample data and no tag references. Scanning them only
# finds false matches: random sound bytes that happen to spell a tag ID.
# Collections (.256) are scanned even though most of their bytes are pixels:
# their sequences name sounds. Skipping them left out the myrmidon's
# celebration sound, and Myth II refused to start "On the road to Strand".
_NO_REFERENCES = {b"soun"}


def _reachable_stock(own_tags, stock_tags, extra_ids=()):
    """The ``stock_tags`` reachable from ``own_tags``, in their original order.

    Deliberately cautious, because a missing tag fails silently in-engine: any
    four bytes, at any offset, that equal a stock tag's ID pull in every stock
    tag with that ID, of any type, and the search repeats from each tag pulled
    in. Too many is harmless; too few is not. A typed walk of every reference
    field (mythextract ``tag2local.py``) would cut deeper but could miss one.
    """
    by_id = {}
    for tag in stock_tags:
        by_id.setdefault(tag.tag_id, []).append(tag)
    wanted = {int.from_bytes(tag_id, sys.byteorder): tag_id for tag_id in by_id}
    picked, queue = set(), list(own_tags)

    def reach(tag_id):
        for tag in by_id.get(tag_id, ()):
            if id(tag) not in picked:
                picked.add(id(tag))
                queue.append(tag)

    for tag_id in extra_ids:
        reach(tag_id)
    while queue:
        tag = queue.pop()
        if tag.tag_type in _NO_REFERENCES:
            continue
        body = tag.body
        for shift in range(4):
            usable = (len(body) - shift) // 4 * 4
            if usable <= 0:
                break
            words = memoryview(body[shift : shift + usable]).cast("I")
            for word in wanted.keys() & set(words):
                reach(wanted[word])
    return [tag for tag in stock_tags if id(tag) in picked]


def convert_tagset(in_paths, out_path, name=None, id_map=None, context=None):
    """Convert one or more TFL tag archives into a single Myth II tagset.

    A TFL plugin leans on the stock TFL tags the way a Myth II plugin leans on
    the base game; converting those stock tags -- an install's ``TAGS.GOR``
    and ``ARTSOUND.GOR`` -- into a tagset is what lets a converted plugin load
    (documentation/notes/stock-tags.md section 18). Where several archives carry the same tag, the first
    one given wins, so list them most-authoritative first.

    The result has no entrypoints -- Myth II only offers entrypoint-free plugins
    as tagsets -- and carries ``name`` in its header, which is what Myth II
    identifies a plugin by: two plugins with one internal name hide each other.
    ``name`` defaults to the output file's name.

    Returns ``(report, bytes_written, duplicates)``, where ``duplicates`` counts,
    per later archive, the tags skipped because an earlier one had them.
    """
    if not in_paths:
        raise ConversionError("no input archives given")
    monos = [reader.read(path) for path in in_paths]
    for path, mono in zip(in_paths, monos):
        if not mono.is_tfl:
            raise ConversionError(f"{path} is not a TFL archive")

    seen, merged, duplicates, left_out = set(), [], {}, []
    for path, mono in zip(in_paths, monos):
        for tag in mono.tags:
            key = (tag.tag_type, tag.tag_id)
            if key in seen:
                duplicates[str(path)] = duplicates.get(str(path), 0) + 1
                continue
            seen.add(key)
            if is_engine_facing(tag):
                left_out.append(tag)
                continue
            merged.append(tag)

    combined = reader.Monolith(
        game_version=monos[0].game_version,
        header=monos[0].header,
        tags=merged,
        entrypoints=[],
        filename=str(in_paths[0]),
        source=b"",
    )
    name = name or _name_from(out_path)
    sb_mono, report = convert_container(combined, id_map=id_map, name=name, context=context)

    # Entrypoints would make it a campaign, which cannot load alongside one.
    sb_mono.entrypoints = []
    sb_mono.header = sb_mono.header.replace(entry_tag_count=0)
    report.entrypoints = []
    if left_out:
        kinds = {}
        for tag in left_out:
            kinds[tag.tag_type] = kinds.get(tag.tag_type, 0) + 1
        listed = ", ".join(f"{codec.decode_string(t)}x{n}" for t, n in sorted(kinds.items()))
        report.warnings.append(
            f"left out {len(left_out)} engine-facing tags so Myth II's own apply "
            f"({listed}) -- TFL versions of these break Myth II's code"
        )
    return report, _write_plugin(sb_mono, out_path, report), duplicates


# Tags Myth II's *code* drives -- dialogs, templates, fonts, the interface,
# observer constants, the internal sound list. A tagset's tags replace Myth II's
# base tags of the same ID, and TFL's versions of these do not fit Myth II's
# code (documentation/notes/stock-tags.md section 18).
ENGINE_FACING_TYPES = frozenset({b"bina", b"font", b"inte", b"obpc", b"soli", b"temp"})


def is_engine_facing(tag):
    """Whether a stock TFL tag must be left for Myth II's own version.

    Besides `ENGINE_FACING_TYPES`, the "internal ..." string tables: Myth II's
    code formats them, printf-style, with its own arguments. TFL's
    ``stli.in03`` ("internal solo postgame") has 13 placeholders to Myth II's
    14; in-engine, every level crashed in ``__output`` at the end-game screen.
    Internal *art* (``.256``, ``core``) is not left out: TFL projectiles and
    effects index it by sequence, and expect TFL's.

    Also the netgame flags and balls (`meshrules.MYTH_II_NETGAME_SCENERY`): Myth II
    has its own, which the engine recognises and the converted copies are not.
    """
    if tag.tag_type in ENGINE_FACING_TYPES:
        return True
    if tag.tag_type == b"scen" and tag.tag_id in meshrules.MYTH_II_NETGAME_SCENERY:
        return True
    name = (tag.name or "").strip().lower()
    return tag.tag_type in (b"stli", b"text") and name.startswith("internal")


def _name_from(out_path):
    """A header name from the output filename, cut to the 32-byte field. A
    longer filename gets its own warning in `_write_plugin`: Myth II will not
    list such a plugin at all."""
    filename = getattr(out_path, "name", None) or str(out_path)
    data = filename.encode("mac-roman", errors="replace")[:MAX_PLUGIN_FILENAME]
    return data.decode("mac-roman")


def _write_plugin(sb_mono, out_path, report):
    """Pack, check it reads back, and write. Returns the bytes written."""
    filename = getattr(out_path, "name", str(out_path))
    if len(filename) > MAX_PLUGIN_FILENAME:
        report.warnings.append(
            f"output filename is {len(filename)} characters; Myth II silently "
            f"ignores plugins with filenames over {MAX_PLUGIN_FILENAME}. Rename it "
            f"or the game will not list it at all."
        )
    # A built container has no source layout, so bodies are packed canonically.
    data = writer.pack(sb_mono, preserve_layout=False)

    # Cheap self-check: whatever we just wrote must read back as the same tags.
    verify = reader.read_bytes(data, filename=str(out_path))
    if len(verify.tags) != len(sb_mono.tags):
        raise ConversionError(
            f"wrote {len(sb_mono.tags)} tags but the result reads back as "
            f"{len(verify.tags)}"
        )
    for expected, actual in zip(sb_mono.tags, verify.tags):
        if expected.body != actual.body:
            raise ConversionError(
                f"body of {codec.decode_string(expected.tag_type)}."
                f"{codec.decode_string(expected.tag_id)} did not survive packing"
            )

    with open(out_path, "wb") as out:
        out.write(data)
    return len(data)


def format_report(report, in_name="", out_name=""):
    """Render a conversion report as printable lines."""
    lines = []
    if in_name or out_name:
        lines.append(f"in  {in_name}")
        lines.append(f"out {out_name}")
        lines.append("")

    converted = report.converted()
    passed = report.passed_through()
    lines.append(
        f"{report.source_tags} tags: {len(converted)} converted, "
        f"{len(passed)} passed through unchanged"
    )
    lines.append(f"{len(report.entrypoints)} entrypoints synthesised from mesh tags")

    if report.entrypoints:
        lines.append("")
        lines.append("Levels the game will list")
        lines.append("-" * 72)
        for record in report.entrypoints:
            lines.append(
                f" {codec.decode_string(record.entry_id):<6} "
                f"{codec.decode_string(record.entry_long_name)}"
            )

    if converted:
        lines.append("")
        lines.append("Converted")
        lines.append("-" * 72)
        for outcome in converted:
            delta = outcome.size_after - outcome.size_before
            change = f"{delta:+d}B" if delta else "same size"
            rename = (
                f" -> {codec.decode_string(outcome.sb_id)}" if outcome.renamed else ""
            )
            lines.append(
                f" {outcome.label:<12}{rename:<8} {outcome.size_after:>8}B "
                f"{change:<10} {outcome.name}"
            )

    if report.unresolved:
        lines.append("")
        lines.append("Referenced but NOT PRESENT (needs a tagset, or a decisions file)")
        lines.append("-" * 72)
        for (tag_type, tag_id), count in sorted(
            report.unresolved.items(), key=lambda kv: (-kv[1], kv[0])
        )[:20]:
            lines.append(
                f" {codec.decode_string(tag_type)}.{codec.decode_string(tag_id):<6} "
                f"referenced {count} time(s)"
            )
        if len(report.unresolved) > 20:
            lines.append(f" ... and {len(report.unresolved) - 20} more")

    unsupported = report.unsupported_types()
    if unsupported:
        lines.append("")
        lines.append("Passed through with UNCONVERTED bodies")
        lines.append("-" * 72)
        for tag_type, count in unsupported.items():
            lines.append(f" {codec.decode_string(tag_type):<6} {count:>5}")

    tag_warnings = report.tag_warnings()
    if tag_warnings:
        lines.append("")
        lines.append("Per-tag warnings")
        lines.append("-" * 72)
        for outcome, warning in tag_warnings:
            lines.append(f" {outcome.label:<12} {warning}")

    if report.warnings:
        lines.append("")
        lines.append("Warnings")
        lines.append("-" * 72)
        for warning in report.warnings:
            lines.append(f" ! {warning}")

    return lines

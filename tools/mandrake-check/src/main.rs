//! mandrake-check: read every tag of a Myth II plugin with Mandrake's Myth II
//! tag readers, and report every tag a reader refuses.
//!
//! Usage: mandrake-check PLUGIN [--verbose]
//!
//! Exit status: 0 if every tag that has a reader was read, 1 if any was
//! refused or made a reader panic, 2 if the file could not be opened as a
//! Myth II plugin at all.
//!
//! A tag that passes here is not proven right: Mandrake's readers check sizes,
//! versions and table bounds, not what the values mean. A tag that fails here
//! is very likely wrong, or at least laid out unlike any tag Mandrake has seen.

use mandrake_common::FourCC;
use mandrake_tag::{
    AmbientSoundTag, CollectionTag, ConnectorTag, DialogDefinition, FontTag, GameMesh,
    GeometryTag, InterfaceDefinition, ModelTag, ObjectDefinition, ProjectileDefinition,
    ProjectileGroupDefinition, SceneryTag, SoundTag, StringListTag, TagArchive, UnitTag,
    media::MediaDefinition,
};
use std::collections::BTreeMap;
use std::panic::{AssertUnwindSafe, catch_unwind};
use std::process::ExitCode;

/// Run the reader for this tag type. `None`: Mandrake has no Myth II reader
/// for the type, so the tag is only counted.
fn read_tag(
    tag_type: &str,
    tag_id: FourCC,
    version: i16,
    data: &[u8],
) -> Option<Result<(), String>> {
    fn ok<T, E: std::fmt::Display>(r: Result<T, E>) -> Result<(), String> {
        r.map(|_| ()).map_err(|e| e.to_string())
    }
    Some(match tag_type {
        ".256" => ok(CollectionTag::from_bytes(data)),
        "amso" => ok(AmbientSoundTag::from_bytes(data)),
        "conn" => ok(ConnectorTag::from_bytes(data)),
        "dlog" => ok(DialogDefinition::from_bytes(data)),
        "font" => ok(FontTag::from_bytes(data)),
        "geom" => GeometryTag::from_bytes(data)
            .map_err(|e| e.to_string())
            .and_then(|g| {
                // Mandrake reads a table that runs past the tag's end as empty.
                // The game would not, so count that as a failure here.
                whole("materials", g.materials.len(), g.material_count as usize)?;
                whole("vertices", g.vertices.len(), g.vertex_count as usize)?;
                whole("surfaces", g.surfaces.len(), g.surface_count as usize)
            }),
        "inte" => ok(InterfaceDefinition::from_bytes(data)),
        "medi" => ok(MediaDefinition::from_bytes(tag_id, data)),
        "mesh" => match GameMesh::from_tag(version, data) {
            Ok(GameMesh::Myth2(m)) => {
                // As for geom: an out-of-bounds table reads as empty in Mandrake.
                whole("marker palette", m.palettes.len(), m.palette_count as usize)
                    .and_then(|()| whole("markers", m.markers.len(), m.marker_count as usize))
            }
            Ok(_) => Err(format!("read as a non-Myth II mesh (version {version})")),
            Err(e) => Err(e.to_string()),
        },
        "mode" => ok(ModelTag::from_bytes(data)),
        "mons" => {
            if data.len() < 1024 {
                Err(format!("{} bytes, Myth II's mons is at least 1024", data.len()))
            } else {
                ok(UnitTag::from_mons_bytes(data))
            }
        }
        "obje" => ok(ObjectDefinition::from_bytes(tag_id, data)),
        "prgr" => ok(ProjectileGroupDefinition::from_bytes(tag_id, data)),
        "proj" => ok(ProjectileDefinition::from_bytes(tag_id, data)),
        "scen" => ok(SceneryTag::from_bytes(data)),
        "soun" => ok(SoundTag::from_bytes(data)),
        "stli" | "text" => ok(StringListTag::from_bytes(data)),
        "unit" => ok(UnitTag::from_unit_bytes(data)),
        _ => return None,
    })
}

/// A table whose header says `declared` entries but of which only `read`
/// were read: Mandrake found the table outside the tag and skipped it.
fn whole(table: &str, read: usize, declared: usize) -> Result<(), String> {
    if read == declared {
        Ok(())
    } else {
        Err(format!(
            "{table}: header declares {declared}, table lies outside the tag"
        ))
    }
}

#[derive(Default)]
struct Tally {
    passed: usize,
    failed: usize,
    unchecked: usize,
}

fn main() -> ExitCode {
    let args: Vec<String> = std::env::args().skip(1).collect();
    let verbose = args.iter().any(|a| a == "--verbose" || a == "-v");
    let Some(path) = args.iter().find(|a| !a.starts_with('-')) else {
        eprintln!("usage: mandrake-check PLUGIN [--verbose]");
        return ExitCode::from(2);
    };

    let bytes = match std::fs::read(path) {
        Ok(b) => b,
        Err(e) => {
            eprintln!("cannot read {path}: {e}");
            return ExitCode::from(2);
        }
    };
    let archive = match TagArchive::from_bytes(bytes) {
        Ok(a) => a,
        Err(e) => {
            eprintln!("not a Myth II plugin Mandrake can open: {e}");
            return ExitCode::from(2);
        }
    };

    // Mandrake's readers print nothing on panic we want to see; keep the
    // report clean and record the panic as a failure instead.
    std::panic::set_hook(Box::new(|_| {}));

    let mut tallies: BTreeMap<String, Tally> = BTreeMap::new();
    let mut failures = Vec::new();
    for entry in archive.list_tags() {
        let tag_type = entry.tag_type_str().to_string();
        let tally = tallies.entry(tag_type.clone()).or_default();
        let label = format!("{} '{}' ({})", tag_type, entry.name, entry.tag_id_str());
        let data = match archive.get_tag_data(entry) {
            Ok(d) => d,
            Err(e) => {
                tally.failed += 1;
                failures.push(format!("{label}: data not readable: {e}"));
                continue;
            }
        };
        let outcome = catch_unwind(AssertUnwindSafe(|| {
            read_tag(&tag_type, entry.tag_id, entry.header.version, &data)
        }));
        match outcome {
            Ok(None) => tally.unchecked += 1,
            Ok(Some(Ok(()))) => {
                tally.passed += 1;
                if verbose {
                    println!("ok    {label}");
                }
            }
            Ok(Some(Err(e))) => {
                tally.failed += 1;
                failures.push(format!("{label}: {e}"));
            }
            Err(p) => {
                let msg = p
                    .downcast_ref::<String>()
                    .cloned()
                    .or_else(|| p.downcast_ref::<&str>().map(|s| s.to_string()))
                    .unwrap_or_else(|| "unknown panic".into());
                tally.failed += 1;
                failures.push(format!("{label}: reader panicked: {msg}"));
            }
        }
    }

    for f in &failures {
        println!("FAIL  {f}");
    }
    println!("\n{:<6} {:>6} {:>6} {:>9}", "type", "passed", "failed", "no reader");
    let mut total = Tally::default();
    for (t, n) in &tallies {
        println!("{:<6} {:>6} {:>6} {:>9}", t, n.passed, n.failed, n.unchecked);
        total.passed += n.passed;
        total.failed += n.failed;
        total.unchecked += n.unchecked;
    }
    println!(
        "{:<6} {:>6} {:>6} {:>9}",
        "all", total.passed, total.failed, total.unchecked
    );

    if total.failed == 0 { ExitCode::SUCCESS } else { ExitCode::from(1) }
}

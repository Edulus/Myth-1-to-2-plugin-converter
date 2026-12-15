# mandrake-check

Reads every tag of a Myth II plugin with the Myth II tag readers of
[Mandrake](https://github.com/bbeazley/mandrake), an open-source Myth engine,
and lists every tag they refuse. It is a second opinion on our output that
needs no copy of Myth II.

```sh
cargo build --release
target/release/mandrake-check "path/to/converted plugin"      # add --verbose to list passes
./check-stock.sh     # convert TFL's stock tags and check the result (what CI runs)
```

Exit status: 0 all readable tags read, 1 some refused, 2 the file is not a
Myth II plugin Mandrake can open.

## What it catches and what it does not

Mandrake's readers check sizes, versions and that tables fit inside the tag.
Mandrake itself treats a table that runs past the end of a tag as empty; this
checker counts that as a failure for meshes (markers, marker palette) and
geometry (materials, vertices, surfaces). A TFL-sized `mons` (512 bytes rather
than 1024) and a version-7 (TFL) mesh also fail.

Passing here does not mean a tag is right: it does not check what values mean,
and it does not follow references between tags. Only the game can confirm that.

Types with no Mandrake reader (`core`, `ligh`, `lpgr`, `meef`, `meli`, `part`,
`phys`, `arti`, `reva`, `wind` and others) are counted under "no reader".

Mandrake is pinned to one commit in `Cargo.toml`. Mandrake is MIT or
Apache-2.0; see the repository's NOTICE.

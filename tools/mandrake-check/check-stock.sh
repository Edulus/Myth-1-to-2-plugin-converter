#!/usr/bin/env bash
# Convert TFL's stock tags (the copies the website serves, docs/convert/stock/)
# into a Myth II tagset, then read every tag of it with mandrake-check.
# Run from anywhere; needs python3 and cargo. Exit status is mandrake-check's.
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
repo="$(cd "$here/../.." && pwd)"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT

stock="$repo/docs/convert/stock"
cat "$stock"/tags.0 > "$work/TAGS.GOR"
cat "$stock"/artsound.0 "$stock"/artsound.1 "$stock"/artsound.2 "$stock"/artsound.3 > "$work/ARTSOUND.GOR"

(cd "$repo" && python3 -m src tagset --in "$work/TAGS.GOR" --in "$work/ARTSOUND.GOR" \
    --out "$work/stock-sb" --force > /dev/null)

cargo build --release --quiet --manifest-path "$here/Cargo.toml"
"$here/target/release/mandrake-check" "$work/stock-sb"

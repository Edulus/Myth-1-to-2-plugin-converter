"""Convert a ``medi`` (media: water, lava, ice) tag body from TFL to Myth II.

The layout is the same 256 bytes in both games. Mandrake (an open-source Myth
engine, github.com/bbeazley/mandrake) reads TFL's ``medi`` in its TFL
simulation and renderer at the offsets its Myth II reader uses: projectile
groups at 0x18 + 4k (``mandrake-tfl-sim/src/projectiles.rs``,
``media_projectile_group``) and wave amplitude and frequency at 0x68 and 0x6e
(``mandrake-view/src/media.rs``). Read with Myth II's layout
(``mandrake-tag/src/media.rs``), all 14 stock TFL media decode sensibly: the
splash groups, the reflection tint, the waves of the marsh and lava media.

What differs:

* **Empty references.** The local projectile group at 0x64 is ``00000000`` in
  6 of the 14 stock media (``wate``, ``muwa``, ``comw``, ``firw``, ``ice ``,
  ``icwa``), where Myth II writes ``FFFFFFFF`` for none. The same goes for any
  zero projectile-group slot. Same rule as the ``proj`` and ``amso``
  converters: zero references are written as none.
* **Size.** ``firw`` and ``ice `` are 272 bytes; the extra 16 are zero.
  Mandrake's table of TFL tag definitions gives ``medi`` as 256 bytes, as
  Myth II's is. A zero tail is dropped; a tail that is not zero is kept and
  reported.

The differences §33 measured against Magma's copies (many bytes from 26 on)
are inside the projectile-group slots, which Magma renamed, and tuning; they are
not format. Not carried: nothing.
"""

HANDLES = (b"medi",)

SIZE = 256
GROUPS_AT = 0x18
GROUP_SLOTS = 16
LOCAL_GROUP_AT = 0x64
NONE = b"\xff\xff\xff\xff"


def convert(body, context=None):
    """Convert a TFL media body. Returns ``(new_body, warnings)``."""
    if len(body) < SIZE:
        return body, [f"medi body is {len(body)} bytes, less than {SIZE}; left unconverted"]
    warnings = []
    out = bytearray(body[:SIZE])
    tail = body[SIZE:]
    if any(tail):
        out += tail
        warnings.append(
            f"medi body is {len(body)} bytes and its last {len(tail)} are not zero; kept"
        )
    for at in [GROUPS_AT + 4 * k for k in range(GROUP_SLOTS)] + [LOCAL_GROUP_AT]:
        if out[at : at + 4] == bytes(4):
            out[at : at + 4] = NONE
    return bytes(out), warnings

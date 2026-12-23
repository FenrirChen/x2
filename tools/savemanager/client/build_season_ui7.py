"""Use the live server window for the online battle pass. Build after UI6."""
from pathlib import Path
import json
import runpy
import os
import sys
import zipfile
from unittest.mock import patch as env_patch
from .build_date_ui4 import apk, VARIANTS, sha, encode, LIB
from .supplement_reference_resources import assemble

OUT = Path("runtime/season-ui7")
BASE = "6dd76a82d8db189e48de888f13200514005ebdc4b328cd90d39a82d9a17504f0"


def calendar(which):
    with env_patch.dict(os.environ, X2_LOCAL_MOON_DAY_ONE="2026-12-21" if which == "Local" else ""):
        cfg = runpy.run_path("src/x2server/player/season_schedule.py")
    return [cfg[k] for k in ("ANCHOR", "MOON_START", "LEISURE_START")], cfg["DURATION"]


def imm(reg, value):
    return f"mov {reg}, #{value & 65535}; movk {reg}, #{value >> 16}, lsl #16"


def patch(lib, which):
    if not __debug__ or sha(lib) != BASE:
        raise ValueError("Expected UI6 ARM64 with verification enabled")
    raw = bytearray(lib)
    starts, duration = calendar(which)

    def replace(site, old, new):
        expected = encode(old, site)
        code = encode(new, site)
        assert len(code) == len(expected) and raw[site:site+len(code)] == expected, hex(site)
        raw[site:site+len(code)] = code

    def hook(site, old, target, limit, body):
        code = encode(body, target)
        assert target + len(code) <= limit and not any(raw[target:target+len(code)]), hex(site)
        raw[target:target+len(code)] = code
        replace(site, old, f"b #{target}")

    # InitTabData retains the ActivityData pointer in its unused saved x24.
    # GetActivityConfig still supplies the original reward table and identifiers.
    hook(0x185adb4, "bl #0x1334e5c", 0x429ba10, 0x429ba50, """
        bl #0x1324560
        mov x24, xzr
        cbz x0, cfg
        ldr x24, [x0, #0x10]
        cfg: mov x0, x20
        mov w1, w21
        mov x2, xzr
        bl #0x1334e5c
        b #0x185adb8
    """)
    # EndTime stays exclusive for the original CheckBattlePassCanBuy and
    # GetTempRestTime. Missing/inconsistent activity data must remain closed.
    hook(0x185ae34, "str x0, [x19, #0x40]", 0x429ba50, 0x429baa0, """
        str x0, [x19, #0x40]
        cbz x24, closed
        ldp w8, w9, [x24, #0x20]
        cmp w9, w8
        b.le closed
        cmp w8, #0
        b.gt save
        closed: mov w8, wzr
        mov w9, wzr
        save: stp w8, w9, [x0, #0xb8]
        b #0x185ae38
    """)
    # Use the original Unix -> Beijing formatter. The date-only fields show
    # the final playable day, while time-aware pages show midnight precisely.
    for site in (0x1874038, 0x18740f8, 0x1874450, 0x18786a8):
        replace(site, "bl #0x3e513d0", "bl #0x3e514c8")
    for site in (0x18740ec, 0x1874444):
        # Keep the method argument x2 null.
        target = 0x429bbaC if site == 0x18740ec else 0x429bbc0
        hook(site, "ldr x1, [sp, #8]", target, target+16, f"ldr x1, [sp, #8]; sub x1,x1,#1; b #{site+4}")
    # Lobby countdown uses live ActivityData instead of archived ActivityReal.
    replace(0x13d9f64, "bl #0x1334e5c", "bl #0x1324560")
    hook(0x13d9fd0, "cbnz x20, #0x13d9fd8", 0x429baa0, 0x429bad0, """
        cbz x20, empty
        ldr x20, [x20, #0x10]
        cbz x20, empty
        ldrsw x20, [x20, #0x24]
        b #0x13d9fdc
        empty: mov x20, xzr
        b #0x13d9fdc
    """)
    # The shop's ActivityReal row has its own obsolete expiry. Keep the
    # live pass cutoff in an unused local slot, leaving shared table data alone.
    hook(0x1878298, "mov x20, x0", 0x429bad0, 0x429bb00, """
        mov x20, x0
        ldr x8, [x21, #0x40]
        cbz x8, store
        ldr w8, [x8, #0xbc]
        store: str w8, [sp, #8]
        b #0x187829c
    """)
    replace(0x187868c, "ldr w20, [x20, #0x3c]", "ldr w20, [sp, #8]")
    # Shared activity formatter. Only adjust seasonal records, in registers.
    hook(0x133bc48, "add x9, x19, #0x20", 0x429bb00, 0x429bb68, f"""
        ldr w10, [x19, #0x10]
        {imm('w11',74001)}
        sub w10, w10, w11
        cmp w10, #8
        b.hi normal
        ldp w20, w19, [x19, #0x20]
        {imm('w10',1514736000)}
        sub w20, w20, w10
        sub w19, w19, w10
        b #0x133bc80
        normal: add x9, x19, #0x20
        b #0x133bc4c
    """)
    # Inactive milestones have no server row. Use the matching variant's
    # first scheduled window only then. Do not create fake open activities.
    hook(0x133c544, "mov x20, x0", 0x429bec4, 0x429c040, f"""
        mov x20, x0
        {imm('w10',74001)}
        sub w11, w19, w10
        cbz w11, origin
        cmp w11, #3
        b.eq moon
        cmp w11, #6
        b.eq leisure
        b #0x133c548
        leisure:
        {imm('w12',starts[2])}
        b fallback
        moon: {imm('w12',starts[1])}
        b fallback
        origin: {imm('w12',starts[0])}
        fallback: {imm('w13',duration)}
        add w13, w13, w12
        cbz x20, show
        ldr x10, [x20, #0x10]
        cbz x10, show
        ldp w14, w15, [x10, #0x20]
        cmp w15, w14
        b.le show
        mov w12, w14
        mov w13, w15
        show: {imm('w10',1514736000)}
        sub w19, w12, w10
        sub w21, w13, w10
        b #0x133c59c
    """)
    return bytes(raw)


def build(which, signed):
    with zipfile.ZipFile(apk(which, 6)) as old:
        data = patch(old.read(LIB), which)
        target = apk(which, 7)
        if not signed:
            path = OUT / f"{which}.so"
            path.write_bytes(data)
            manifest = OUT / f"{which}.json"
            manifest.write_text(json.dumps({"patches": {LIB: str(path.resolve())}, "additions": {}}))
            target = OUT / f"{which}-unsigned.apk"
            assemble(apk(which, 6), manifest, target)
        with zipfile.ZipFile(target) as new:
            def content(z):
                return {i.filename:(i.file_size,i.CRC) for i in z.infolist()
                        if not i.filename.startswith("META-INF/") and i.filename != LIB}
            assert content(old) == content(new) and new.read(LIB) == data
        print(target, "verified", flush=True)


if __name__ == "__main__":
    OUT.mkdir(exist_ok=True, parents=True)
    for v in VARIANTS:
        if len(sys.argv) == 1 or v in sys.argv or "--signed" in sys.argv:
            build(v, "--signed" in sys.argv)

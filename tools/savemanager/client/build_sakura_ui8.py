"""Adjust only Sakura End live date labels. Keep Unix seconds on the wire."""
import json
import sys
import zipfile
from pathlib import Path
from .build_season_ui7 import apk, VARIANTS, patch as ui7, LIB, encode, imm, assemble

OUT = Path("runtime/sakura-ui8")


def patch(data):
    raw = bytearray(data)
    # UI7's non-season path, plus the short labels under the three buttons.
    # Short2 subtracts 5 hours for the original game-day rollover. Local
    # weekly windows end at midnight, so this gives the final playable date.
    for addr, cave, target, start, end in (
            (0x429bb30, 0x429bf50, 0x133bc80, "w20", "w19"),
            (0x132bc64, 0x429bbd0, 0x132bc9c, "w19", "w21")):
        original = "add x9, x19, #0x20"
        code = encode(f"""
            ldr w10, [x19, #0x10]
            {imm('w11',70052)}
            sub w10, w10, w11
            cmp w10, #2
            b.hi other
            ldp {start}, {end}, [x19, #0x20]
            {imm('w10',1514736000)}
            sub {start}, {start}, w10
            sub {end}, {end}, w10
            b #{target}
            other: {original}
            b #{addr+4}
        """, cave)
        assert len(code) <= 64 and not any(data[cave:cave+len(code)])
        assert data[addr:addr+4] == encode(original, addr)
        raw[cave:cave+len(code)] = code
        raw[addr:addr+4] = encode(f"b #{cave}", addr)
    return bytes(raw)


def expected(which):
    with zipfile.ZipFile(apk(which, 6)) as z:
        return ui7(z.read(LIB), which)

def build(which, signed):
    with zipfile.ZipFile(apk(which, 7)) as old:
        assert __debug__ and old.read(LIB) == expected(which)
        data = patch(old.read(LIB))
        target = apk(which, 8)
        if not signed:
            path = OUT / f"{which}.so"
            path.write_bytes(data)
            manifest = OUT / f"{which}.json"
            manifest.write_text(json.dumps({"patches": {LIB: str(path.resolve())}, "additions": {}}))
            target = OUT / f"{which}-unsigned.apk"
            assemble(apk(which, 7), manifest, target)
        with zipfile.ZipFile(target) as new:
            def content(z):
                return {i.filename:(i.file_size,i.CRC) for i in z.infolist()
                        if not i.filename.startswith("META-INF/") and i.filename != LIB}
            assert content(old) == content(new) and new.read(LIB) == data
        print(target, "verified", flush=True)


if __name__ == "__main__":
    if not __debug__: raise RuntimeError("Verification required")
    OUT.mkdir(exist_ok=True, parents=True)
    for v in VARIANTS:
        if len(sys.argv) == 1 or v in sys.argv or "--signed" in sys.argv:
            build(v, "--signed" in sys.argv)

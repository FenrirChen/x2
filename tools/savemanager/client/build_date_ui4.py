"""Build the online clients from signed UI3. Keep all prior UI changes."""
from pathlib import Path
import json
import sys
import zipfile

from .build_ui_107_115_88 import encode, sha, LIB, VARIANTS

OUT = Path('runtime/date-ui4')
BASE = 'd4c74877f7652380130a746605e0c0e25a328debbfa62a7aac50780478da63d9'
TITLE, MARRIED, CLICK = 0x429bde4, 0x429bd70, 0x429be68


def apk(which, rev=3):
    return Path(f'release/X2-Revival-Moon-Leisure-UI{rev}-{which}-signed.apk')


def patch(original):
    if not __debug__ or sha(original) != BASE:
        raise ValueError('Expected UI3 ARM64 and enabled checks')
    raw = bytearray(original)
    def rule(site, old, target, end, code):
        assert raw[site:site+4] == encode(old, site)
        body = encode(code, target)
        assert target + len(body) <= end and raw[target:target+len(body)] == bytes(len(body))
        raw[target:target+len(body)] = body
        raw[site:site+4] = encode(f'b #{target}', site)
    # SetExOptionButton has already resolved each localized OptionID into menuText.
    # Regular UI.Text still uses Refesh. For TMP titles, resolve the prefab slot
    # just like the original description setter and check its type hierarchy.
    rule(0x1d25ca4, 'ldr w8, [x19, #0x28]', TITLE, CLICK, """
        ldr x8, [x20, #0x28]
        cbnz x8, done
        ldr x0, [x20, #0x10]
        cbz x0, done
        ldr x8, [x20, #0x50]
        cbz x8, done
        adrp x8, #0x5213000
        ldr x8, [x8, #0xce0]
        ldr x1, [x8]
        mov w2, wzr
        mov w3, wzr
        mov x4, xzr
        bl #0x2b6c82c
        cbz x0, done
        adrp x8, #0x51ed000
        ldr x8, [x8, #0xc70]
        ldr x8, [x8]
        cbz x8, done
        ldr x9, [x0]
        ldrb w11, [x9, #0x104]
        ldrb w10, [x8, #0x104]
        cmp w11, w10
        b.lo done
        ldr x9, [x9, #0xb0]
        add x9, x9, x10, lsl #3
        ldur x9, [x9, #-8]
        cmp x9, x8
        b.ne done
        ldr x1, [x20, #0x50]
        mov x2, xzr
        bl #0x1b67298
        done: ldr w8, [x19, #0x28]
        b #0x1d25ca8
    """)
    # OnHandleMarry sets HeroDate.skin before publishing its success event.
    # GetHeroDate looks up exactly this hero. Retain the original level fallback.
    rule(0x1aa53f8, 'adrp x8, #0x52a5000', MARRIED, 0x429bdb4, """
        ldr x8, [x19, #0x18]
        cbz x8, level
        mov x0, x19
        mov w1, w20
        bl #0x1aa4cb0
        cbz x0, level
        ldr w8, [x0, #0x28]
        cmp w8, #1
        b.ne level
        mov w0, #1
        ldp x29, x30, [sp, #0x20]
        ldp x20, x19, [sp, #0x10]
        b #0x1aa5434
        level: adrp x8, #0x52a5000
        b #0x1aa53fc
    """)
    # A queued second click after success must not enter the unmet-conditions
    # branch. All unmarried clicks retain the original checks and server request.
    rule(0x1aaa610, 'bl #0x1aa5558', CLICK, 0x429bec4, """
        bl #0x1aa53bc
        tbz w0, #0, eligible
        ldp x29, x30, [sp, #0x20]
        ldp x20, x19, [sp, #0x10]
        ldp x22, x21, [sp], #0x30
        ret
        eligible: mov x0, x20
        mov w1, w21
        bl #0x1aa5558
        b #0x1aaa614
    """)
    return bytes(raw)


def verify(which, candidate, data):
    with zipfile.ZipFile(apk(which)) as a, zipfile.ZipFile(candidate) as b:
        def content(z):
            return {i.filename:(i.file_size,i.CRC) for i in z.infolist()
                    if not i.filename.startswith('META-INF/') and i.filename != LIB}
        assert content(a) == content(b)
        assert sha(a.read(LIB)) == BASE and b.read(LIB) == data
    print(candidate, 'verified', flush=True)


if __name__ == '__main__':
    from .supplement_reference_resources import assemble
    OUT.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(apk('Local')) as z:
        data = patch(z.read(LIB))
    path = OUT/'ui.so'
    manifest = OUT/'manifest.json'
    if '--signed' not in sys.argv:
        path.write_bytes(data)
        manifest.write_text(json.dumps({'patches':{LIB:str(path)},'additions':{},
                                        'sha256':sha(data)},indent=2))
    for which in VARIANTS:
        if '--signed' in sys.argv:
            verify(which, apk(which,4), data)
        else:
            out = OUT/f'{which}-unsigned.apk'
            assemble(apk(which),manifest,out)
            verify(which,out,data)


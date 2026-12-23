"""Build only the date tab, Amaterasu portrait and quantity button UI fixes.

Run from repository root with python -m tools.savemanager.client.build_ui_107_115_88.
Requires keystone-engine, capstone, UnityPy and unicorn (test only).
"""
import hashlib
import json
from pathlib import Path
import struct
import sys
import zipfile

from keystone import Ks, KS_ARCH_ARM64, KS_MODE_LITTLE_ENDIAN
from . import patch_quantity_max_toggle as quantity

OUT = Path('runtime/ui-107-115-88')
LIB = 'lib/arm64-v8a/libil2cpp.so'
BASE = 'b3c692bdf5f246c794011a6f1193283b38df4d1d42d45594bc197a53e684a503'
DATE = 0x152ff70
ART = 0x1eeaaf8
VARIANTS = ('Local', 'Remote')
ks = Ks(KS_ARCH_ARM64, KS_MODE_LITTLE_ENDIAN)


def encode(code, addr):
    return bytes(ks.asm(code, addr)[0])


def sha(data):
    return hashlib.sha256(data).hexdigest()


def patch(original):
    if sha(original) != BASE or not __debug__:
        raise ValueError('Need the audited dual-season client and enabled checks')
    raw, info = quantity.patch(original)
    buf = bytearray(raw)
    # Share the unused tail of the reserved 512 bytes with the two new UI rules.
    assert len(info['words']) * 4 <= 128
    date_rule = info['cave'] + 128
    art_rule = info['cave'] + 256

    def rule(site, before, dest, code):
        assert buf[site:site+4] == encode(before, site)
        body = encode(code + f'; b #{site+4}', dest)
        assert len(body) <= 128 and buf[dest:dest+len(body)] == bytes(len(body))
        buf[dest:dest+len(body)] = body
        buf[site:site+4] = encode(f'b #{dest}', site)

    # FunctionOpen.ID / OpenLevel. Only substitute the obsolete placeholder.
    # The existing comparison, story checks and individual date rules still run.
    rule(DATE, 'ldr w8, [x20, #0x1c]', date_rule, """
        ldr w8, [x20, #0x1c]
        ldr w9, [x20, #0x10]
        mov w10, #21946
        cmp w9, w10
        b.ne done
        cmp w8, #999
        b.ne done
        mov w8, #1
        done: nop
    """)
    # ExpressionAnimatorManager: retain all normal cleanup and fallback logic.
    # Only 1222601 presents an empty Live2D choice to String.IsNullOrEmpty.
    rule(ART, 'ldr x22, [x21, #0x58]', art_rule, """
        ldr x22, [x21, #0x58]
        ldr w9, [x21, #0x10]
        movz w10, #0xa7c9
        movk w10, #0x12, lsl #16
        cmp w9, w10
        csel x22, xzr, x22, eq
    """)
    allowed = [(i, i+4) for i in (DATE, ART, info['site'])]
    allowed.append((info['cave'], info['cave']+512))
    pos = 0
    for start, end in sorted(allowed):
        assert pos <= start and original[pos:start] == buf[pos:start]
        pos = end
    assert original[pos:] == buf[pos:] and len(buf) == len(original)
    quantity.verify(bytes(buf), info)
    return bytes(buf), info


def emulate(data, info):
    sys.path.insert(0, str(OUT/'deps'))
    from unicorn import Uc, UC_ARCH_ARM64, UC_MODE_ARM
    from unicorn import arm64_const as reg
    cpu = Uc(UC_ARCH_ARM64, UC_MODE_ARM)
    cpu.mem_map(0, (len(data)+4095) & ~4095)
    cpu.mem_write(0, data)
    obj, sp = 0x10000000, 0x10010000
    cpu.mem_map(obj, 0x11000)
    def put(offset, value):
        cpu.mem_write(obj+offset, struct.pack('<I', value))
    count = 0
    for entry in (21945, 21946, 21947, 21907):
        for level in (0, 1, 12, 998, 999, 1000):
            put(0x10, entry)
            put(0x1c, level)
            cpu.reg_write(reg.UC_ARM64_REG_X20, obj)
            cpu.emu_start(DATE, DATE+4, count=24)
            assert cpu.reg_read(reg.UC_ARM64_REG_PC) == DATE+4
            assert cpu.reg_read(reg.UC_ARM64_REG_W8) == (1 if (entry, level)==(21946,999) else level)
            count += 1
    for skin in (1222600,1222601,1222602,1221005,1026):
        for resource in (0, 0x123456789):
            put(0x10, skin)
            cpu.mem_write(obj+0x58, struct.pack('<Q', resource))
            cpu.reg_write(reg.UC_ARM64_REG_X21, obj)
            cpu.emu_start(ART, ART+4, count=24)
            assert cpu.reg_read(reg.UC_ARM64_REG_PC) == ART+4
            assert cpu.reg_read(reg.UC_ARM64_REG_X22) == (0 if skin==1222601 else resource)
            count += 1
    assert info['set_num'] == 24017552
    for low in (0,1,3):
        for high in (3,10,999,1000,9999):
            for start in (low,high-1,high,high+1):
                put(0x10, start)
                put(0x20, high)
                put(0x24, low)
                cpu.reg_write(reg.UC_ARM64_REG_SP, sp)
                cpu.reg_write(reg.UC_ARM64_REG_X0, obj)
                cpu.emu_start(info['site'], info['set_num'], count=50)
                assert cpu.reg_read(reg.UC_ARM64_REG_PC) == info['set_num']
                assert cpu.reg_read(reg.UC_ARM64_REG_SP) == sp
                assert cpu.reg_read(reg.UC_ARM64_REG_X0) == obj
                assert cpu.reg_read(reg.UC_ARM64_REG_W1) == (low if start>=high else min(999,high))
                count += 1
    return count


def baseline(variant):
    return Path(f'release/X2-Revival-Moon-Leisure-{variant}-signed.apk')


def verify(variant, candidate, expected):
    def entries(z):
        return {i.filename:(i.file_size,i.CRC) for i in z.infolist() if not i.filename.startswith('META-INF/')}
    with zipfile.ZipFile(baseline(variant)) as old, zipfile.ZipFile(candidate) as new:
        a,b = entries(old),entries(new)
        assert a.keys()==b.keys() and [k for k in a if a[k]!=b[k]] == [LIB]
        assert new.read(LIB)==expected
        config='assets/42c44a368fc3544296d1e717a485b306.ab'
        assert old.read(config)==new.read(config)
        print(variant, len(a), 'verified; only native UI changes',flush=True)


if __name__ == '__main__':
    OUT.mkdir(parents=True, exist_ok=True)
    if '--signed' in sys.argv:
        # Recompute from the signed baseline after signing removes staging files.
        with zipfile.ZipFile(baseline('Local')) as apk:
            expected, _ = patch(apk.read(LIB))
        for variant in VARIANTS:
            verify(variant, Path(f'release/X2-Revival-Moon-Leisure-UI3-{variant}-signed.apk'), expected)
    else:
        from .supplement_reference_resources import assemble
        with zipfile.ZipFile(baseline('Local')) as apk:
            new, info = patch(apk.read(LIB))
        cases = emulate(new,info)
        print('ARM64 checks:',cases,sha(new),flush=True)
        (OUT/'ui.so').write_bytes(new)
        manifest = OUT/'manifest.json'
        manifest.write_text(json.dumps({'patches':{LIB:str(OUT/'ui.so')}, 'additions':{},
            'changes':[107,115,88],'checks':cases,'sha256':sha(new)},indent=2),encoding='utf8')
        for variant in VARIANTS:
            with zipfile.ZipFile(baseline(variant)) as apk:
                assert sha(apk.read(LIB))==BASE
            unsigned = OUT/f'{variant}-unsigned.apk'
            assemble(baseline(variant),manifest,unsigned)
            verify(variant,unsigned,new)

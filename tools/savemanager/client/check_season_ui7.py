"""Emulate the UI7 calendar branches with the UI6 activity object layout."""
import struct
import zipfile
from datetime import datetime, timedelta, timezone
import sys
from pathlib import Path
sys.path.append(str(Path(__file__).resolve().parents[3] / 'runtime/ui-107-115-88/deps'))
from unicorn import Uc, UC_ARCH_ARM64, UC_MODE_ARM
from unicorn import arm64_const as r
from .build_season_ui7 import apk, patch, LIB, calendar, VARIANTS


def check(which):
    with zipfile.ZipFile(apk(which, 6)) as z:
        data = patch(z.read(LIB), which)
    uc = Uc(UC_ARCH_ARM64, UC_MODE_ARM)
    uc.mem_map(0, 0x5800000)
    uc.mem_write(0, data)
    info, activity, bp, module, stack = range(0x5600000, 0x5605000, 0x1000)
    uc.reg_write(r.UC_ARM64_REG_SP, stack)
    def reg(i):
        return getattr(r, f'UC_ARM64_REG_X{i}')
    def run(pc, end, **regs):
        for k,v in regs.items():
            uc.reg_write(reg(int(k[1:])), v)
        uc.emu_start(pc, end, count=100)
        assert uc.reg_read(r.UC_ARM64_REG_PC) == end, hex(pc)
    def read(i):
        return uc.reg_read(reg(i))
    starts, duration = calendar(which)
    epoch = 1514736000
    tz = timezone(timedelta(hours=8))
    uc.mem_write(info+16, struct.pack('<Q', activity))
    for aid, start in zip((74001,74004,74007), starts):
        end = start + duration
        uc.mem_write(activity+16, struct.pack('<I',aid))
        for shift in (0, 86400):
            a, b = start+shift, end+shift
            uc.mem_write(activity+32, struct.pack('<II',a,b))
            run(0x185ae34,0x185ae38,x0=bp,x19=module,x24=activity)
            assert struct.unpack('<II',uc.mem_read(bp+184,8)) == (a,b)
            for now in (a,b-1,b,b+1):
                run(0x185f9c8,0x185f9d4,x0=now,x20=b)
                assert read(0) == int(now<b)
            run(0x133bc48,0x133bc80,x19=activity,x8=activity)
            assert (read(20),read(19)) == (a-epoch,b-epoch)
            run(0x13d9fd0,0x13d9fdc,x20=info)
            assert read(20)==b
            for obj, expect in [(0,start),(info,a)]:
                run(0x133c544,0x133c59c,x19=aid,x0=obj)
                assert read(19)==expect-epoch and read(21)==expect+duration-epoch
            uc.mem_write(stack+8,struct.pack('<Q',b))
            for pc in (0x18740ec,0x1874444):
                run(pc,pc+4)
                assert read(1)==b-1
            run(0x1878298,0x187829c,x21=module)
            run(0x187868c,0x1878690)
            assert read(20)==b
        print(which, aid, datetime.fromtimestamp(start,tz).date(),datetime.fromtimestamp(end-1,tz).date())
    run(0x185ae34,0x185ae38,x0=bp,x19=module,x24=0)
    assert not any(uc.mem_read(bp+184,8))
    run(0x133c544,0x133c548,x0=info,x19=70052)
    assert read(20)==info
    uc.mem_write(activity+16,struct.pack('<I',70052))
    run(0x133bc48,0x133bc4c,x19=activity,x8=activity)
    assert read(9)==activity+32


if __name__ == "__main__":
    for variant in VARIANTS:
        check(variant)

"""Exercise date UI4 ARM64 branches with isolated UI/game service stubs."""
import json
import struct
import zipfile
from pathlib import Path

from unicorn import Uc, UC_ARCH_ARM64, UC_MODE_ARM, UC_HOOK_CODE
from unicorn import arm64_const as r
from .build_date_ui4 import apk, patch, LIB


def main():
    with zipfile.ZipFile(apk("Local")) as z:
        data = patch(z.read(LIB))
    uc = Uc(UC_ARCH_ARM64, UC_MODE_ARM)
    uc.mem_map(0, 0x5800000)
    uc.mem_write(0, data)
    def put(addr, n):
        uc.mem_write(addr, struct.pack("<Q", n))
    def reg(n):
        return uc.reg_read(r.UC_ARM64_REG_X0+n)
    def setreg(n, v):
        uc.reg_write(r.UC_ARM64_REG_X0+n, v)
    def run(start, stop):
        uc.reg_write(r.UC_ARM64_REG_SP, 0x5700000)
        uc.reg_write(r.UC_ARM64_REG_LR, stop)
        uc.emu_start(start, stop, count=180)
        assert uc.reg_read(r.UC_ARM64_REG_PC) == stop
    def stub(uc, pc, size, _):
        if pc == 0x1aa4cb0:
            assert reg(1) == hero
            setreg(0, cached)
        elif pc == 0x1aa543c:
            assert reg(1) == hero
            setreg(0, level)
        elif pc == 0x2b6c82c:
            assert reg(1) == 0x5600410
            setreg(0, component)
        elif pc == 0x1b67298:
            titles.append((reg(0),reg(1)))
        else:
            return
        uc.reg_write(r.UC_ARM64_REG_PC, uc.reg_read(r.UC_ARM64_REG_LR))
    uc.hook_add(UC_HOOK_CODE, stub)
    put(0x55785ff, 1)
    put(0x52a5040, 0x5600200)
    put(0x5600200, 0x5600210)
    put(0x5600018, 0x5600300)
    put(0x5600020, 19)
    catalog = json.loads(Path("src/x2server/data/favor_date_catalog.json").read_text("utf8"))
    heroes = list(map(int, catalog["by_hero"]))
    assert len(heroes) == 25
    for hero in heroes:
        for level, cached, skin, expected in [(19,0,0,0),(19,0x5600100,0,0),
                (19,0x5600100,1,1),(20,0,0,1),(20,0x5600100,0,1)]:
            put(0x5600128,skin)
            setreg(0,0x5600000)
            setreg(1,hero)
            run(0x1aa53bc,0x5701000)
            assert reg(0) == expected
            # OnClickMarry preserves the caller's stack and skips duplicate taps.
            put(0x5700028,0x5701000)
            setreg(0,0x5600000)
            setreg(1,hero)
            setreg(20,0x5600000)
            setreg(21,hero)
            run(0x1aaa610,0x5701000 if expected else 0x1aa5558)
            if expected:
                assert uc.reg_read(r.UC_ARM64_REG_SP) == 0x5700030
            else:
                assert reg(0)==0x5600000 and reg(1)==hero
    put(0x5213ce0,0x5600400)
    put(0x5600400,0x5600410)
    put(0x51edc70,0x5600500)
    put(0x5600500,0x5601600)
    put(0x5600700,0x5600800)
    put(0x5600800+0xb0,0x5601900)
    put(0x5601600+0x104,1)
    put(0x5600800+0x104,2)
    put(0x5600a10,0x5600b00)
    setreg(19,0x5600c00)
    setreg(20,0x5600a00)
    for name in range(1830246,1830250):
        put(0x5600a50,name)
        for component, legacy, parent in [(0,0,0),(0x5600700,1,0),(0x5600700,0,0),(0x5600700,0,0x5601600)]:
            titles = []
            put(0x5600a28,legacy)
            put(0x5601900,parent)
            run(0x1d25ca4,0x1d25ca8)
            assert titles == ([(component,name)] if parent else [])
    print("25 heroes x 5 marriage states and 4 map titles x 4 component states passed")


if __name__ == "__main__":
    main()


"""Exercise all lobby season switches on UI5. Requires Unicorn."""
from unicorn import Uc,UC_ARCH_ARM64,UC_MODE_ARM,UC_HOOK_CODE
from unicorn import arm64_const as r
import struct
import zipfile
from tools.savemanager.client.build_hall_ui5 import apk, load, ENTRY
def main():
    with zipfile.ZipFile(apk('Local',5)) as z:
     page=load(z.read(ENTRY))
     data=z.read('lib/arm64-v8a/libil2cpp.so')
    active={i:page.objects[i].read().m_IsActive for i in (96,30,137,17)}
    cpu=Uc(UC_ARCH_ARM64, UC_MODE_ARM)
    cpu.mem_map(0,0x5800000)
    cpu.mem_write(0,data)
    cpu.mem_write(0x5700260,struct.pack('<QQQ',96,30,137))
    def hook(cpu,address,size,user):
     if address==0x2d25ae4:
      cpu.reg_write(r.UC_ARM64_REG_PC,cpu.reg_read(r.UC_ARM64_REG_LR))
     if address==0x202f048:
      active[cpu.reg_read(r.UC_ARM64_REG_X1)]=bool(cpu.reg_read(r.UC_ARM64_REG_W2))
      cpu.reg_write(r.UC_ARM64_REG_PC,cpu.reg_read(r.UC_ARM64_REG_LR))
    cpu.hook_add(UC_HOOK_CODE,hook)
    for season in (2,3,1,3,2,1):
     cpu.reg_write(r.UC_ARM64_REG_X19,0x5700000)
     cpu.reg_write(r.UC_ARM64_REG_SP,0x5701000)
     cpu.reg_write(r.UC_ARM64_REG_W0,season)
     cpu.emu_start(0x13d9ab4,0,count=120)
     shown=[page.objects[k].read().m_Name for k in active if active[k]]
     print(season,shown)
     assert shown==['BattlePass'+str(season)]


if __name__ == "__main__":
    main()

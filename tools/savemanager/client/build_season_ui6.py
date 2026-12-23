"""Repair null Moon UI backgrounds without importing code or server settings."""
import copy
import json
from pathlib import Path
import struct
import sys
import zipfile
from .build_date_ui4 import apk, VARIANTS
from .patch_moon_season import DATA, load, assemble, BACKGROUND

OUT = Path("runtime/season-ui6")
# Null decorative images would otherwise draw opaque white rectangles.
FIX = {
    "e490f160341d6be46b0a5bfc1a02335a": {635: BACKGROUND, 681: None},
    "6b55d27d2ac93ae488194262a4a92e04": {3476: BACKGROUND},
    "805420050985d9943a89cbfa5b06f43b": {
        423: "0b8704609030f844b97b9f0a7ab88d42", 452: "6d8b5d6f899a5614985d7973b024d958"},
    # The voucher tab belongs to DailyTask, separate from the progress panel.
    # Reuse common panel art without the next season's character illustration.
    "0960e8810208f4240abdf97551d05358": {
        4353: None, 4983: "8bed71be469a1234baa1637079f08b18",
        5182: "3478553b96203504f8ceac75a7d458df"},
    "bb36733fc9bca094d83c86938799c403": {
        1156: BACKGROUND, 994: None, 991: "73eab8831e3c2df459f281f03d72133c",
        1073: "825ebee90b9e7344d8e6ae75e7744533", 1102: "825ebee90b9e7344d8e6ae75e7744533"},
}


def fix(z, key):
    page = load(z.read(DATA+key))
    before = {i:o.get_raw_data() for i,o in page.objects.items()}
    for i, asset in FIX[key].items():
        raw = bytearray(before[i])
        assert len(raw)==292 and struct.unpack_from("<i",raw,20)[0]==1947
        assert raw[196:208]==bytes(12) and raw[12] and not raw[60]
        if asset:
            sprite = load(z.read(DATA+asset)).objects[2]
            assert sprite.type.name == "Sprite"
            if asset == BACKGROUND:
                assert sprite.read().m_Name == "Season1BG"
            if not any(e.path == asset for e in page.externals):
                e = copy.copy(page.externals[0])
                e.path,e.guid,e.type,e.temp_empty = asset,bytes(16),0,""
                page.externals.append(e)
            fid = next(j for j,e in enumerate(page.externals,1) if e.path==asset)
            struct.pack_into("<iq",raw,196,fid,2)
        else:
            raw[12]=0
        page.objects[i].set_raw_data(bytes(raw))
    result=page.save()
    check=load(result)
    assert {i for i,o in check.objects.items() if before[i]!=o.get_raw_data()}==set(FIX[key])
    for i,asset in FIX[key].items():
        raw=check.objects[i].get_raw_data()
        fid,pid=struct.unpack_from("<iq",raw,196)
        assert (pid==2 and check.externals[fid-1].path==asset) if asset else not raw[12]
    return result


def main():
    if not __debug__:
        raise ValueError("Verification required")
    OUT.mkdir(exist_ok=True,parents=True)
    for v in VARIANTS:
        with zipfile.ZipFile(apk(v,5)) as z:
            expected={DATA+k:fix(z,k) for k in FIX}
            dest=apk(v,6)
            if "--signed" not in sys.argv:
                patches={}
                for name,blob in expected.items():
                    path=OUT/Path(name).name
                    path.write_bytes(blob)
                    patches[name]=str(path.resolve())
                manifest=OUT/"manifest.json"
                manifest.write_text(json.dumps(dict(patches=patches,additions={})))
                dest=OUT/f"{v}-unsigned.apk"
                assemble(apk(v,5),manifest,dest)
            with zipfile.ZipFile(dest) as out:
                def index(archive):
                    return {i.filename:(i.file_size,i.CRC) for i in archive.infolist()
                            if not i.filename.startswith("META-INF/")}
                a,b=index(z),index(out)
                assert a.keys()==b.keys() and {n for n in a if a[n]!=b[n]}==set(expected)
                assert all(out.read(n)==data for n,data in expected.items())
                print(dest,"verified",flush=True)


if __name__=="__main__":
    main()

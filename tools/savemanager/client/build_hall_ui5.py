"""Remove the duplicate lobby overlay from both UI4 variants."""
import json
from pathlib import Path
import zipfile
from .patch_moon_season import DATA, HALL, assemble, load, sprite
from .build_date_ui4 import apk, VARIANTS

ENTRY = DATA + HALL
OUT = Path("runtime/hall-ui5")


def fix(blob):
    page = load(blob)
    objects = page.objects
    before = {i: obj.get_raw_data() for i, obj in objects.items()}
    # MainPage.RefreshBattlePassIcon selects mIconSeason, 2 and 3 only.
    # The legacy fourth image repeats the third but never receives a toggle.
    assert sprite(page, 610) == sprite(page, 715) == ("9ed7b154a3f61e041909ace36105205b", 2)
    for node, name, component in [(17, "BattlePass4", 610), (137, "BattlePass3", 715)]:
        obj = objects[node].read()
        assert obj.m_Name == name and component in [c.component.path_id for c in obj.m_Component]
    if not objects[17].read().m_IsActive:
        return blob
    tree = objects[17].read_typetree()
    tree["m_IsActive"] = False
    objects[17].save_typetree(tree)
    result = page.save()
    check = load(result).objects
    assert before.keys() == check.keys()
    assert {i for i in before if before[i] != check[i].get_raw_data()} == {17}
    assert not check[17].read().m_IsActive
    return result


def verify(which, target):
    def index(z):
        return {i.filename:(i.CRC,i.file_size) for i in z.infolist()
                if not i.filename.startswith("META-INF/")}
    with zipfile.ZipFile(apk(which,4)) as old, zipfile.ZipFile(target) as new:
        a,b = index(old), index(new)
        assert a.keys()==b.keys() and {i for i in a if a[i]!=b[i]} == {ENTRY}
        assert new.read(ENTRY)==fix(old.read(ENTRY))
    print(target, "verified", flush=True)


if __name__ == "__main__":
    import sys
    if not __debug__:
        raise RuntimeError("Enable verification assertions")
    OUT.mkdir(exist_ok=True,parents=True)
    for which in VARIANTS:
        if "--signed" in sys.argv:
            verify(which, apk(which,5))
            continue
        with zipfile.ZipFile(apk(which,4)) as old:
            patched = fix(old.read(ENTRY))
            assert fix(patched)==patched
        path = OUT / (which+"-hall")
        path.write_bytes(patched)
        manifest = OUT / (which+".json")
        manifest.write_text(json.dumps({"patches":{ENTRY:str(path.resolve())},"additions":{}}))
        target = OUT / (which+"-unsigned.apk")
        assemble(apk(which,4),manifest,target)
        verify(which,target)


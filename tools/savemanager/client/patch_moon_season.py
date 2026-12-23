"""Restore Moon and Leisure visuals on the shared screens changed for Origin, using original assets."""
import argparse
import copy
import json
from pathlib import Path
import struct
import zipfile

from tools.savemanager.client.patch_origin_chapter_tab import MOON, ORIGIN, PAGE, TITLE_PARTS
from tools.savemanager.client.supplement_reference_resources import DATA, UnityPy, assemble

HALL = '9304d53c5454c1f47a6b96089eae2240'
FARM = 'a5a8dddd9451d0a4d8547a165ea974da'
BACKGROUND = '5f64cb3bf1b7dae4697f5b6a61390424'
HALL_IMAGES = (572, 569, 584, 612, 623, 721, 856, 857)


def load(blob):
    return next(iter(UnityPy.load(blob).files.values()))


def sprite(page, pid):
    raw = page.objects[pid].get_raw_data()
    assert len(raw) == (236 if pid in (572, 610, 715) else 292)
    file_id, path_id = struct.unpack_from('<iq', raw, 196)
    assert 0 < file_id <= len(page.externals)
    return page.externals[file_id - 1].path, path_id


def prepare(apk, original, output, *, include_leisure=False):
    output.mkdir(parents=True, exist_ok=True)
    patches, audit = {}, {}
    with zipfile.ZipFile(apk) as archive:
        assets = {}

        def image(pid, asset, target, template=None):
            if asset not in assets:
                assets[asset] = load(archive.read(DATA + asset))
            obj = assets[asset].objects[target]
            assert obj.type.name == 'Sprite'
            if asset == BACKGROUND:
                assert obj.read().m_Name == 'Season1BG'
            fid = next((i for i, e in enumerate(page.externals, 1) if e.path == asset), None)
            if fid is None:
                entry = copy.copy(page.externals[0])
                entry.path, entry.guid, entry.type, entry.temp_empty = asset, bytes(16), 0, ''
                page.externals.append(entry)
                fid = len(page.externals)
            raw = bytearray(before[pid])
            assert len(raw) == (236 if pid in (572, 610, 715) else 292)
            if template is not None:
                raw[12], raw[60] = template[12], template[60]
            else:
                raw[60] = 0
            struct.pack_into('<iq', raw, 196, fid, target)
            page.objects[pid].set_raw_data(bytes(raw))
            expected[pid] = (asset, target)

        for key in (HALL, PAGE, FARM):
            name = DATA + key
            source = load((original / name).read_bytes())
            page = load(archive.read(name))
            before = {pid: obj.get_raw_data() for pid, obj in page.objects.items()}
            expected = {}
            extra = set()
            if key == HALL:
                # Retain the native branch selector. BattlePass1 stays on Origin.
                assert sprite(page, 572) == (ORIGIN, 75)
                for pid in HALL_IMAGES:
                    asset, target = sprite(source, pid)
                    assert asset == MOON
                    image(pid, asset, target, source.objects[pid].get_raw_data())
                if include_leisure:
                    for pid in (610, 715):
                        assert sprite(page, pid) == (ORIGIN, 75)
                        asset, target = sprite(source, pid)
                        assert (asset, target) == ('9ed7b154a3f61e041909ace36105205b', 2)
                        image(pid, asset, target, source.objects[pid].get_raw_data())
                    # Native Leisure pages already contain the four-part title.
                    for digest, parts in (
                            ('5151247a09d00a24bad78dafbe681c9c', (3875, 3109, 3425, 3350)),
                            ('8fe7989e65dc79d4bb4d04001722b61b', (604, 509, 783, 727))):
                        blob = archive.read(DATA + digest)
                        assert blob == (original / (DATA + digest)).read_bytes()
                        leisure = load(blob)
                        for pid, part in zip(parts, (10, 11, 8, 6), strict=True):
                            assert sprite(leisure, pid) == ('b37d4be4c0a1fd04db7011f81422271c', part)
            elif key == PAGE:
                assert sprite(page, 3898) == (ORIGIN, 52)
                for pid, target in TITLE_PARTS.items():
                    assert sprite(source, pid) == (MOON, target)
                    image(pid, MOON, target, source.objects[pid].get_raw_data())
                rect = page.objects[2427].read_typetree()
                assert rect['m_GameObject']['m_PathID'] == 574
                rect['m_SizeDelta'] = source.objects[2427].read_typetree()['m_SizeDelta']
                page.objects[2427].save_typetree(rect)
                extra.add(2427)
                for rid in (1118, 1160):
                    pid = page.objects[rid].read_typetree()['m_GameObject']['m_PathID']
                    tree = page.objects[pid].read_typetree()
                    assert tree['m_Name'].startswith('ui_yuexiang_')
                    tree['m_IsActive'] = source.objects[pid].read().m_IsActive
                    assert tree['m_IsActive']
                    page.objects[pid].save_typetree(tree)
                    extra.add(pid)
                image(3450, BACKGROUND, 2)
            else:
                for pid in (422, 431):
                    image(pid, *sprite(source, pid), source.objects[pid].get_raw_data())
                # Keep the injected node so existing references remain valid.
                tree = page.objects[434].read_typetree()
                assert tree['m_Name'] == 'OriginParadoxTitle'
                tree['m_IsActive'] = False
                page.objects[434].save_typetree(tree)
                extra.add(434)
            blob = page.save()
            checked = load(blob)
            assert set(checked.objects) == set(before)
            changed = {pid for pid in before if before[pid] != checked.objects[pid].get_raw_data()}
            assert changed <= set(expected) | extra
            for pid, ref in expected.items():
                assert sprite(checked, pid) == ref and checked.objects[pid].get_raw_data()[12] == 1
            target = output / key
            target.write_bytes(blob)
            patches[name] = str(target.resolve())
            audit[key] = sorted(changed)
    manifest = output / 'manifest.json'
    manifest.write_text(json.dumps(dict(patches=patches, additions={}, changed=audit), indent=2), 'utf8')
    print(audit, flush=True)
    return manifest


def validate(baseline, candidate, manifest):
    patches = json.loads(manifest.read_text('utf8'))['patches']
    with zipfile.ZipFile(baseline) as old, zipfile.ZipFile(candidate) as new:
        def entries(z):
            return {i.filename: (i.CRC, i.file_size) for i in z.infolist()
                    if not i.filename.startswith('META-INF/')}
        a, b = entries(old), entries(new)
        assert a.keys() == b.keys()
        assert {key for key in a if a[key] != b[key]} == set(patches)
        for name, target in patches.items():
            assert new.read(name) == Path(target).read_bytes()
        print('Verified', len(a), 'entries excluding signing metadata, 3 modified pages')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('baseline', type=Path)
    parser.add_argument('original', type=Path, help='Extracted original APK root')
    parser.add_argument('output', type=Path)
    parser.add_argument('--include-leisure', action='store_true')
    args = parser.parse_args()
    plan = prepare(args.baseline, args.original, args.output, include_leisure=args.include_leisure)
    label = 'Moon-Leisure' if args.include_leisure else 'Moon'
    unsigned = args.output / f'{label}-Remote-unsigned.apk'
    assemble(args.baseline, plan, unsigned)
    validate(args.baseline, unsigned, plan)

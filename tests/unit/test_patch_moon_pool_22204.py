import importlib.util
import struct
import sys
from pathlib import Path

import pytest

TOOL = Path(__file__).resolve().parents[2] / "tools" / "patch_moon_pool_22204.py"
SPEC = importlib.util.spec_from_file_location("patch_moon_pool_22204", TOOL)
assert SPEC is not None and SPEC.loader is not None
sys.path.insert(0, str(TOOL.parent))
patch = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = patch
SPEC.loader.exec_module(patch)


def encode_field(number, value):
    if isinstance(value, str):
        raw = value.encode("utf-8")
        return patch._varint(number << 3 | 2) + patch._varint(len(raw)) + raw
    return patch._field(number, value)


def make_row(*fields):
    return b"".join(encode_field(number, value) for number, value in fields)


def row_22204():
    return make_row(
        (1, 22204), (2, 5), (15, 1211024),
        (31, "UIAltas/Draw/GuangGaoTu_Cover401"),
        (32, "Draw/ChouJiang_Tab401"),
        (33, 4310042),
        (34, "UIAltas/Draw/MainSceneAD_Cover401"),
        (35, 1211024), (37, 100), (38, 1),
    )


def test_varint_and_field_encoding_are_readable():
    for value in (0, 1, 127, 128, 22204, 1211024, 1 << 20):
        encoded = patch._varint(value)
        back, position = patch.read_varint(encoded, 0)
        assert back == value and position == len(encoded)
    assert patch._field(35, 1211024) == patch._varint(35 << 3) + patch._varint(1211024)


def test_draw_param_row_switches_all_three_art_fields_to_229():
    row = row_22204()
    patched, description = patch.edit_draw_param_row(row)
    assert len(patched) == len(row)
    fields = {field.field: field for field in patch._fields(patched)}
    assert fields[31].value == b"UIAltas/Draw/GuangGaoTu_Cover229"
    assert fields[32].value == b"Draw/ChouJiang_Tab229"
    assert fields[34].value == b"UIAltas/Draw/MainSceneAD_Cover229"
    assert fields[15].value == 1211024 and fields[35].value == 1211024
    assert [f.field for f in patch._fields(patched)] == [f.field for f in patch._fields(row)]
    assert "f31" in description and "f32" in description and "f34" in description
    with pytest.raises(patch.PatchError, match="is not"):
        patch.edit_draw_param_row(patched)


def test_draw_param_row_rejects_a_row_still_mixing_other_art():
    fields = [f for f in patch._fields(row_22204())]
    assert [f.field for f in fields if f.field in (31, 32, 34)] == [31, 32, 34]
    broken = make_row((1, 22204), (31, "UIAltas/Draw/GuangGaoTu_Cover217"))
    with pytest.raises(patch.PatchError, match="f31"):
        patch.edit_draw_param_row(broken)


def test_quad_mesh_matches_the_verified_texture_orientation():
    data = patch.quad_mesh(220.0, 68.0)
    assert len(data) == 80
    vertices = [struct.unpack("<fffff", data[i * 20:i * 20 + 20]) for i in range(4)]
    assert [(round(v[0], 3), round(v[1], 3), round(v[3], 3), round(v[4], 3))
            for v in vertices] == [
        (-1.1, 0.34, 0.0, 1.0), (1.1, 0.34, 1.0, 1.0),
        (-1.1, -0.34, 0.0, 0.0), (1.1, -0.34, 1.0, 0.0)]
    assert patch.QUAD_INDEX_BUFFER == [0, 0, 1, 0, 2, 0, 2, 0, 1, 0, 3, 0]


def test_hashed_render_key_is_stable_and_distinct():
    first = patch.hashed_render_key(patch.TAB_KEY)
    assert len(first) == 4 and all(isinstance(word, int) for word in first)
    assert first == patch.hashed_render_key("uialtas/altas/draw")
    assert first != patch.hashed_render_key("uialtas/draw/guanggaotu_cover229")
    assert patch.TAB_KEY == patch.TAB_KEY.lower()


def test_new_atlas_path_ids_skip_used_ids():
    assert patch.pick_new_path_ids([type("O", (), {"path_id": i})() for i in range(1, 61)]) == (1000, 1001)
    used = [type("O", (), {"path_id": i})() for i in range(1, 61)] + [
        type("O", (), {"path_id": 1000})(), type("O", (), {"path_id": 1001})()]
    assert patch.pick_new_path_ids(used) == (1002, 1003)


def test_append_group_entries_keeps_the_existing_group_at_its_block_end():
    container = [
        ("uialtas/altas/constellation", {"m_FileID": 1, "m_PathID": 1}),
        ("uialtas/altas/draw", {"m_FileID": 2, "m_PathID": 10}),
        ("uialtas/altas/draw", {"m_FileID": 2, "m_PathID": 11}),
        ("uialtas/altas/draw_1", {"m_FileID": 3, "m_PathID": 12}),
    ]
    updated, position = patch.append_group_entries(container, "uialtas/altas/draw", 2, (1002, 1003))
    assert position == 3
    keys = [name for name, _ in updated]
    assert keys == sorted(keys)
    assert [v["m_PathID"] for name, v in updated if name == "uialtas/altas/draw"] == [10, 11, 1002, 1003]
    assert len(container) == 4  # input list is not mutated


def test_append_group_entries_rejects_missing_or_misplaced_groups():
    with pytest.raises(patch.PatchError, match="no 'uialtas/altas/draw'"):
        patch.append_group_entries([("a", {"m_FileID": 1, "m_PathID": 1})], "uialtas/altas/draw", 1, (2, 3))
    misplaced = [
        ("uialtas/altas/draw", {"m_FileID": 1, "m_PathID": 1}),
        ("uialtas/altas", {"m_FileID": 1, "m_PathID": 2}),
    ]
    with pytest.raises(patch.PatchError, match="not followed by a greater key"):
        patch.append_group_entries(misplaced, "uialtas/altas/draw", 1, (2, 3))


def test_split_and_build_array_are_inverse():
    entries = [(22204, row_22204()), (22229, make_row((1, 22229), (2, 0)))]
    plain = bytearray(len(entries).to_bytes(4, "little"))
    for key, _ in entries:
        plain += patch._varint(1 << 3) + patch._varint(key)
    for _, row in entries:
        plain += b"\x12" + patch._varint(len(row)) + row
    count, keys, rows, spans, keys_end = patch.split_array(bytes(plain))
    assert count == 2 and keys == [22204, 22229]
    assert rows == [row for _, row in entries]
    assert spans == sorted(spans)
    assert patch.build_array(bytes(plain), keys_end, rows) == bytes(plain)


def test_bundled_tab_art_has_the_published_size():
    path = patch.DEFAULT_ART_DIR / patch.TAB_FILE
    assert path.is_file()
    assert patch.read_png_size(path) == patch.TAB_SIZE == (220, 68)

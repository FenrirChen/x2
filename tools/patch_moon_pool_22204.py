"""Fix the bait-and-switch cover art of limited pool 22204 (霍德尔 / 月神池).

The official client ships pool 22204 (限定抽奖, limitItem 1211024 霍德尔) with
the three art fields copied from pool 22401 (斩念源氏 / 逆位):

    f31 drawing   UIAltas/Draw/GuangGaoTu_Cover401
    f32 drawing2  Draw/ChouJiang_Tab401
    f34 adDrawing UIAltas/Draw/MainSceneAD_Cover401

The same hero already has a proper UP pool, 22229 (天命许愿池), whose art is
present in the reference APK: `GuangGaoTu_Cover229` (暗默黑暗 / 黑暗之神) and
`MainSceneAD_Cover229`.  Its tab sprite `ChouJiang_Tab229` is named by DrawParam
22229 but missing from the Draw atlas, so 22229 itself also paints without a tab.

This build-time tool (read-only on the input APK):

  A. DrawParam 22204: rewrite f31/f32/f34 to the 229 art paths.  All three
     replacements keep the exact byte length (401 -> 229), so the row and the
     encrypted TextAsset framing stay unchanged.
  B. Draw atlas `83629c10…`: append a Texture2D + Sprite `ChouJiang_Tab229`
     (220x68 RGBA32, quad mesh).  Path ids are chosen as the first two free ids
     >= 1000, so a carrier already patched with Tab702 (1000/1001) is safe.
  C. `globalgamemanagers` ResourceManager container: append the two new atlas
     objects to the existing `uialtas/altas/draw` group.  Keys stay lowercase
     and strictly sorted; `m_FileID` is resolved from the existing group entries
     whose external path is the Draw atlas, never hard-coded.

Cover229 / MainSceneAD_Cover229 are already present in the container and are
not modified.  The bundled `tab229_220x68.png` is a 220x68 crop of the official
`GuangGaoTu_Cover229` (680,80)-(1080,200) scaled to size; it matches the official
tab layout and is also picked up by pool 22229's DrawParam row.

    python tools/patch_moon_pool_22204.py --apk <reference.apk> --output <dir>

The output directory holds files named after their zip entry plus `.bin`,
`patches.json` and `audit.json`.  Replace the entries, then re-sign with the
local development key; this tool never signs or installs anything.
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import struct
import sys
import zipfile
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
sys.path.insert(0, str(TOOLS / "analysis"))
from _client_table_wire import (  # noqa: E402
    convert_data_bytes,
    parse_message,
    parse_table_container,
    read_varint,
    rsa_public_unpad,
)

DATA_PREFIX = "assets/bin/Data/"
DEFAULT_ART_DIR = TOOLS / "assets" / "moon_pool_22204"

POOL = 22204
TAB_KEY = "uialtas/altas/draw"
TAB_SPRITE = "ChouJiang_Tab229"
TAB_FILE = "tab229_220x68.png"
TAB_SIZE = (220, 68)

GLOBAL = "globalgamemanagers"
DRAW_PARAM = "794cf065a19ef3543aa8ec8dda10e252"
DRAW_ATLAS = "83629c106e3c12644a26a22b89a7f24d"

# (DrawParam field, old value, new value)
ART_FIELDS = (
    (31, "UIAltas/Draw/GuangGaoTu_Cover401", "UIAltas/Draw/GuangGaoTu_Cover229"),
    (32, "Draw/ChouJiang_Tab401", "Draw/ChouJiang_Tab229"),
    (34, "UIAltas/Draw/MainSceneAD_Cover401", "UIAltas/Draw/MainSceneAD_Cover229"),
)
REQUIRED_CONTAINER_KEYS = (
    "uialtas/draw/guanggaotu_cover229",
    "uialtas/draw/mainscenead_cover229",
    TAB_KEY,
)

TEXTURE_CLASS, SPRITE_CLASS, RESOURCE_CLASS, TEXT_CLASS = 28, 213, 147, 49
NEW_RENDER_TAIL = 21300000
QUAD_INDEX_BUFFER = [0, 0, 1, 0, 2, 0, 2, 0, 1, 0, 3, 0]


class PatchError(RuntimeError):
    """The input APK does not match the reference layout, or cannot be patched safely."""


# ---------------------------------------------------------------- 基础工具
def _varint(value: int) -> bytes:
    out = bytearray()
    while value > 127:
        out.append((value & 127) | 128)
        value >>= 7
    out.append(value)
    return bytes(out)


def _field(number: int, value: int) -> bytes:
    return _varint(number << 3) + _varint(value)


def _xor_table(blob: bytes) -> bytes:
    """Re-apply the position XOR (the involution half of convert_data_bytes)."""
    out = bytearray(blob)
    index, delta = 1, 0
    while index < len(out):
        out[index] ^= (delta + index) & 255
        index <<= 1
        delta -= 1
    index, delta = len(out) - 1, 0
    while index > 0:
        out[index] ^= (delta + index) & 255
        index >>= 1
        delta -= 1
    return bytes(out)


def quad_mesh(width: float, height: float) -> bytes:
    """Four vertices / 20 B each (position float32x3 + UV float32x2)."""
    half_w, half_h = width / 200.0, height / 200.0
    vertices = (
        ((-half_w, half_h), (0.0, 1.0)),
        ((half_w, half_h), (1.0, 1.0)),
        ((-half_w, -half_h), (0.0, 0.0)),
        ((half_w, -half_h), (1.0, 0.0)),
    )
    out = bytearray()
    for (x, y), (u, v) in vertices:
        out += struct.pack("<fff", x, y, 0.0) + struct.pack("<ff", u, v)
    return bytes(out)


def hashed_render_key(container_key: str) -> list[int]:
    digest = hashlib.md5(container_key.encode("utf-8")).digest()  # noqa: S324 - asset key
    return [int.from_bytes(digest[i * 4:i * 4 + 4], "little") for i in range(4)]


# ---------------------------------------------------------------- SerializedFile
def read_entry(apk: Path, entry: str) -> bytes:
    with zipfile.ZipFile(apk) as archive:
        try:
            return archive.read(DATA_PREFIX + entry)
        except KeyError as exc:
            raise PatchError(f"{apk} is missing {DATA_PREFIX}{entry}") from exc


def load_serialized(blob: bytes):
    import UnityPy

    environment = UnityPy.load(blob)
    return next(iter(environment.files.values()))


def objects(serialized) -> list:
    values = serialized.objects
    return list(values.values()) if isinstance(values, dict) else list(values)


def serialise_tree(serialized, class_id: int, tree: dict) -> bytes:
    from UnityPy.helpers.Tpk import get_typetree_node
    from UnityPy.helpers.TypeTreeHelper import write_typetree
    from UnityPy.streams import EndianBinaryWriter

    node = get_typetree_node(class_id, serialized.version)
    writer = EndianBinaryWriter(endian=serialized.header.endian)
    write_typetree(tree, node, writer, serialized)
    return writer.bytes


def add_object(serialized, path_id: int, class_id: int, tree: dict) -> None:
    """Append an object by copying the type descriptor of an existing class."""
    from UnityPy.enums import ClassIDType
    from UnityPy.files import ObjectReader

    for _type_id, serialized_type in enumerate(serialized.types):
        if serialized_type.class_id == class_id:
            break
    else:
        raise PatchError(f"serialized file has no class {class_id} template")
    raw = serialise_tree(serialized, class_id, tree)
    serialized.objects[path_id] = ObjectReader(
        serialized, None, path_id, _type_id, serialized_type, class_id,
        ClassIDType(class_id), 0, len(raw), None, None, data=raw)


def texture_tree(template: dict, image, name: str) -> dict:
    """Copy an existing Texture2D, changing only name / size / format / pixels."""
    from PIL import Image
    from UnityPy.enums import TextureFormat

    try:
        flip = Image.Transpose.FLIP_TOP_BOTTOM
    except AttributeError:  # Pillow < 9.1
        flip = Image.FLIP_TOP_BOTTOM
    raw = image.convert("RGBA").transpose(flip).tobytes()
    tree = copy.deepcopy(template)
    tree["m_Name"] = name
    tree["m_Width"], tree["m_Height"] = image.size
    tree["m_CompleteImageSize"] = len(raw)
    tree["m_TextureFormat"] = int(TextureFormat.RGBA32)
    tree["m_ForcedFallbackFormat"] = int(TextureFormat.RGBA32)
    tree["m_MipCount"] = 1
    tree["m_ImageCount"] = 1
    tree["m_TextureDimension"] = 2
    tree["m_IsReadable"] = False
    tree["m_LightmapFormat"] = 6
    tree["m_ColorSpace"] = 1
    tree["m_StreamData"] = {"offset": 0, "size": 0, "path": ""}
    tree["image data"] = raw
    return tree


def sprite_tree(template: dict, texture_pid: int, width: int, height: int,
                name: str, container_key: str) -> dict:
    """Copy an existing Sprite and replace its mesh with a self-consistent quad."""
    tree = copy.deepcopy(template)
    half_w, half_h = width / 200.0, height / 200.0
    tree["m_Name"] = name
    tree["m_Rect"] = {"x": 0.0, "y": 0.0, "width": float(width), "height": float(height)}
    tree["m_Offset"] = {"x": 0.0, "y": 0.0}
    tree["m_Border"] = {"x": 0.0, "y": 0.0, "z": 0.0, "w": 0.0}
    tree["m_Pivot"] = {"x": 0.5, "y": 0.5}
    tree["m_Extrude"] = 1
    tree["m_IsPolygon"] = False
    tree["m_RenderDataKey"] = [
        dict(zip(("data[0]", "data[1]", "data[2]", "data[3]"),
                 hashed_render_key(container_key), strict=True)),
        NEW_RENDER_TAIL,
    ]
    tree["m_AtlasTags"] = []
    tree["m_SpriteAtlas"] = {"m_FileID": 0, "m_PathID": 0}
    render_data = tree["m_RD"]
    render_data["texture"] = {"m_FileID": 0, "m_PathID": texture_pid}
    render_data["alphaTexture"] = {"m_FileID": 0, "m_PathID": 0}
    render_data["m_VertexData"]["m_DataSize"] = quad_mesh(width, height)
    render_data["m_VertexData"]["m_VertexCount"] = 4
    render_data["m_IndexBuffer"] = list(QUAD_INDEX_BUFFER)
    submesh = render_data["m_SubMeshes"][0]
    submesh["firstByte"] = 0
    submesh["indexCount"] = len(QUAD_INDEX_BUFFER) // 2
    submesh["topology"] = 0
    submesh["baseVertex"] = 0
    submesh["firstVertex"] = 0
    submesh["vertexCount"] = 4
    submesh["localAABB"] = {"m_Center": {"x": 0.0, "y": 0.0, "z": 0.0},
                            "m_Extent": {"x": half_w, "y": half_h, "z": 0.0}}
    render_data["textureRect"] = {"x": 0.0, "y": 0.0,
                                  "width": float(width), "height": float(height)}
    render_data["textureRectOffset"] = {"x": 0.0, "y": 0.0}
    render_data["atlasRectOffset"] = {"x": -1.0, "y": -1.0}
    render_data["settingsRaw"] = 64
    render_data["uvTransform"] = {"x": 100.0, "y": width / 2.0,
                                  "z": 100.0, "w": height / 2.0}
    render_data["downscaleMultiplier"] = 1.0
    tree["m_PhysicsShape"] = [[{"x": -half_w, "y": -half_h}, {"x": half_w, "y": -half_h},
                               {"x": half_w, "y": half_h}, {"x": -half_w, "y": half_h}]]
    return tree


# ---------------------------------------------------------------- 图集载体
def pick_new_path_ids(existing: list) -> tuple[int, int]:
    used = {obj.path_id for obj in existing}
    start = max(1000, max(used, default=0) + 1)
    texture_pid, sprite_pid = start, start + 1
    if {texture_pid, sprite_pid} & used:
        raise PatchError("chosen atlas path ids are already in use")
    return texture_pid, sprite_pid


def patch_atlas(apk: Path, image) -> tuple[bytes, dict]:
    serialized = load_serialized(read_entry(apk, DRAW_ATLAS))
    existing = objects(serialized)
    names = []
    for obj in existing:
        if obj.class_id == SPRITE_CLASS:
            names.append(obj.read_typetree().get("m_Name"))
    if TAB_SPRITE in names:
        raise PatchError(f"Draw atlas already contains {TAB_SPRITE}")
    texture_pid, sprite_pid = pick_new_path_ids(existing)
    texture_template = next((o.read_typetree() for o in existing
                             if o.class_id == TEXTURE_CLASS), None)
    sprite_template = next((o.read_typetree() for o in existing
                            if o.class_id == SPRITE_CLASS), None)
    if texture_template is None or sprite_template is None:
        raise PatchError(f"{DRAW_ATLAS} lacks a Texture2D/Sprite template")

    width, height = image.size
    add_object(serialized, texture_pid, TEXTURE_CLASS,
               texture_tree(texture_template, image, TAB_SPRITE))
    add_object(serialized, sprite_pid, SPRITE_CLASS,
               sprite_tree(sprite_template, texture_pid, width, height,
                           TAB_SPRITE, TAB_KEY))
    payload = serialized.save()

    # 自检: 回读像素 / Sprite 绑定 / 四边形网格 / 既有对象保留
    check = load_serialized(payload)
    textures = {o.path_id: o for o in objects(check) if o.class_id == TEXTURE_CLASS}
    sprites = {o.path_id: o for o in objects(check) if o.class_id == SPRITE_CLASS}
    if texture_pid not in textures or sprite_pid not in sprites:
        raise PatchError(f"{DRAW_ATLAS} lost the new Tab objects")
    if len(textures) != sum(1 for o in existing if o.class_id == TEXTURE_CLASS) + 1:
        raise PatchError(f"{DRAW_ATLAS} lost an original Texture2D")
    if len(sprites) != len([o for o in existing if o.class_id == SPRITE_CLASS]) + 1:
        raise PatchError(f"{DRAW_ATLAS} lost an original Sprite")
    back = textures[texture_pid].parse_as_object().image
    if back.size != image.size or back.convert("RGBA").tobytes() != image.convert(
            "RGBA").tobytes():
        raise PatchError(f"{DRAW_ATLAS} texture is not pixel identical")
    tree = sprites[sprite_pid].read_typetree()
    render_data = tree["m_RD"]
    submesh = render_data["m_SubMeshes"][0]
    if tree["m_Name"] != TAB_SPRITE:
        raise PatchError(f"{DRAW_ATLAS} sprite name is {tree['m_Name']!r}")
    if render_data["texture"] != {"m_FileID": 0, "m_PathID": texture_pid}:
        raise PatchError(f"{DRAW_ATLAS} sprite is not bound to the new texture")
    if submesh["indexCount"] != 6 or submesh["vertexCount"] != 4:
        raise PatchError(f"{DRAW_ATLAS} quad mesh is inconsistent")
    if len(render_data["m_IndexBuffer"]) != 12 or len(
            render_data["m_VertexData"]["m_DataSize"]) != 80:
        raise PatchError(f"{DRAW_ATLAS} quad buffers have the wrong size")
    return payload, {"texture": texture_pid, "sprite": sprite_pid,
                     "name": TAB_SPRITE, "image": [width, height]}


# ---------------------------------------------------------------- 容器
def append_group_entries(container: list, key: str, file_id: int,
                         path_ids: tuple[int, ...]) -> tuple[list, int]:
    """Append path ids to the end of an existing sorted container group."""
    keys = [name for name, _ in container]
    if key not in keys:
        raise PatchError(f"container has no {key!r} group")
    position = max(i for i, name in enumerate(keys) if name == key) + 1
    if position < len(container) and not keys[position] > key:
        raise PatchError(f"container {key!r} block is not followed by a greater key")
    updated = (list(container[:position])
               + [(key, {"m_FileID": file_id, "m_PathID": path_id}) for path_id in path_ids]
               + list(container[position:]))
    return updated, position


def patch_container(apk: Path, texture_pid: int, sprite_pid: int) -> tuple[bytes, dict]:
    serialized = load_serialized(read_entry(apk, GLOBAL))
    manager = next((o for o in objects(serialized) if o.class_id == RESOURCE_CLASS), None)
    if manager is None:
        raise PatchError("globalgamemanagers holds no ResourceManager")
    tree = manager.read_typetree()
    container = list(tree["m_Container"])
    keys = [name for name, _ in container]
    if any(name.isupper() for name in keys):
        raise PatchError("container keys are not all lowercase")
    if keys != sorted(keys):
        raise PatchError("container is not sorted")
    for required in REQUIRED_CONTAINER_KEYS:
        if required not in keys:
            raise PatchError(f"container has no {required!r} entry")
    if TAB_KEY not in keys:
        raise PatchError(f"container has no {TAB_KEY!r} group")
    before = len(container)

    values = [(name, value) for name, value in container if name == TAB_KEY]
    file_ids = {value["m_FileID"] for _, value in values
                if value["m_FileID"] > 0 and
                serialized.externals[value["m_FileID"] - 1].path == DRAW_ATLAS}
    if len(file_ids) != 1:
        raise PatchError(f"{TAB_KEY!r} entries disagree on the Draw atlas m_FileID")
    file_id = file_ids.pop()
    external = serialized.externals[file_id - 1]
    resolved = getattr(external, "path", None) or getattr(external, "name", None)
    if resolved != DRAW_ATLAS:
        raise PatchError(f"externals[{file_id - 1}] is {resolved!r}, expected {DRAW_ATLAS!r}")

    container, _position = append_group_entries(
        container, TAB_KEY, file_id, (texture_pid, sprite_pid))
    after_keys = [name for name, _ in container]
    if after_keys != sorted(after_keys):
        raise PatchError("container lost its ordering")
    tree["m_Container"] = container
    manager.save_typetree(tree)
    payload = serialized.save()

    check = load_serialized(payload)
    checked = next(o for o in objects(check) if o.class_id == RESOURCE_CLASS)
    after = checked.read_typetree()["m_Container"]
    after_keys = [name for name, _ in after]
    if len(after) != before + 2 or after_keys != sorted(after_keys):
        raise PatchError("patched container is malformed")
    if any(name.isupper() for name in after_keys):
        raise PatchError("patched container has uppercase keys")
    got = [value["m_PathID"] for name, value in after if name == TAB_KEY]
    if got[-2:] != [texture_pid, sprite_pid]:
        raise PatchError(f"container {TAB_KEY!r} -> {got[-2:]}")
    for required in REQUIRED_CONTAINER_KEYS:
        if required not in after_keys:
            raise PatchError(f"patched container lost {required!r}")
    return payload, {"entries_before": before, "entries_after": len(after),
                     "key": TAB_KEY, "file_id": file_id,
                     "path_ids": [texture_pid, sprite_pid]}


# ---------------------------------------------------------------- 池表
def split_array(plain: bytes):
    count = int.from_bytes(plain[:4], "little")
    position = 4
    keys: list[int] = []
    while position < len(plain):
        marker = position
        tag, position = read_varint(plain, position)
        if tag & 7 or tag >> 3 != 1:
            position = marker
            break
        key, position = read_varint(plain, position)
        keys.append(key)
    keys_end = position
    rows: list[bytes] = []
    spans: list[int] = []
    while position < len(plain):
        tag, position = read_varint(plain, position)
        if tag != (2 << 3 | 2):
            raise PatchError("table row is not length delimited")
        length, position = read_varint(plain, position)
        spans.append(position)
        rows.append(plain[position:position + length])
        position += length
    if not (len(keys) == len(rows) == count):
        raise PatchError("table framing is not a key/row array")
    return count, keys, rows, spans, keys_end


def build_array(plain: bytes, keys_end: int, rows: list[bytes]) -> bytes:
    out = bytearray(plain[:keys_end])
    for row in rows:
        out += b"\x12" + _varint(len(row)) + row
    return bytes(out)


def _fields(row: bytes):
    return parse_message(row)[0]


def edit_draw_param_row(row: bytes) -> tuple[bytes, str]:
    fields = _fields(row)
    by_number: dict[int, list] = {}
    for field in fields:
        by_number.setdefault(field.field, []).append(field)
    patched = row
    changes = []
    for number, old, new in ART_FIELDS:
        matches = by_number.get(number, [])
        if len(matches) != 1:
            raise PatchError(f"DrawParam {POOL} has no unique f{number}")
        field = matches[0]
        if field.wire != 2 or field.value != old.encode("utf-8"):
            raise PatchError(f"DrawParam {POOL} f{number} is not {old!r}")
        if len(old) != len(new):
            raise PatchError("art replacement must keep the exact byte length")
        value_at = row.find(old.encode("utf-8"), field.start, field.end)
        if value_at < 0:
            raise PatchError(f"DrawParam {POOL} f{number} bytes not found in row")
        patched = patched[:value_at] + new.encode("utf-8") + patched[value_at + len(old):]
        changes.append(f"f{number} {old} -> {new}")
    after = {f.field: f for f in _fields(patched)}
    for number, _old, new in ART_FIELDS:
        if after[number].value != new.encode("utf-8"):
            raise PatchError(f"DrawParam f{number} was not rewritten")
    if len(patched) != len(row):
        raise PatchError("DrawParam row length changed")
    if b"401" in patched:
        raise PatchError("DrawParam row still references 401 art")
    return patched, "; ".join(changes)


def reencrypt(encrypted: bytes, plain: bytes, prefix: bytes) -> bytes:
    obfuscated = _xor_table(plain)
    if obfuscated[:len(prefix)] != prefix:
        raise PatchError("the RSA-covered prefix would change")
    patched = encrypted[:128] + obfuscated[len(prefix):]
    if convert_data_bytes(patched) != plain:
        raise PatchError("re-encryption round trip failed")
    return patched


def patch_draw_param(encrypted: bytes) -> tuple[bytes, str]:
    table = parse_table_container(encrypted)
    if table["kind"] != "array":
        raise PatchError("DrawParam is not a key/row array")
    plain, prefix = table["plain"], rsa_public_unpad(encrypted[:128])
    count, keys, rows, spans, keys_end = split_array(plain)
    index = keys.index(POOL)
    if spans[index] < len(prefix):
        raise PatchError(f"DrawParam {POOL} sits inside the RSA-covered prefix")
    patched_row, description = edit_draw_param_row(rows[index])
    new_rows = list(rows)
    new_rows[index] = patched_row
    patched = reencrypt(encrypted, build_array(plain, keys_end, new_rows), prefix)
    decoded = parse_table_container(patched)
    if decoded["kind"] != "array" or decoded["keys"] != keys:
        raise PatchError("DrawParam keys changed")
    changed = [name for name, before, after in zip(keys, rows, decoded["items"], strict=True)
               if before != after]
    if changed != [POOL]:
        raise PatchError(f"DrawParam changed unexpected rows: {changed}")
    return patched, description


def split_raw_text_asset(raw: bytes, table: str) -> tuple[bytes, bytes]:
    """TextAsset raw bytes -> (name header, m_Script)."""
    length = int.from_bytes(raw[:4], "little")
    if raw[4:4 + length].decode("utf-8") != table:
        raise PatchError(f"expected a {table} TextAsset")
    position = (4 + length + 3) // 4 * 4
    script_size = int.from_bytes(raw[position:position + 4], "little")
    if position + 4 + script_size > len(raw):
        raise PatchError("m_Script runs past the object")
    return raw[:position], raw[position + 4:position + 4 + script_size]


def rebuild_draw_param(apk: Path) -> tuple[bytes, dict]:
    serialized = load_serialized(read_entry(apk, DRAW_PARAM))
    existing = objects(serialized)
    if len(existing) != 1 or existing[0].class_id != TEXT_CLASS:
        raise PatchError(f"{DRAW_PARAM} is not a single TextAsset")
    head, encrypted = split_raw_text_asset(existing[0].get_raw_data(), "DrawParam")
    patched, description = patch_draw_param(encrypted)
    body = head + len(patched).to_bytes(4, "little") + patched
    existing[0].set_raw_data(body + b"\x00" * (-len(body) % 4))
    payload = serialized.save()

    check = load_serialized(payload)
    checked = objects(check)
    if len(checked) != 1 or checked[0].class_id != TEXT_CLASS:
        raise PatchError(f"{DRAW_PARAM} lost its TextAsset")
    _, again = split_raw_text_asset(checked[0].get_raw_data(), "DrawParam")
    if convert_data_bytes(again) != convert_data_bytes(patched):
        raise PatchError(f"{DRAW_PARAM} payload does not round trip")
    return payload, {"table": "DrawParam", "edit": description,
                     "encrypted_bytes": [len(encrypted), len(again)]}


# ---------------------------------------------------------------- 主流程
def read_png_size(path: Path) -> tuple[int, int]:
    """Read the IHDR dimensions without depending on Pillow."""
    with path.open("rb") as handle:
        header = handle.read(24)
    if len(header) < 24 or header[:8] != b"\x89PNG\r\n\x1a\n" or header[12:16] != b"IHDR":
        raise PatchError(f"{path} is not a PNG")
    return int.from_bytes(header[16:20], "big"), int.from_bytes(header[20:24], "big")


def patch(apk: Path, art_dir: Path, output: Path) -> dict[str, str]:
    from PIL import Image

    output.mkdir(parents=True, exist_ok=True)
    tab_path = art_dir / TAB_FILE
    if read_png_size(tab_path) != TAB_SIZE:
        raise PatchError(f"{tab_path} is {read_png_size(tab_path)}, expected {TAB_SIZE}")
    image = Image.open(tab_path).convert("RGBA")

    atlas_payload, atlas_record = patch_atlas(apk, image)
    container_payload, container_record = patch_container(
        apk, atlas_record["texture"], atlas_record["sprite"])
    draw_payload, draw_record = rebuild_draw_param(apk)

    manifest: dict[str, str] = {}
    audit: dict[str, dict] = {}
    for entry, payload, record in (
        (DRAW_ATLAS, atlas_payload, atlas_record),
        (GLOBAL, container_payload, container_record),
        (DRAW_PARAM, draw_payload, draw_record),
    ):
        target = output / (entry + ".bin")
        target.write_bytes(payload)
        record["bytes"] = len(payload)
        record["sha256"] = hashlib.sha256(payload).hexdigest()
        manifest[DATA_PREFIX + entry] = str(target.resolve())
        audit[DATA_PREFIX + entry] = record
        print(f"{entry:<46} {len(payload):>10} B  {record['sha256'][:16]}")

    (output / "patches.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    (output / "audit.json").write_text(
        json.dumps(audit, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"patched {len(manifest)} assets; pool 22204 now uses 229 art (月神/霍德尔)")
    return manifest


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--apk", required=True, type=Path)
    parser.add_argument("--art-dir", type=Path, default=DEFAULT_ART_DIR)
    parser.add_argument("--output", required=True, type=Path)
    arguments = parser.parse_args()
    patch(arguments.apk, arguments.art_dir, arguments.output)

import importlib.util
import sys
from pathlib import Path

import pytest

TOOL = Path(__file__).resolve().parents[2] / "tools" / "patch_gem_compose_scroll.py"
SPEC = importlib.util.spec_from_file_location("patch_gem_compose_scroll", TOOL)
assert SPEC is not None and SPEC.loader is not None
patch = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = patch
SPEC.loader.exec_module(patch)


def small_layout(monkeypatch, site=0x100, cave=0x200, ret=0x300, throw=0x400):
    monkeypatch.setattr(patch, "SITE", site)
    monkeypatch.setattr(patch, "CAVE", cave)
    monkeypatch.setattr(patch, "RETURN", ret)
    monkeypatch.setattr(patch, "NULL_THROW", throw)


def test_branch_encodes_positive_and_negative_offsets():
    forward = patch.branch(0x100, 0x120)
    assert forward == 0x14000000 | 8
    link = patch.branch(0x100, 0x80, link=True)
    assert link == 0x94000000 | ((-0x80 // 4) & 0x03FFFFFF)
    with pytest.raises(ValueError):
        patch.branch(0, 1)


def test_stub_preserves_the_original_null_check_and_only_resets_for_other_callers():
    words = patch.stub_words()
    assert len(words) == 12
    # ldr x21,[x20,#0x210] and the two null-throw calls stay in the cave.
    assert words[0] == 0xF9410A95
    assert words[8] == 0xF9401AB5
    # cbnz w19 != 0 jumps to the mov w8,#-1 reset path, otherwise skips it.
    assert words[1] & 0xFF000000 == 0x35000000
    assert words[3] == 0x12800008 and words[4] == 0xB9024E88 and words[5] == 0xF9012A9F
    # Last instruction branches back into RefreshPage after the selection check.
    assert words[-1] & 0xFC000000 == 0x14000000


def test_patch_bytes_rewrites_only_the_site_and_the_cave(monkeypatch):
    small_layout(monkeypatch)
    data = bytearray(0x500)
    data[0x100:0x100 + len(patch.ORIGINAL_SITE)] = patch.ORIGINAL_SITE
    patched = patch.patch_bytes(bytes(data))
    diffs = [i for i in range(len(data)) if data[i] != patched[i]]
    code_end = 0x200 + len(patch.stub_words()) * 4
    assert diffs
    assert all(0x100 <= i < 0x104 or 0x200 <= i < code_end for i in diffs)
    assert patched[0x100:0x104] == patch._word(patch.branch(0x100, 0x200))
    assert patched[0x200:code_end] == patch.patch_bytes(bytes(data))[0x200:code_end]


def test_patch_rejects_unexpected_site_bytes_or_occupied_cave(monkeypatch):
    small_layout(monkeypatch)
    data = bytearray(0x500)
    with pytest.raises(ValueError, match="unexpected bytes"):
        patch.patch_bytes(bytes(data))
    data[0x100:0x100 + len(patch.ORIGINAL_SITE)] = patch.ORIGINAL_SITE
    data[0x200] = 1
    with pytest.raises(ValueError, match="not empty"):
        patch.patch_bytes(bytes(data))

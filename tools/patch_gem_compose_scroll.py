"""Keep the bag's gem selection and scroll position after composing jewels.

In the confirmed X2 2.4 client, `BagMainPage_RefreshPage` (0x19B1958) starts by
unconditionally clearing the selected item:

    019B19A0  ldr  x21, [x20, #0x210]   ; bag module singleton
    019B19A4  mov  w8, #-1
    019B19A8  str  w8, [x20, #0x24C]    ; selected index = -1
    019B19AC  str  xzr, [x20, #0x250]   ; selected node = null
    019B19B0  cbnz x21, 0x19B19B8
    019B19B4  bl   #0x3F564F0           ; null throw
    019B19B8  ldr  x21, [x21, #0x30]

Every refresh entry point goes through this function.  The item-change handler
`BagMainPage_OnItemFresh` (0x19B3E70) passes w2 = 0; all other callers (OnOpen,
tab clicks, sort switches) pass w2 = 1.  `RefreshPage` saves w2 into w19 and
passes it on to `RefreshItemNodes` as the "reset selection" flag.  Because the
index is wiped before `RefreshItemNodes` runs, composing a jewel (which triggers
an item update) makes the grid jump back to the first jewel at the top.

The patch replaces the instruction at 0x19B19A0 with a branch into an empty
executable cave (0x42B0800).  The cave keeps the original null-check
instructions and only clears the selection when w19 != 0; for the item-change
refresh (w19 == 0) the previous selected index survives, so
`RefreshItemNodes` re-selects that jewel and scrolls it back into view.

The site is validated by its exact instruction bytes rather than a whole-file
hash, so the script works on the reference `libil2cpp.so`
(SHA-256 37f092f1...646a1dca) and on offline clients carrying earlier patches.

Usage:
    python tools/patch_gem_compose_scroll.py <libil2cpp.so> <patched.so>
"""
from __future__ import annotations

import argparse
import hashlib
import sys
from pathlib import Path

from capstone import CS_ARCH_ARM64, CS_MODE_LITTLE_ENDIAN, Cs

SITE = 0x19B19A0
RETURN = 0x19B19C4
NULL_THROW = 0x3F564F0
CAVE = 0x42B0800

ORIGINAL_SITE = bytes.fromhex(
    "950a41f9"   # ldr x21, [x20, #0x210]
    "08008012"   # mov w8, #-1
    "884e02b9"   # str w8, [x20, #0x24c]
    "9f2a01f9"   # str xzr, [x20, #0x250]
    "550000b5"   # cbnz x21, +8
)
CAVE_SPAN = 0x80


def branch(from_address: int, to_address: int, link: bool = False) -> int:
    distance = to_address - from_address
    if distance % 4 or not -(1 << 27) <= distance < (1 << 27):
        raise ValueError("branch target is out of ARM64 range")
    base = 0x94000000 if link else 0x14000000
    return base | ((distance // 4) & 0x03FFFFFF)


def _word(value: int) -> bytes:
    return value.to_bytes(4, "little")


def stub_words() -> list[int]:
    return [
        0xF9410A95,                              # ldr x21, [x20, #0x210]
        0x35000000 | (2 << 5) | 19,              # cbnz w19, reset
        branch(CAVE + 8, CAVE + 24),             # b skip_reset
        0x12800008,                              # reset: mov w8, #-1
        0xB9024E88,                              # str w8, [x20, #0x24c]
        0xF9012A9F,                              # str xzr, [x20, #0x250]
        0x35000000 | (2 << 5) | 21,              # skip_reset: cbnz x21, ok1
        branch(CAVE + 28, NULL_THROW, True),     # bl null-throw
        0xF9401AB5,                              # ok1: ldr x21, [x21, #0x30]
        0x35000000 | (2 << 5) | 21,              # cbnz x21, ok2
        branch(CAVE + 40, NULL_THROW, True),     # bl null-throw
        branch(CAVE + 44, RETURN),               # ok2: b 0x19B19C4
    ]


def verify_library(data: bytes) -> None:
    if len(data) <= CAVE + CAVE_SPAN:
        raise ValueError("input library is shorter than the patch region")
    if data[SITE:SITE + len(ORIGINAL_SITE)] != ORIGINAL_SITE:
        raise ValueError("unexpected bytes at BagMainPage_RefreshPage site 0x19B19A0")
    if any(data[CAVE:CAVE + CAVE_SPAN]):
        raise ValueError("code cave 0x42B0800 is not empty")


def patch_bytes(data: bytes) -> bytes:
    verify_library(data)
    patched = bytearray(data)
    words = stub_words()
    code = b"".join(_word(word) for word in words)
    patched[CAVE:CAVE + len(code)] = code
    patched[SITE:SITE + 4] = _word(branch(SITE, CAVE))
    verify_patched(bytes(patched))
    return bytes(patched)


def verify_patched(data: bytes) -> None:
    decoder = Cs(CS_ARCH_ARM64, CS_MODE_LITTLE_ENDIAN)
    site = list(decoder.disasm(data[SITE:SITE + 4], SITE))
    if len(site) != 1 or site[0].mnemonic != "b":
        raise ValueError("site hook is not a branch")
    stub = list(decoder.disasm(data[CAVE:CAVE + len(stub_words()) * 4], CAVE))
    if len(stub) != len(stub_words()):
        raise ValueError("code cave stub did not decode cleanly")
    if stub[-1].mnemonic != "b":
        raise ValueError("code cave stub does not return to RefreshPage")


def build(source: Path, output: Path) -> str:
    if source.resolve() == output.resolve():
        raise ValueError("output must be a separate file")
    data = source.read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    print(f"source={source} size={len(data)} sha256={digest}")
    patched = patch_bytes(data)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_bytes(patched)
    result = hashlib.sha256(patched).hexdigest()
    print(f"patched -> {output} sha256={result}")
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("source", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    build(args.source, args.output)
    return 0


if __name__ == "__main__":
    sys.exit(main())

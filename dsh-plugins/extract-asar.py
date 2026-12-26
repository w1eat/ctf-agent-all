"""Extract one file from an Electron .asar archive.

The Host process can read asar paths directly; shell tools cannot, because the
archive is a single file. This reader parses the asar header and copies one
entry out so ripgrep and editors can inspect shipped sources.

Layout observed: [uint32 4][uint32 header_size][uint32 json_size][uint32 n]
[json text][padding][file data...]; the JSON is decoded from offset 16 and the
data base is derived from the decoded length, then confirmed against the first
entry's first bytes.

Usage: python -B dsh-plugins/extract-asar.py <archive.asar> <path/in/archive> <out-file>
"""

from __future__ import annotations

import json
import struct
import sys
from json import JSONDecoder


def read_header(handle) -> tuple[dict, int]:
    prefix = handle.read(16)
    header_size = struct.unpack_from("<I", prefix, 4)[0]
    json_size = struct.unpack_from("<I", prefix, 8)[0]
    handle.seek(16)
    raw = handle.read(json_size + 64)
    text = raw.decode("utf-8", "surrogateescape")
    header, end = JSONDecoder().raw_decode(text)
    consumed = 16 + len(text[:end].encode("utf-8", "surrogateescape"))
    for base in (consumed, consumed + 4, consumed + 8, 16 + json_size, 16 + json_size + 4):
        handle.seek(base)
        probe = handle.read(16)
        if probe[:1] in (b"{", b"i", b"v", b"c", b"/", b"e", b"("):
            return header, base
    raise SystemExit(f"could not locate data base after header (header_size={header_size})")


def lookup(header: dict, inner_path: str) -> dict:
    node = header
    for part in [p for p in inner_path.replace("\\", "/").split("/") if p]:
        node = (node.get("files") or {}).get(part)
        if node is None:
            raise SystemExit(f"path not found in archive: {inner_path} (missing {part})")
    if "link" in node:
        return lookup(header, node["link"])
    if "offset" not in node:
        raise SystemExit(f"entry is a directory: {inner_path}")
    return node


def main() -> int:
    if len(sys.argv) != 4:
        print(__doc__)
        return 2
    archive, inner, out = sys.argv[1], sys.argv[2], sys.argv[3]
    with open(archive, "rb") as handle:
        header, base = read_header(handle)
        entry = lookup(header, inner)
        handle.seek(base + int(entry["offset"]))
        data = handle.read(int(entry["size"]))
    if entry.get("unpacked"):
        print("note: entry is marked unpacked; extracted bytes may be a stub")
    with open(out, "wb") as target:
        target.write(data)
    print(f"extracted {len(data)} bytes -> {out} (base={base})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

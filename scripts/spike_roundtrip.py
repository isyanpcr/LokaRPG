"""Spike Tahap 0: Uji Golden Round-Trip JSON RPG Maker MV.

Memastikan setiap file JSON di folder data/ MV dapat dibaca (utf-8-sig)
dan ditulis ulang sebagai UTF-8 tanpa BOM, ensure_ascii=False, single-line
compact tanpa perubahan AST atau tipe data (int vs float).
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path


def assert_strict_equal(a, b, path: str = "$") -> None:
    if type(a) is not type(b):
        raise AssertionError(f"Type mismatch at {path}: {type(a).__name__} != {type(b).__name__}")
    if isinstance(a, dict):
        if list(a.keys()) != list(b.keys()):
            raise AssertionError(f"Key order/set mismatch at {path}")
        for k in a:
            assert_strict_equal(a[k], b[k], f"{path}.{k}")
    elif isinstance(a, list):
        if len(a) != len(b):
            raise AssertionError(f"List length mismatch at {path}: {len(a)} != {len(b)}")
        for i, (x, y) in enumerate(zip(a, b)):
            assert_strict_equal(x, y, f"{path}[{i}]")
    else:
        if a != b:
            raise AssertionError(f"Value mismatch at {path}: {a!r} != {b!r}")


def run_roundtrip(data_dir: Path) -> int:
    json_files = sorted(data_dir.glob("*.json"))
    if not json_files:
        print(f"[ERROR] Tidak ada file .json di: {data_dir}")
        return 1

    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        for src in json_files:
            raw_bytes = src.read_bytes()
            had_bom = raw_bytes.startswith(b"\xef\xbb\xbf")
            parsed = json.loads(raw_bytes.decode("utf-8-sig"))

            dst = tmp_dir / src.name
            with dst.open("w", encoding="utf-8", newline="\n") as f:
                json.dump(parsed, f, ensure_ascii=False, separators=(",", ":"))

            out_bytes = dst.read_bytes()
            if out_bytes.startswith(b"\xef\xbb\xbf"):
                raise AssertionError(f"Output memiliki BOM: {src.name}")
            if b"\n" in out_bytes:
                raise AssertionError(f"Output bukan single-line compact: {src.name}")

            reparsed = json.loads(out_bytes.decode("utf-8"))
            assert_strict_equal(parsed, reparsed)
            bom_note = " (input punya BOM -> dibersihkan)" if had_bom else ""
            print(f"[OK] {src.name} ({len(out_bytes)} bytes){bom_note}")

    print(f"\nSUKSES: {len(json_files)} file JSON lolos round-trip identik.")
    return 0


if __name__ == "__main__":
    target = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("tests/fixtures/sample_mv_game/www/data")
    raise SystemExit(run_roundtrip(target))

"""Spike Tahap 0: Uji Golden Round-Trip JSON RPG Maker MV.

Memastikan setiap file JSON di folder data/ MV dapat dibaca (utf-8-sig)
dan ditulis ulang sebagai UTF-8 tanpa BOM, ensure_ascii=False, single-line
compact tanpa perubahan AST atau tipe data (int vs float).
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

from lokarpg.engines.rm_json.inspector import (
    assert_strict_json_equal,
    read_mv_json,
    write_mv_json,
)


def run_roundtrip(data_dir: Path) -> int:
    if not data_dir.is_dir():
        print(f"[ERROR] Direktori data tidak ditemukan: {data_dir}")
        return 1

    json_files = sorted(data_dir.glob("*.json"))
    if not json_files:
        print(f"[ERROR] Tidak ada file .json di: {data_dir}")
        return 1

    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        for src in json_files:
            had_bom = src.read_bytes().startswith(b"\xef\xbb\xbf")
            parsed = read_mv_json(src)

            dst = tmp_dir / src.name
            out_bytes = write_mv_json(dst, parsed)
            reparsed = read_mv_json(dst)
            assert_strict_json_equal(parsed, reparsed)
            bom_note = " (input punya BOM -> dibersihkan)" if had_bom else ""
            print(f"[OK] {src.name} ({len(out_bytes)} bytes){bom_note}")

    print(f"\nSUKSES: {len(json_files)} file JSON lolos round-trip identik.")
    return 0


if __name__ == "__main__":
    default_target = Path("tests/fixtures/sample_mv_game/www/data")
    target = Path(sys.argv[1]) if len(sys.argv) > 1 else default_target
    raise SystemExit(run_roundtrip(target))

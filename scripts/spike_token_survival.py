"""Spike Tahap 0: Uji Token Survival pada Google Translate Gratis (clients5 & gtx).

Jalankan di komputer lokal Anda yang memiliki akses internet:
    python scripts/spike_token_survival.py --limit 15

Mengukur persentase kelolosan token antara 3 kandidat strategi:
1. HTML tag (<b id="0">...</b>, <x id="1"/>)
2. Semantic Dummy Noun (Alex/Maya + angka sentinel 7391)
3. Opaque Token (ZXC00)
"""

from __future__ import annotations

import argparse
import json
import re
import time
from pathlib import Path

import httpx

ESCAPE_RE = re.compile(r"(\\[CNVPIcnvpi]\[\d+\]|\\[G\.\|\!\^<>\{\}]|%\d+)")
DUMMY_NAMES = ["Alex", "Maya", "Budi", "Sari"]


def mask_opaque(text: str) -> tuple[str, list[tuple[str, str]]]:
    mapping: list[tuple[str, str]] = []

    def repl(m: re.Match) -> str:
        tok = f"ZXC{len(mapping):02d}"
        mapping.append((tok, m.group(0)))
        return tok

    return ESCAPE_RE.sub(repl, text), mapping


def mask_semantic(text: str) -> tuple[str, list[tuple[str, str]]]:
    mapping: list[tuple[str, str]] = []
    name_idx = 0
    num_base = 7391

    def repl(m: re.Match) -> str:
        nonlocal name_idx, num_base
        code = m.group(0)
        if code.upper().startswith((r"\N[", r"\P[")):
            tok = DUMMY_NAMES[name_idx % len(DUMMY_NAMES)]
            name_idx += 1
        elif code.upper().startswith(r"\V[") or code.startswith("%"):
            tok = str(num_base)
            num_base += 1
        else:
            tok = f"ZXC{len(mapping):02d}"
        mapping.append((tok, code))
        return tok

    return ESCAPE_RE.sub(repl, text), mapping


def translate_gtx(client: httpx.Client, text: str) -> str:
    resp = client.get(
        "https://translate.googleapis.com/translate_a/single",
        params={"client": "gtx", "sl": "en", "tl": "id", "dt": "t", "q": text},
        timeout=10.0,
    )
    resp.raise_for_status()
    data = resp.json()
    return "".join(seg[0] for seg in data[0] if seg and seg[0])


def check_survival(translated: str, mapping: list[tuple[str, str]]) -> bool:
    lower = translated.lower()
    for tok, _ in mapping:
        if tok.lower() not in lower:
            return False
    return True


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--eval-file", default="tests/eval_set_en_id.json")
    parser.add_argument("--limit", type=int, default=15)
    parser.add_argument("--delay", type=float, default=1.0)
    args = parser.parse_args()

    samples = json.loads(Path(args.eval_file).read_text(encoding="utf-8"))[: args.limit]
    token_samples = [s for s in samples if ESCAPE_RE.search(s["source"])]
    if not token_samples:
        print("Tidak ada sampel bertoken.")
        return 0

    headers = {"User-Agent": "Mozilla/5.0"}
    stats = {"opaque": [0, 0], "semantic": [0, 0]}

    with httpx.Client(headers=headers) as client:
        for item in token_samples:
            src = item["source"]
            for strategy, fn in [("opaque", mask_opaque), ("semantic", mask_semantic)]:
                masked, mapping = fn(src)
                try:
                    out = translate_gtx(client, masked)
                    ok = check_survival(out, mapping)
                    stats[strategy][1] += 1
                    stats[strategy][0] += int(ok)
                    status = "PASS" if ok else "FAIL"
                    print(f"[{strategy:8s}][{status}] {masked}  =>  {out}")
                except Exception as exc:
                    stats[strategy][1] += 1
                    print(f"[{strategy:8s}][ERR ] {exc}")
                time.sleep(args.delay)

    print("\n=== Ringkasan Token Survival ===")
    for strat, (passed, total) in stats.items():
        pct = (passed / total * 100) if total else 0.0
        print(f"- {strat:8s}: {passed}/{total} ({pct:.1f}%)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

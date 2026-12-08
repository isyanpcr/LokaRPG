# LokaRPG (`v0.2.1`)

[![CI](https://github.com/isyanpcr/LokaRPG/actions/workflows/ci.yml/badge.svg)](https://github.com/isyanpcr/LokaRPG/actions/workflows/ci.yml)
![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white)
![License: MIT](https://img.shields.io/badge/License-MIT-15803D)
![Version v0.2.1](https://img.shields.io/badge/Version-v0.2.1-16A34A)

Penerjemah otomatis **EN -> ID** khusus game **RPG Maker MV** yang menjaga keutuhan logika event, kode escape, dan tata letak kotak dialog.

## Why LokaRPG?

- Mengisolasi logika JS (`355`/`655`), plugin command (`356`), komentar (`108`/`408`), cabang `111`, dan `MapInfos.json`, serta menolak bundle RPG Maker MZ atau Enigma terenkripsi pada tahap preflight.
- Menjaga token `\N[n]`, `\V[n]`, `\C[n]`, `\I[n]`, namebox Yanfly `\n<...>`, prefix `MPP_ChoiceEX`, dan struktur `102`/`402` menggunakan Escape Shield serta validator 3-lapis.
- Membungkus teks berdasarkan lebar piksel `Pillow` (`font.getlength()`, `safety_margin` `0.85` atau `0.82` saat fallback) dan memecah dialog panjang otomatis menjadi halaman 4 baris tanpa terpotong di tepi kanan.
- Memperbaiki diksi mesin (`gawai` -> `HP`, klitik `-ku`/`-mu`, elipsis, dan kata terlarang di `forbidden_words_id.yaml`) lewat Mode Gratis (`$0`, tanpa API key) maupun Mode AI (Gemini, DeepSeek, Groq, OpenRouter, atau `Ollama` lokal offline) dengan audit QA `lingua-py`.
- Berjalan lokal di `127.0.0.1` dengan SQLite WAL cache, proteksi suntingan manusia, serta ekspor `patch-id.zip`, `patch-delta.json` (tanpa aset developer game), `review.xlsx`, dan `ManualTransFile.json`.

## Quick Start

```bash
git clone https://github.com/isyanpcr/LokaRPG.git
cd LokaRPG
# Windows: jalankan run.bat (otomatis membuat .venv dan membuka Web UI)
python -m venv .venv
pip install -e ".[dev]"
lokarpg web
```

Perintah CLI alias `mv-id` didukung penuh sejajar dengan `lokarpg` (misalnya `mv-id web --no-browser`).

## Real-Tool Benchmark

Uji *head-to-head* langsung (*headless*, Python 3.13) terhadap [`benchmarks/mv_bench_game/`](benchmarks/mv_bench_game/) (`80` baris kurasi plus jebakan skrip `111`/`355`/`655`/`356`/`108`, `MapInfos.json`, `MPP_ChoiceEX`, namebox Yanfly, dan kotak >4 baris):

| Tool / Pipeline | Coverage | Logic & `MapInfos` | Escape & Namebox | Layout 4-Line | Forbidden Free | `chrF` | Status (`live`) |
|---|---:|---:|---:|---:|---:|---:|---|
| [**`LokaRPG` `v0.2.1` (Mode Gratis)**](https://github.com/isyanpcr/LokaRPG) | **100.0%** | **100.0%** | **100.0%** | **100.0%** | **100.0%** | **76.25** | Lolos *headless* (`4.13s`) |
| [huchukato/RPGM-Translator-Tool](https://github.com/huchukato/RPGM-Translator-Tool) | 16.2% | 100.0% | 95.0% | 32.5% | 100.0% | 18.71 | Lolos *headless* (`71.22s`) |
| [davide97l/rpgmaker-mv-translator](https://github.com/davide97l/rpgmaker-mv-translator) | N/A | N/A | N/A | N/A | N/A | N/A | Gagal di Python 3.13 (`No module named 'cgi'`) |
| [Lord0fTurk/RPGMLocalizer](https://github.com/Lord0fTurk/RPGMLocalizer) | N/A | N/A | N/A | N/A | N/A | N/A | Gagal *headless* (`No module named 'PyQt6'`) |

**Blind LLM-as-a-Judge (Gemini Web, 30 item diacak per baris):**

| System | Scored | Naturalness (`/10`) | Accuracy (`/10`) | RPG Tone (`/10`) | Overall (`/10`) | W / T / L |
|---|---:|---:|---:|---:|---:|---:|
| **`LokaRPG` `v0.2.1` (Mode Gratis)** | 30 | **7.93** | **9.03** | **9.07** | **8.68** | **9 / 18 / 3** |
| Raw Google Translate (`clients5`) | 30 | 7.47 | 8.90 | 8.47 | 8.28 | 3 / 18 / 9 |
| `huchukato/RPGM-Translator-Tool` | 5 | 1.00 | 1.00 | 1.00 | 1.00 | 0 / 0 / 5 |

Lihat rincian metode, sampel `www/data/`, **Feature Comparison Matrix**, dan JSON skor buta di [benchmarks/REPORT.md](benchmarks/REPORT.md).

## CLI & Testing

```bash
lokarpg scan "<game_dir>" --provider gemini
lokarpg translate "<game_dir>" --mode free --register santai
lokarpg export "<game_dir>" --zip out/patch-id.zip --delta out/patch-delta.json --xlsx out/review.xlsx
lokarpg apply-delta "<game_v1_1>" out/patch-delta.json --out out/patch-v1_1.zip
python benchmarks/run_real_tools_benchmark.py --export-judge-pack
```

Suite uji otomatis saat ini mencatat **`142 passed`** (100% offline, berjalan di Python `3.11`, `3.12`, dan `3.13`):

```bash
pytest -v
ruff check src tests scripts/spike_roundtrip.py benchmarks/
ruff check --select E501 src tests scripts/spike_roundtrip.py benchmarks/
node --check src/rpgmv_id/web/static/app.js
```

## License

[MIT License](LICENSE). Jangan mendistribusikan ulang `patch-id.zip` maupun berkas `data/*.json` asli milik developer game secara publik; bagikan terjemahan komunitas dalam format `patch-delta.json`.

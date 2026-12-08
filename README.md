# LokaRPG (`v0.2.1`)

[![CI](https://github.com/isyanpcr/LokaRPG/actions/workflows/ci.yml/badge.svg)](https://github.com/isyanpcr/LokaRPG/actions/workflows/ci.yml)
![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white)
![License: MIT](https://img.shields.io/badge/License-MIT-15803D)
![Version v0.2.1](https://img.shields.io/badge/Version-v0.2.1-16A34A)

**LokaRPG** adalah alat penerjemah otomatis khusus game **RPG Maker MV dari Bahasa Inggris ke Bahasa Indonesia (EN &rarr; ID)** yang menjaga keutuhan kode kontrol MV, logika event, dan tata letak kotak dialog.

## Fitur Utama

- **Preflight & Pelindung Skrip Aman**: Membaca `www/data/` atau `data/`, mendeteksi RPG Maker MZ dan bundle Enigma terenkripsi, serta melindungi `String-as-Logic` (`355/655` skrip JS, `356` plugin command, `108/408` komentar, cabang bersyarat `111`, tag note, dan `plugins.js`).
- **Token Escape Shield + Validator 3-Lapis**: Melindungi token `\N[n]`, `\V[n]`, `\C[n]`, `\I[n]`, `\n<Nama>`, `\.`, `\|`, `\^`, `\px`, `\fs`, `%1`, `%s` serta memverifikasi struktur event `102/402` sebelum dikemas.
- **Layout Engine (`Pillow`)**: Normalisasi tipografi ASCII untuk font MV (mencegah kotak `□`) dan pembungkusan baris / *auto-pagination* 4 baris per kotak pesan berdasar lebar piksel `font.getlength()`.
- **Dua Mode Terjemahan**:
  1. **Mode Gratis Instan *(Kualitas Draf &mdash; Tanpa API Key)***: Google Translate publik (`clients5` + fallback `gtx`) + kamus frasa pendek RPG + aturan post-edit deterministik (`santai`, `netral`, `formal`), penggantian kalke kaku (`gawai` &rarr; `HP`, `surel` &rarr; `email`, `90-an` &rarr; `tahun 90an`) lewat `forbidden_words_id.yaml`.
  2. **Mode AI Cerdas *(API Sendiri / Ollama Lokal)***: Stage 1 Auto-Profiler menyusun **Pronoun Matrix** 3-tingkat kasualitas karakter (`tier_1_sopan_santai` s.d. `tier_3_sangat_gaul`), pergeseran emosi, `genre_guard`, dan Glosarium YAML serta aturan pragmatik EN&rarr;ID.
- **SQLite WAL Cache, QA Linguistik & Output Lengkap**: Cache anti-racun, *human edit protection*, QA EN&rarr;ID (`lingua-py`, kata/format terlarang 0% toleransi, paritas tanda baca akhir & emoji ZWJ, audit *hapax legomena*, rasio panjang, angka), serta ekspor **`patch-id.zip`**, **`patch-delta.json`**, **`review.xlsx`**, dan **`ManualTransFile.json`**.

---

## Instalasi & Menjalankan (Windows & CLI)

### 1. Cara Cepat Windows (`run.bat`)

Klik dua kali **`run.bat`** (atau jalankan dari terminal):

```bat
run.bat
```

`run.bat` otomatis:
- Memeriksa **Python 3.11+** (melewati stub Microsoft Store Windows melalui `py -3`),
- Membuat lingkungan virtual `.venv` bila belum ada,
- Menginstal paket melalui `.venv\Scripts\python.exe -m pip install -e .`,
- Menyalakan server lokal `127.0.0.1` pada port tersedia (bawaan `18470`) dan membuka browser ke Web UI.

### 2. Instalasi Manual (Windows / Linux / macOS)

```bash
git clone https://github.com/isyanpcr/LokaRPG.git
cd LokaRPG
python -m venv .venv
# Windows: .venv\Scripts\activate
# Linux/macOS: source .venv/bin/activate
pip install -e ".[dev]"
lokarpg web
```

Opsi `lokarpg web` (perintah alias `mv-id` juga tetap didukung):

```bash
lokarpg web --host 127.0.0.1 --port 18470 --no-browser
```

---

## Penggunaan CLI (`lokarpg` / `mv-id`)

```bash
# 1. Scan proyek & estimasi biaya AI
lokarpg scan "D:\Games\SilverbrookMV" --provider gemini

# 2. Terjemahkan (Mode Gratis atau AI)
lokarpg translate "D:\Games\SilverbrookMV" --mode free --register santai
lokarpg translate "D:\Games\SilverbrookMV" --mode ai --provider gemini --register netral

# 3. Ekspor patch-id.zip, Delta Patch, review.xlsx, & coverage_report.json
lokarpg export "D:\Games\SilverbrookMV" --zip out/patch-id.zip --delta out/patch-delta.json --xlsx out/review.xlsx --report out/coverage.json

# 4. Impor ulang hasil suntingan Excel lalu ekspor ulang
lokarpg import-xlsx "D:\Games\SilverbrookMV" out/review.xlsx
lokarpg export "D:\Games\SilverbrookMV" --zip out/patch-id-revisi.zip

# 5. Terapkan patch-delta.json komunitas ke versi game baru
lokarpg apply-delta "D:\Games\SilverbrookMV_v1_1" out/patch-delta.json --out out/patch-v1_1.zip
```

Untuk menyetel API key lewat environment variable:
`GEMINI_API_KEY`, `DEEPSEEK_API_KEY`, `GROQ_API_KEY`, `OPENROUTER_API_KEY`, atau `OPENAI_API_KEY`.

---

## Panduan Model AI & Ollama Lokal (EN &rarr; ID)

| Penyedia | Model Rekomendasi | Catatan |
|---|---|---|
| Google Gemini | `gemini-2.5-flash-lite` | Cepat, murah, mendukung JSON Schema + prefix cache |
| DeepSeek | `deepseek-flash` | Kualitas dialog naratif EN&rarr;ID sangat baik |
| Groq | `openai/gpt-oss-20b` | Throughput sangat tinggi |
| Ollama Lokal | `qwen3:8b`, `gemma4:e4b` | 100% offline, memakai `num_ctx: 8192/16384` dan menekan blok `<think>` |
| Ollama Stage 2 | `translategemma:4b` | Khusus Stage 2 plain-text; otomatis ditolak di Stage 1 Auto-Profiler |

> **Catatan jujur tentang model lokal kecil (7B&ndash;8B):** Model lokal ukuran 7B&ndash;8B cukup andal pada gaya bahasa **netral** dan **formal**, tetapi pada ragam **santai** atau slang/sarkasme antar tokoh hasilnya terkadang terasa kaku dibanding model cloud. Untuk hasil dialog kasual paling alami, gunakan `Mode AI Cerdas` cloud atau sunting baris kunci lewat `review.xlsx`.

---

## Cara Memasang Hasil Patch (`patch-id.zip` vs `patch-delta.json`)

### Opsi A: Memasang `patch-id.zip` (Pemakaian Pribadi)

1. **Cadangkan (backup)** folder `www/data/` (atau `data/`) asli di folder instalasi game.
2. Ekstrak seluruh isi `patch-id.zip` langsung ke folder utama game (tempat file `.exe` game berada).
3. Saat diminta menimpa file JSON di `www/data/` atau `data/`, pilih **Replace / Yes to All**.
4. Baca file `CARA_PASANG.txt` di dalam arsip ZIP untuk detail per proyek.

### Opsi B: Berbagi ke Komunitas dengan `patch-delta.json`

File `patch-delta.json` **tidak menyertakan** file JSON asli game; berkas ini hanya berisi `source_hash` dan string terjemahan bahasa Indonesia sehingga aman dibagikan ke komunitas dan tetap bertahan jika indeks event bergeser pada pembaruan minor game. Penerima patch cukup menjalankan:

```bash
lokarpg apply-delta "<folder-game-asli>" patch-delta.json --out patch-id.zip
```

---

## Hak Cipta, Privasi, & Keamanan

- **Hak Cipta**: Jangan mendistribusikan ulang `patch-id.zip` maupun file `data/*.json` asli milik developer game secara publik. Bagikan terjemahan komunitas dalam format **`patch-delta.json`**.
- **Privasi**: Backend Web UI hanya mengikat ke loopback (`127.0.0.1` / `localhost`) dengan validasi `Host`, `Origin`, token sesi acak `X-Local-Token`, dan kredensial disimpan terpisah lewat memory sesi / Credential Manager OS (tidak pernah ditulis ke SQLite atau `manifest.json`).

---

## Testing & Verification

### Uji Nyata Pada Game (*Playtest Verification*)

- **Target Uji**: Sebuah game indie RPG Maker MV (*1.994 unit dialog*, Mode Gratis + Post-Edit + Layout Engine)
- **Hasil**: **1.994 / 1.994 unit** berhasil diterjemahkan (**0 dikarantina**), **4.202 string logika/skrip** tidak tersentuh, tanpa crash struktur event maupun teks terpotong di tepi kanan kotak dialog.

### Perbandingan Sebelum vs. Sesudah (`EN` &rarr; `ID`)

| Kasus Uji | Teks Sumber (`EN`) | Output Mesin Mentah | Hasil Akhir `LokaRPG` (`ID`) |
|---|---|---|---|
| **Pelindung Token Escape MV** | `\n<Aldric>Halt! Are you carrying the \C[2]Red Potion\C[0] that \N[2] asked for?` | Terjemahan memutus atau mengubah tag `<c>` / `\N[2]` | `\n<Aldric>Berhenti! Apakah kamu membawa \C[2]Red Potion\C[0] yang diminta \N[2]?` |
| **Klitik `-ku`/`-mu` & Diksi Alami** | `I must finish my study first, so that I can guide Alden tomorrow!` | `Aku harus menyelesaikan studi aku dulu, sehingga aku dapat memandu Alden besok!` | `Aku harus menyelesaikan studiku dulu, jadi aku bisa memandu Alden besok!` |
| **Anti-Kliping & Auto-Pagination** | Kalimat panjang >4 baris atau melebihi lebar kotak `816px` dengan portrait | Teks keluar batas kanan / menimpa jendela pilihan | Dibungkus berdasar piksel (`safety_margin` `0.85` / `0.82` fallback) dan dipecah aman ke halaman `101+401` berikutnya |

### Real-Tool Head-to-Head Benchmark (`EN` &rarr; `ID`, `v0.2.1`)

Pengukuran langsung (*head-to-head*) pada folder game RPG Maker MV sintetis ([`benchmarks/mv_bench_game/`](benchmarks/mv_bench_game/): `80` baris kurasi + jebakan skrip `111`/`355`/`655`/`356`/`108`, `MapInfos.json`, `MPP_ChoiceEX`, namebox Yanfly `\n<...>`, dan kotak dialog >4 baris) menggunakan mesin Python `3.13` secara *headless*:

| Tool / Pipeline | Commit | Coverage | Logic & `MapInfos` Safety | Escape & Namebox Preservation | Layout & 4-Line Safety | Forbidden Word/Format Free | Naturalness (`chrF`) | Catatan Hasil Eksekusi (`live`) |
|---|---|---:|---:|---:|---:|---:|---:|---|
| [**`LokaRPG` v0.2.1 (Mode Gratis)**](https://github.com/isyanpcr/LokaRPG) | `0.2.1` | **100.0%** | **100.0%** | **100.0%** | **100.0%** | **100.0%** | **76.21** | Selesai bersih *headless* (`3.43s`) |
| [huchukato/RPGM-Translator-Tool](https://github.com/huchukato/RPGM-Translator-Tool) | `66709f32` | 16.2% | 100.0% | 95.0% | 32.5% | 100.0% | 18.71 | Selesai *headless* (`70.65s`); cakupan parsial & tanpa auto-wrap |
| [davide97l/rpgmaker-mv-translator](https://github.com/davide97l/rpgmaker-mv-translator) | `9f262321` | N/A | N/A | N/A | N/A | N/A | N/A | Gagal di Python 3.13 (`httpx`/`googletrans`: `No module named 'cgi'`) |
| [Lord0fTurk/RPGMLocalizer](https://github.com/Lord0fTurk/RPGMLocalizer) | `25218088` | N/A | N/A | N/A | N/A | N/A | N/A | Gagal *headless* (`src/core/parsers/base.py:3` mengimpor `PyQt6`) |

#### Feature Comparison Matrix

| Kapabilitas | `LokaRPG` `v0.2.1` | `huchukato/RPGM-Translator-Tool` | `Lord0fTurk/RPGMLocalizer` | `davide97l/rpgmaker-mv-translator` |
|---|:---:|:---:|:---:|:---:|
| Pelindung Logika MV (`111`/`355`/`655`/`MapInfos`) | ✅ (`100.0%`) | ✅ (`100.0%` pada sampel) | N/A (gagal *headless*) | N/A (gagal Python 3.13) |
| Shield Namebox Yanfly `\n<...>` & Kode Kontrol MV | ✅ (`100.0%`) | Sebagian (`95.0%`) | N/A | N/A |
| Pembungkusan Piksel & Auto-Pagination 4 Baris | ✅ (`100.0%`) | ❌ (`32.5%` muat kotak) | N/A | N/A |
| Post-Edit Alami `EN`&rarr;`ID` (`-ku`/`-mu`, Anti-Kalke) | ✅ (`76.21 chrF`) | ❌ (tanpa post-edit ID) | N/A | N/A |
| CLI *Headless* Python `3.11`–`3.13` + Web UI Lokal | ✅ (`lokarpg` / `mv-id` + Web UI) | ✅ (CLI) | ❌ (terikat GUI `PyQt6`) | ❌ (dependensi `cgi` usang) |
| Mode Gratis (`$0`) + Mode AI Cerdas (BYOK / Ollama) | ✅ | Terbatas | N/A | Mode gratis saja |

Lihat laporan lengkap beserta sampel berdampingan di [benchmarks/REPORT.md](benchmarks/REPORT.md) dan metrik mentah di [benchmarks/results.json](benchmarks/results.json). Untuk mereproduksi benchmark secara lokal:

```bash
python benchmarks/run_real_tools_benchmark.py           # Benchmark head-to-head real-tool (live)
python benchmarks/run_real_tools_benchmark.py --offline # Smoke test deterministik tanpa internet
python benchmarks/run_benchmark.py --offline            # Benchmark baseline vs Google clients5 (offline)
```

### Ringkasan Automated Test Suite (`138 passed`, 100% Offline)

| Modul | Berkas Uji | Jumlah Lolos | Fokus Verifikasi |
|---|---|---|---|
| Inspector & Preflight | `tests/test_inspector.py` | 20 | Deteksi `www/data`, MZ/Enigma guard, Strict JSON BOM, font/plugin |
| Parser & Logic Scanner | `tests/test_parser.py`, `tests/test_roundtrip.py` | 13 | Ekstraksi `101/401`, `102/402`, `105/405`, pelindung `355/111/note` |
| Escape Shield & Validator | `tests/test_shield_validator.py` | 12 | Shielding `\n<...>`/HTML/spasi tag, stutter/ALL-CAPS, 3-layer invariant guard |
| SQLite Cache & TM | `tests/test_cache.py` | 9 | WAL concurrency, human-edit guard, secret guardrail |
| Mode Gratis & Post-Edit ID | `tests/test_free_translator.py` | 23 | `clients5` query params, `gtx` fallback, klitik `-ku`/`-mu`, kalke/elipsis, invalidasi hash |
| Mode AI & Auto-Profiler | `tests/test_ai_translator.py` | 18 | Gemini/DeepSeek/Groq/OpenRouter/Ollama, 3-tier kasualitas, pragmatik EN&rarr;ID |
| Layout Engine (`Pillow`) | `tests/test_layout.py` | 13 | Normalisasi ASCII, `font.getlength()`, pagination & safety margin `0.85`/`0.82` |
| QA, Builder & CLI (`lokarpg`/`mv-id`) | `tests/test_qa_builder_cli.py` | 12 | QA EN&rarr;ID (kata terlarang, tanda baca, emoji, hapax), `patch-id.zip`, `patch-delta.json`, `.xlsx`, MTool |
| Web API, Keamanan & Web UI | `tests/test_web_api.py`, `tests/test_web_ui.py` | 14 | 3-layer localhost auth, SSE cooldown retry, DPI Windows, nonce CSP |
| Benchmark Suite (`EN->ID`) | `tests/test_benchmark.py` | 4 | Skema dataset 80 baris, `chrF`, real-tool fixture & ekspor `REPORT.md`/`results.json` |
| **Total** | **12 berkas uji** | **138 passed** | Berjalan di Python `3.11`, `3.12`, dan `3.13` (GitHub Actions CI) |

### Menjalankan Pengujian Secara Lokal

```bash
pytest -v
ruff check src tests scripts/spike_roundtrip.py benchmarks/
ruff check --select E501 src tests scripts/spike_roundtrip.py benchmarks/
node --check src/rpgmv_id/web/static/app.js
```

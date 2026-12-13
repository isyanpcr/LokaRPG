<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/isyanpcr/LokaRPG/main/docs/assets/lokarpg_horizontal_dark.png" />
    <source media="(prefers-color-scheme: light)" srcset="https://raw.githubusercontent.com/isyanpcr/LokaRPG/main/docs/assets/lokarpg_horizontal_light.png" />
    <img alt="LokaRPG" src="https://raw.githubusercontent.com/isyanpcr/LokaRPG/main/docs/assets/lokarpg_horizontal_light.png" width="440" />
  </picture>
</p>

<div align="center">

Penerjemah otomatis game RPG Maker ke Bahasa Indonesia yang natural, aman dari *crash*, dan anti-terpotong. Saat ini mendukung **RPG Maker MV &amp; MZ (`EN → ID`)**, menuju **seluruh keluarga RPG Maker (`EN / JP / ZH → ID`)** di `v1.0`.

<a href="https://pypi.org/project/lokarpg/"><img src="https://img.shields.io/pypi/v/lokarpg?color=16A34A&label=PyPI&logo=pypi&logoColor=white" alt="PyPI" /></a>
<a href="https://github.com/isyanpcr/LokaRPG/actions/workflows/ci.yml"><img src="https://github.com/isyanpcr/LokaRPG/actions/workflows/ci.yml/badge.svg" alt="CI" /></a>
<img src="https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white" alt="Python 3.11+" />
<img src="https://img.shields.io/badge/License-MIT-15803D" alt="License: MIT" />
<a href="https://deepwiki.com/isyanpcr/LokaRPG"><img src="https://img.shields.io/badge/DeepWiki-Ask%20AI-4F46E5?logo=readthedocs&logoColor=white" alt="Ask DeepWiki" /></a>

[Fitur](#kenapa-lokarpg) · [Cara Pakai](#cara-pakai) · [Benchmark](#benchmark-nyata) · [Roadmap v1.0](#roadmap-menuju-v10) · [Developer](#developer)

</div>

## Kenapa LokaRPG?

- **Aman untuk event dan save game**, melindungi skrip, variabel, nama karakter, pilihan bercabang, serta struktur data game agar tidak rusak atau *crash*.
- **Teks rapi dan anti-terpotong**, mengukur lebar font layar game secara nyata dan membagi dialog panjang otomatis menjadi maksimal 4 baris per kotak.
- **Bahasa Indonesia yang mengalir**, mengubah terjemahan kaku seperti *Anda*, *gawai*, atau *studi saya* menjadi dialog natural lengkap dengan audit QA otomatis.
- **Gratis `$0` atau Mode AI**, langsung berjalan tanpa API key lewat Mode Gratis, atau hubungkan Gemini, DeepSeek, Groq, OpenRouter, maupun `Ollama` lokal.
- **Tinggal klik lewat Web UI lokal**, berjalan offline di browser komputer sendiri, dengan ekspor `patch-id.zip`, suntingan manual `review.xlsx`, dan `patch-delta.json` yang aman dibagikan ke komunitas.

## Contoh Dialog Sebelum & Sesudah (`EN → ID`)

| Sebelum (`EN`) | Sesudah (`ID`, aman *escape code* & maks. 4 baris) |
|---|---|
| `\C[6]Elder Rowan:\C[0] You hold \N[1]'s ancient crest. Bring \V[12] sunstones to the sanctum before nightfall or the seal weakens.` | `\C[6]Tetua Rowan:\C[0] Kamu memegang lambang kuno milik \N[1]. Bawa \V[12] batu surya ke tempat suci sebelum senja atau segelnya melemah.` |
| `\N[2] whispers: "Don't open \C[2]Chest #4\C[0] yet! We still have \V[7] lockpicks left and traps might trigger."` | `\N[2] berbisik: "Jangan buka \C[2]Peti #4\C[0] dulu! Kita masih punya \V[7] congkelan tersisa dan jebakan bisa aktif."` |
| `Shopkeeper: Welcome to \C[1]Dawnforge\C[0]! Current gold: \G. Need healing herbs or a sturdy shield for \N[1]?` | `Penjaga Toko: Selamat datang di \C[1]FajarTempa\C[0]! Emas saat ini: \G. Butuh ramuan penyembuh atau perisai kuat untuk \N[1]?` |
| `\C[4]Guard Captain:\C[0] Only \N[1] may pass this gate. Present \V[3] seals to unlock the eastern bridge.` | `\C[4]Kapten Pengawal:\C[0] Hanya \N[1] yang boleh melewati gerbang ini. Tunjukkan \V[3] segel untuk membuka jembatan timur.` |

## Cara Pakai

### Opsi 1: Instal Cepat lewat PyPI (Direkomendasikan)

Membutuhkan Python `3.11+`:

```bash
pip install lokarpg
lokarpg web
```

Atau jalankan langsung tanpa instalasi permanen dengan `uv`:

```bash
uvx lokarpg web
```

Setelah browser terbuka, pilih folder game RPG Maker MV atau MZ Anda, tentukan **Mode Gratis** (`$0`) atau **Mode AI**, lalu jalankan penerjemahan hingga selesai untuk mengunduh `patch-id.zip`.

### Matriks Dukungan Engine

| Engine | Status | Prefix Patch | Catatan &amp; Batasan |
|---|---|---|---|
| **RPG Maker MV** | Didukung penuh (`EN → ID`) | `www/data/` (atau `data/`) | Mendukung 4-line wrap, `YEP_*`/`MOG_*`/`MPP_ChoiceEX`, `System.json`, dan `patch-delta.json`. |
| **RPG Maker MZ** | Didukung (`Fase 1`, `EN → ID`) | `data/` | Mendukung font `System.json → advanced`, `101[4]` `speakerName`, `touchUI`/`autosave`. Aset `.png_` dipindai *read-only* dan plugin command `357`/`657` dilewati agar aman. |
| **RPG Maker VX Ace / XP** | Direncanakan (`v1.0`) | - | Masuk roadmap keluarga RPG Maker lintas bahasa (`EN / JP / ZH → ID`). |

> **Cara Pasang Patch:**
> - **RPG Maker MV:** Ekstrak `patch-id.zip` ke folder utama game (sejajar folder `www/` atau file `.exe`) untuk menimpa `www/data/`.
> - **RPG Maker MZ:** Ekstrak `patch-id.zip` ke folder utama game (sejajar folder `data/` dan file `.exe`) untuk menimpa `data/`.
> - Selalu cadangkan folder data asli sebelum menimpa berkas patch.

### Opsi 2: Unduh Langsung Paket QuickStart Windows (Tanpa Git / Terminal)

Cocok untuk pengguna Windows yang ingin cara paling praktis (membutuhkan Python `3.11+`):

1. **Unduh paket ZIP QuickStart** dari halaman resmi **[itch.io LokaRPG](https://isyanpcr.itch.io/lokarpg)**.
2. **Ekstrak** file `.zip` tersebut ke folder mana saja.
3. **Buka file `Jalankan-LokaRPG.bat`** untuk menginstal dan membuka Web UI lokal secara otomatis.

### Opsi 3: Dari Source Code (Developer / Windows `run.bat`)

1. **Unduh repositori** dengan `git clone https://github.com/isyanpcr/LokaRPG.git` (membutuhkan Python `3.11+`).
2. **Klik dua kali [`run.bat`](run.bat)** di Windows untuk membuat virtual environment dan membuka Web UI lokal secara otomatis.

<details>
<summary>Pakai lewat Terminal / CLI</summary>

Setelah instal lewat `pip install lokarpg` (atau `pip install -e ".[dev]"` dari source), perintah alias `mv-id` juga didukung penuh sejajar dengan `lokarpg` (misalnya `mv-id web --no-browser`).

```bash
lokarpg scan "<game_dir>" --provider gemini
lokarpg translate "<game_dir>" --mode free --register santai
lokarpg export "<game_dir>" --zip out/patch-id.zip --delta out/patch-delta.json --xlsx out/review.xlsx
lokarpg apply-delta "<game_v1_1>" out/patch-delta.json --out out/patch-v1_1.zip
```

</details>

## Benchmark Nyata

Uji *head-to-head* langsung pada lingkungan terisolasi (Python `3.13`) terhadap [`benchmarks/mv_bench_game/`](benchmarks/mv_bench_game/) (`80` baris dialog, menu, pilihan bercabang, dan jebakan skrip):

| Tool / Pipeline | Coverage | Logic & `MapInfos` | Escape & Namebox | Layout 4-Line | Forbidden Free | `chrF` | Status (`live`) |
|---|---:|---:|---:|---:|---:|---:|---|
| [**`LokaRPG` `v0.2.1` (Mode Gratis)**](https://github.com/isyanpcr/LokaRPG) | **100.0%** | **100.0%** | **100.0%** | **100.0%** | **100.0%** | **76.25** | Lolos *headless* (`3.61s`) |
| [huchukato/RPGM-Translator-Tool](https://github.com/huchukato/RPGM-Translator-Tool) | 100.0% | 98.6% | 92.5% | 30.0% | 96.2% | 72.24 | Venv terisolasi (`bing_turbo`, `53.30s`) |
| [Lord0fTurk/RPGMLocalizer](https://github.com/Lord0fTurk/RPGMLocalizer) | 100.0% | 97.2% | 100.0% | 30.0% | 97.5% | 71.61 | Venv `PyQt6` *offscreen* (`136.69s`) |
| Raw Google Translate (`clients5`) | 100.0% | N/A (`text-only`) | 100.0% | 30.0% | 97.5% | 68.47 | Baseline *string-only* (`1.99s`) |
| [davide97l/rpgmaker-mv-translator](https://github.com/davide97l/rpgmaker-mv-translator) | 62.5% | 100.0% | 83.8% | 47.5% | 100.0% | 14.31 | Venv + `legacy-cgi` (`50.26s`) |

Pada evaluasi **Blind LLM-as-a-Judge** (Gemini Web, 30 item diacak tanpa label), **`LokaRPG` `v0.2.1`** meraih skor **8.68/10** (**9 Menang / 18 Seri / 3 Kalah** melawan Raw Google Translate `8.28/10`).

<details>
<summary>Rincian hasil Blind LLM-as-a-Judge & tautan laporan lengkap</summary>

| System | Items Scored | Naturalness (`/10`) | Accuracy (`/10`) | RPG Tone (`/10`) | Overall (`/10`) | Wins / Ties / Losses |
|---|---:|---:|---:|---:|---:|---:|
| **LokaRPG v0.2.1 (Mode Gratis)** | 30 | **7.93** | **9.03** | **9.07** | **8.68** | **9 / 18 / 3** |
| Raw Google Translate (`clients5`) | 30 | 7.47 | 8.90 | 8.47 | 8.28 | 3 / 18 / 9 |
| `huchukato/RPGM-Translator-Tool` | 5 | 1.00 | 1.00 | 1.00 | 1.00 | 0 / 0 / 5 |

Lihat metodologi uji, contoh keluaran `www/data/`, **Feature Comparison Matrix**, dan arsip skor di [`benchmarks/REPORT.md`](benchmarks/REPORT.md).

</details>

## Roadmap Menuju v1.0

- [x] **`v0.2` (Saat ini):** RPG Maker MV &amp; MZ (Fase 1) (`EN → ID`), Mode Gratis &amp; AI, Web UI lokal, Layout Engine 4 baris, QA Bahasa Indonesia, dan benchmark 5 alat.
- [ ] **`v0.3-v0.5`:** Dukungan bahasa sumber **Jepang (`JP → ID`)** dan **Mandarin (`ZH → ID`)**, serta dukungan lanjutan **RPG Maker MZ**.
- [ ] **`v1.0`:** Lokalisasi otomatis lintas **keluarga RPG Maker** (MV, MZ, VX Ace, XP, dan varian lainnya) untuk bahasa **Inggris, Jepang, dan Mandarin → Indonesia**.

## Developer

<details>
<summary>Untuk Developer & Testing (142 tests passed)</summary>

Suite pengujian berjalan 100% offline di Python `3.11`, `3.12`, dan `3.13`:

```bash
pytest -v
ruff check src tests scripts/spike_roundtrip.py benchmarks/
ruff check --select E501 src tests scripts/spike_roundtrip.py benchmarks/
node --check src/lokarpg/web/static/app.js
python benchmarks/run_real_tools_benchmark.py --export-judge-pack
```

</details>

## Kontributor

<a href="https://github.com/isyanpcr/LokaRPG/graphs/contributors">
  <img src="https://contrib.rocks/image?repo=isyanpcr/LokaRPG" alt="Kontributor LokaRPG" />
</a>

## Lisensi

Dirilis di bawah [MIT License](LICENSE). Jangan mendistribusikan ulang `patch-id.zip` maupun berkas `data/*.json` asli milik developer game secara publik; bagikan terjemahan komunitas dalam format `patch-delta.json`.

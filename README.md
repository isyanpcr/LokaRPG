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
<a href="https://github.com/isyanpcr/LokaRPG/actions/workflows/ci.yml"><img src="https://img.shields.io/github/actions/workflow/status/isyanpcr/LokaRPG/ci.yml?branch=main&label=CI" alt="CI" height="20" /></a>
<img src="https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white" alt="Python 3.11+" />
<a href="https://github.com/isyanpcr/LokaRPG/blob/main/LICENSE"><img src="https://img.shields.io/badge/License-MIT-15803D" alt="License: MIT" /></a>
<a href="https://deepwiki.com/isyanpcr/LokaRPG"><img src="https://img.shields.io/badge/DeepWiki-Ask%20AI-4F46E5?logo=readthedocs&logoColor=white" alt="Ask DeepWiki" /></a>
<a href="https://www.bestpractices.dev/projects/17939"><img src="https://www.bestpractices.dev/projects/17939/badge" alt="OpenSSF Best Practices" /></a>

[Fitur](#kenapa-lokarpg) · [Cara Pakai](#cara-pakai) · [Benchmark](#benchmark-nyata) · [Roadmap v1.0](#roadmap-menuju-v10) · [Developer](#developer)

</div>

## Kenapa LokaRPG?

- **Aman untuk event dan save game**, melindungi skrip, variabel, nama karakter, pilihan bercabang, serta struktur data game agar tidak rusak atau *crash* (termasuk pesan pertarungan `Skills.json` `message1..2` dan `States.json` `message1..4` pada *bucket* `BATTLE_LOG`).
- **Teks rapi dan anti-terpotong**, mengukur lebar font layar game secara nyata dan membagi dialog panjang otomatis menjadi maksimal 4 baris per kotak.
- **Bahasa Indonesia yang mengalir**, mengubah terjemahan kaku seperti *Anda*, *gawai*, atau *studi saya* menjadi dialog natural lengkap dengan audit QA otomatis, dukungan *scoping* `buckets` per istilah glosarium, serta aturan kustom (`--glossary` & `--qa-rules`).
- **Mode Gratis (`$0`), Mode Hybrid, atau Mode AI Penuh**, langsung berjalan tanpa API key lewat Mode Gratis (butuh internet), gabungkan efisiensi dan kualitas dengan Mode Hybrid, atau hubungkan Gemini, DeepSeek, Groq, OpenRouter, Mistral, endpoint OpenAI-Compatible, maupun **Ollama** lokal untuk terjemahan 100% offline setelah model diunduh, lengkap dengan **Tes API Key (0 token)**, **Multi-Key Pool** (rotasi otomatis per provider), dan **Multi-Provider Fallback Chain** (failover otomatis lintas provider lewat Web UI maupun CLI `--fallback`).
- **Tinggal klik lewat Web UI lokal**, berjalan di browser komputer sendiri tanpa mengunggah file game ke server luar, hadir dengan **tema Terang/Gelap Brand Kit LokaRPG** dan **penguncian pengaturan saat proses berjalan (*state-locking*)**, unggah glosarium kustom (`--glossary`) & aturan QA (`--qa-rules`) dengan tombol unduh *starter template* YAML dan validasi *inline* untuk **Mode Gratis**, **Hybrid**, dan **AI Cerdas**, **Live Telemetry Web UI**, **Pause/Resume lintas-mode**, serta ekspor `patch-id.zip`, suntingan manual `review.xlsx` (termasuk opsi checkbox *Collapsed Review* di Web UI & `--collapsed-review` di CLI), dan `patch-delta.json` yang aman dibagikan ke komunitas.
- **CLI/CMD ramah pemula**, mendukung `lokarpg` (dan alias `mv-id`) dengan panduan cepat interaktif, bantuan `--help` terkategori berbahasa Indonesia, bar progres multi-tahap 1-baris aman 80 kolom Windows CMD (`cp1252` & `NO_COLOR`), pesan error "Penyebab & Solusi" tanpa raw traceback, serta ringkasan QA ter-dedup dan panduan pasang patch MV/MZ.

## Pratinjau Web UI

<p align="center">
  <img src="docs/previews/lokarpg_demo.gif" alt="Demo Web UI LokaRPG: memilih folder game, mengatur Mode Hybrid, memantau proses terjemahan, membuka hasil patch, lalu beralih ke Tema Gelap" width="800" />
</p>

| Tema Terang | Tema Gelap |
|---|---|
| <img src="docs/previews/01_pilih_game_light.png" alt="Tahap Pilih Game LokaRPG dalam Tema Terang" width="100%" /> | <img src="docs/previews/05_pilih_game_dark.png" alt="Tahap Pilih Game LokaRPG dalam Tema Gelap" width="100%" /> |

<details>
<summary>Lihat tangkapan layar alur lengkap (Atur Terjemahan, Proses, &amp; Hasil)</summary>

**Atur Terjemahan:** pilih Mode Gratis, Hybrid, atau AI Penuh, tes API key, dan cek perkiraan biaya sebelum mulai.

<img src="docs/previews/02_atur_terjemahan_light.png" alt="Tahap Atur Terjemahan LokaRPG dengan Mode Hybrid, provider Gemini, API key tersamar, dan perkiraan biaya" width="100%" />

**Proses:** progres langsung, urutan tahap, rincian waktu, dan catatan aktivitas terbaru.

<img src="docs/previews/03_proses_light.png" alt="Tahap Proses LokaRPG di 64% dengan urutan tahap, rincian pembagian waktu, dan catatan aktivitas terbuka" width="100%" />

**Hasil (Tema Terang):** cakupan terjemahan, catatan QA, contoh `EN → ID`, dan tombol unduh `patch-id.zip`.

<img src="docs/previews/04_hasil_light.png" alt="Tahap Hasil LokaRPG dalam Tema Terang dengan cakupan 99.6%, tabel QA bersih, dan tombol unduh patch" width="100%" />

**Hasil (Tema Gelap):** tampilan yang sama dengan palet gelap Brand Kit LokaRPG.

<img src="docs/previews/06_hasil_dark.png" alt="Tahap Hasil LokaRPG dalam Tema Gelap dengan ringkasan cakupan dan tombol unduh patch" width="100%" />

</details>

## Contoh Dialog Sebelum & Sesudah (`EN → ID`)

| Sebelum (`EN`) | Sesudah (`ID`, aman *escape code* & maks. 4 baris) |
|---|---|
| `\C[6]Elder Rowan:\C[0] You hold \N[1]'s ancient crest. Bring \V[12] sunstones to the sanctum before nightfall or the seal weakens.` | `\C[6]Tetua Rowan:\C[0] Kamu memegang lambang kuno milik \N[1]. Bawa \V[12] batu surya ke tempat suci sebelum senja atau segelnya melemah.` |
| `\N[2] whispers: "Don't open \C[2]Chest #4\C[0] yet! We still have \V[7] lockpicks left and traps might trigger."` | `\N[2] berbisik: "Jangan buka \C[2]Peti #4\C[0] dulu! Kita masih punya \V[7] congkelan tersisa dan jebakan bisa aktif."` |
| `Shopkeeper: Welcome to \C[1]Dawnforge\C[0]! Current gold: \G. Need healing herbs or a sturdy shield for \N[1]?` | `Penjaga Toko: Selamat datang di \C[1]FajarTempa\C[0]! Emas saat ini: \G. Butuh ramuan penyembuh atau perisai kuat untuk \N[1]?` |
| `\C[4]Guard Captain:\C[0] Only \N[1] may pass this gate. Present \V[3] seals to unlock the eastern bridge.` | `\C[4]Kapten Pengawal:\C[0] Hanya \N[1] yang boleh melewati gerbang ini. Tunjukkan \V[3] segel untuk membuka jembatan timur.` |

## Cara Pakai

> **Info Koneksi:** Instalasi dependensi awal (`pip install`, `uvx`, atau `run.bat`) serta penerjemahan **Mode Gratis** dan AI cloud membutuhkan koneksi internet aktif. Untuk terjemahan **100% offline** setelah mengunduh model, gunakan [Mode Offline (Ollama)](#mode-offline-ollama).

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

Setelah browser terbuka, pilih folder game RPG Maker MV atau MZ Anda, tentukan **Mode Gratis** (`$0`), **Mode Hybrid**, atau **Mode AI**, lalu jalankan penerjemahan hingga selesai untuk mengunduh `patch-id.zip`.

### Matriks Dukungan Engine

| Engine | Status | Prefix Patch | Catatan &amp; Batasan |
|---|---|---|---|
| **RPG Maker MV** | Didukung penuh (`EN → ID`) | `www/data/` (atau `data/`) | Mendukung 4-line wrap, `YEP_*`/`MOG_*`/`MPP_ChoiceEX`, `System.json`, pesan pertarungan `Skills.json`/`States.json` (`BATTLE_LOG`), dan `patch-delta.json`. |
| **RPG Maker MZ** | Didukung (`Fase 1 & 2`, `EN → ID`) | `data/` | Mendukung `System.json → advanced`, `Skills.json`/`States.json` (`BATTLE_LOG`), `101[4]` `speakerName`, `VisuMZ_0_CoreEngine`/`VisuMZ_1_MessageCore` (tag &amp; layout), `GALV_MessageBustsMZ`, `FOSSIL`, `DKTools_Localization`, `CGMZ_MenuCommandWindow`, dan `touchUI`/`autosave`. Aset `.png_` serta plugin command `357`/`657` dipindai *read-only* untuk proteksi logika dan dilewati dari terjemahan agar aman. |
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
2. **Klik dua kali [`run.bat`](https://github.com/isyanpcr/LokaRPG/blob/main/run.bat)** di Windows untuk membuat virtual environment dan membuka Web UI lokal secara otomatis.

<details>
<summary>Pakai lewat Terminal / CLI</summary>

Setelah instal lewat `pip install lokarpg` (atau `pip install -e ".[dev]"` dari source), perintah alias `mv-id` juga didukung penuh sejajar dengan `lokarpg` (misalnya `mv-id web --no-browser`).

```bash
lokarpg scan "<game_dir>" --provider gemini
lokarpg translate "<game_dir>" --mode free --register santai
lokarpg translate "<game_dir>" --mode hybrid --provider gemini --billing-tier free --register santai --glossary glossary.yaml --qa-rules qa_rules.yaml
lokarpg translate "<game_dir>" --resume "<job_id>" --mode free
lokarpg export "<game_dir>" --zip out/patch-id.zip --delta out/patch-delta.json --xlsx out/review.xlsx --collapsed-review
lokarpg apply-delta "<game_v1_1>" out/patch-delta.json --out out/patch-v1_1.zip
```

Flag `--collapsed-review` menggabungkan baris `Review` yang identik pada `review.xlsx` (dengan kolom `occurrence_count` &amp; `unit_ids`), dan `import_review_xlsx` otomatis melakukan *fan-out* terjemahan ke seluruh `unit_id` anggota grup saat re-impor. Istilah pada berkas `--glossary` juga mendukung daftar `buckets` opsional (misalnya `["UI_MENU", "BATTLE_LOG"]`) untuk membatasi cakupan konteks istilah polisemik.

</details>

### Mode Offline (Ollama)

Untuk menerjemahkan **100% offline** tanpa API key dan tanpa koneksi internet saat proses terjemahan:

1. **Pasang Ollama** dari [ollama.com/download](https://ollama.com/download) dan pastikan aplikasi Ollama sedang berjalan.
2. **Unduh model sekali saat online** lewat terminal:
   ```bash
   ollama pull gemma4:12b
   # atau model lebih ringan:
   ollama pull qwen3:8b
   ```
3. **Pilih Ollama di LokaRPG:** pada Web UI buka **Mode AI**, atur provider ke **Ollama (Lokal Offline)**, lalu pilih model yang sudah diunduh (atau lewat CLI: `lokarpg translate "<game_dir>" --mode ai --provider ollama --model gemma4:12b`).

- **Estimasi ruang penyimpanan:** sekitar `~1 GB` untuk instalasi standar LokaRPG, atau `~10-15 GB` jika menyertakan Ollama dan satu model lokal.

## Benchmark Nyata

Uji *head-to-head* langsung pada lingkungan terisolasi terhadap [`benchmarks/mv_bench_game/`](https://github.com/isyanpcr/LokaRPG/tree/main/benchmarks/mv_bench_game) (`80` baris dialog, menu, pilihan bercabang, dan jebakan skrip; model AI `gemini-3.5-flash-lite`):

| Tool / Pipeline | Coverage | Logic & `MapInfos` | Escape & Namebox | Layout 4-Line | Forbidden Free | `chrF` | Status (`live`) |
|---|---:|---:|---:|---:|---:|---:|---|
| [**`LokaRPG` `v0.3.0` (Mode Hybrid)**](https://github.com/isyanpcr/LokaRPG) | **100.0%** | **100.0%** | **100.0%** | **100.0%** | 96.2% | **80.17** | `gemini-3.5-flash-lite` (`26.83s`, `6` req AI) |
| [**`LokaRPG` `v0.3.0` (Mode AI Penuh)**](https://github.com/isyanpcr/LokaRPG) | **100.0%** | **100.0%** | **100.0%** | **100.0%** | 97.5% | 79.39 | `gemini-3.5-flash-lite` (`21.46s`, `5` req AI) |
| [**`LokaRPG` `v0.3.0` (Mode Gratis)**](https://github.com/isyanpcr/LokaRPG) | **100.0%** | **100.0%** | **100.0%** | **100.0%** | **100.0%** | 76.50 | Lolos *headless* (`4.69s`, `0` req AI) |
| Raw Gemini (tanpa LokaRPG) | 100.0% | N/A (`text-only`) | 100.0% | 27.5% | 95.0% | 76.98 | `gemini-3.5-flash-lite` (`8.13s`, `2` req AI) |
| [huchukato/RPGM-Translator-Tool](https://github.com/huchukato/RPGM-Translator-Tool) | 100.0% | 98.6% | 92.5% | 30.0% | 96.2% | 72.24 | Venv terisolasi (`bing_turbo`, `53.30s`) |
| [Lord0fTurk/RPGMLocalizer](https://github.com/Lord0fTurk/RPGMLocalizer) | 100.0% | 97.2% | 100.0% | 30.0% | 97.5% | 71.61 | Venv `PyQt6` *offscreen* (`136.69s`) |
| Raw Google Translate (`clients5`) | 100.0% | N/A (`text-only`) | 100.0% | 30.0% | 97.5% | 68.47 | Baseline *string-only* (`1.99s`) |
| [davide97l/rpgmaker-mv-translator](https://github.com/davide97l/rpgmaker-mv-translator) | 62.5% | 100.0% | 83.8% | 47.5% | 100.0% | 14.31 | Venv + `legacy-cgi` (`50.26s`) |

Pada evaluasi **Blind LLM-as-a-Judge 2 Juri** (Gemini Web & Claude, 30 item teracak x 2 juri = 60 penilaian, `seed=42`), **`LokaRPG` `v0.3.0` (Mode Hybrid)** meraih skor rata-rata tertinggi **9.22/10** (`22/60` menang) dan `chrF` tertinggi **80.17** sekaligus menjaga **100%** keamanan *Logic*, *Escape*, dan *Layout 4-Line*, sementara `Raw Gemini (tanpa LokaRPG)` hanya meraih `9.14/10` (`14/60` menang) dengan keamanan *Layout 4-Line* hanya **27.5%** (`N/A` *Logic*).

<details>
<summary>Rincian hasil Blind LLM-as-a-Judge 2 Juri & tautan laporan lengkap</summary>

| System | Gemini Web (`/10`) | Menang (Gemini) | Claude (`/10`) | Menang (Claude) | Rata-rata (`/10`) | Total Menang (`60`) |
|---|---:|---:|---:|---:|---:|---:|
| **`LokaRPG v0.3.0 (Mode Hybrid)`** | **9.28** | **9W** | **9.16** | **13W** | **9.22/10** | **22/60** |
| `Raw Gemini (tanpa LokaRPG)` | 9.26 | 8W | 9.02 | 6W | 9.14/10 | 14/60 |
| `LokaRPG v0.3.0 (Mode AI Penuh)` | 9.16 | 7W | 8.72 | 7W | 8.94/10 | 14/60 |
| `LokaRPG v0.3.0 (Mode Gratis)` | 8.96 | 6W | 8.79 | 4W | 8.88/10 | 10/60 |
| `Raw Google Translate (clients5)` | 8.62 | 0W | 8.43 | 0W | 8.53/10 | 0/60 |

Lihat metodologi uji, contoh keluaran `www/data/`, **Feature Comparison Matrix**, dan arsip skor di [`benchmarks/REPORT.md`](https://github.com/isyanpcr/LokaRPG/blob/main/benchmarks/REPORT.md).

</details>

## Roadmap Menuju v1.0

- [x] **`v0.2`:** RPG Maker MV (`EN → ID`), Mode Gratis &amp; AI, Web UI lokal, Layout Engine 4 baris, QA Bahasa Indonesia, dan benchmark 5 alat.
- [x] **`v0.3` (Saat ini):** RPG Maker MZ (Fase 1 &amp; 2: VisuStella &amp; FOSSIL), Mode Hybrid, multi-provider AI (termasuk Ollama Offline), Pause/Resume lintas-mode, serta panel Live Telemetry Web UI.
- [ ] **`v0.4-v0.5`:** Dukungan bahasa sumber **Jepang (`JP → ID`)** dan **Mandarin (`ZH → ID`)**, serta dukungan lanjutan **RPG Maker MZ** (misalnya plugin command `357`/`657` dan dekripsi aset).
- [ ] **`v1.0`:** Lokalisasi otomatis lintas **keluarga RPG Maker** (MV, MZ, VX Ace, XP, dan varian lainnya) untuk bahasa **Inggris, Jepang, dan Mandarin → Indonesia**.

## Developer

<details>
<summary>Untuk Developer & Testing (505 tests passed)</summary>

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
  <img src="https://contrib.rocks/image?repo=isyanpcr/LokaRPG&v=2" alt="Kontributor LokaRPG" />
</a>

## Lisensi

Dirilis di bawah [MIT License](https://github.com/isyanpcr/LokaRPG/blob/main/LICENSE). Jangan mendistribusikan ulang `patch-id.zip` maupun berkas `data/*.json` asli milik developer game secara publik; bagikan terjemahan komunitas dalam format `patch-delta.json`.

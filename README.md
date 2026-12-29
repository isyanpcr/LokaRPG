<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/isyanpcr/LokaRPG/main/docs/assets/lokarpg_horizontal_dark.png" />
    <source media="(prefers-color-scheme: light)" srcset="https://raw.githubusercontent.com/isyanpcr/LokaRPG/main/docs/assets/lokarpg_horizontal_light.png" />
    <img alt="LokaRPG" src="https://raw.githubusercontent.com/isyanpcr/LokaRPG/main/docs/assets/lokarpg_horizontal_light.png" width="420" />
  </picture>
</p>

<div align="center">

**Bahasa Indonesia** | [English](README_EN.md)

Alat lokalisasi game RPG Maker MV & MZ (`EN/JP → ID`) yang menjaga logika event tetap aman dan teks tidak terpotong.

<a href="https://pypi.org/project/lokarpg/"><img src="https://img.shields.io/pypi/v/lokarpg?color=16A34A&label=PyPI&logo=pypi&logoColor=white" alt="PyPI" /></a>
<a href="https://github.com/isyanpcr/LokaRPG/actions/workflows/ci.yml"><img src="https://img.shields.io/github/actions/workflow/status/isyanpcr/LokaRPG/ci.yml?branch=main&label=CI" alt="CI" height="20" /></a>
<img src="https://img.shields.io/badge/Python-3.11--3.14-3776AB?logo=python&logoColor=white" alt="Python 3.11-3.14" />
<a href="https://github.com/isyanpcr/LokaRPG/blob/main/LICENSE"><img src="https://img.shields.io/badge/License-MIT-15803D" alt="License: MIT" /></a>
<a href="https://www.bestpractices.dev/projects/17939"><img src="https://www.bestpractices.dev/projects/17939/badge" alt="OpenSSF Best Practices" /></a>

[Fitur](#kenapa-lokarpg) · [Cara Pakai](#cara-pakai) · [Pratinjau](#pratinjau-web-ui) · [Instalasi](#instalasi) · [Engine](#dukungan-engine--format) · [Benchmark](#benchmark-nyata) · [Roadmap](#roadmap)

</div>

## Kenapa LokaRPG?

- **Aman untuk event dan save game:** escape code, variabel, nama karakter, pilihan bercabang, dan `MapInfos.json` dilindungi agar patch tidak merusak skrip.
- **Anti-terpotong otomatis:** lebar font diukur langsung dan dialog panjang dibungkus maksimal 4 baris per kotak, termasuk saat pergantian *standalone namebox* di tengah dialog.
- **Bahasa Indonesia natural & QA ketat:** post-editing merapikan pronoun, calque kaku, spasi kurung, dan tanda baca, dilengkapi audit QA, auto-repair selektif, serta glosarium dan aturan kustom (`--glossary`, `--qa-rules`).
- **Fleksibel (`$0` sampai AI lokal):** pilih Mode Gratis (Google Web / Chrome-Edge on-device), Mode Hybrid, AI cloud/OpenAI-compatible, atau Ollama lokal.
- **Tinggal klik lewat Web UI lokal:** jalankan di browser sendiri tanpa mengunggah file game, lengkap dengan editor 2-panel pasca-terjemah, **Simulator WYSIWYG** dialog, dan ekspor `<NamaGame>_patch_id.zip`, `review.xlsx`, Gettext **`.po`**, serta `patch-delta.json`.
- **Aman untuk JoiPlay, Save-Safe & QA lapangan:** profil layout `joiplay-safe`, mode `--save-safe` untuk mengunci slot perintah `401`/`405`, server **MCP** stdio read-only (`lokarpg[mcp]`), dan plugin **`LokaRPG_QAReporter.js`** (`F7` tangkap layar + konteks dialog).

## Pratinjau Web UI

<p align="center">
  <img src="docs/previews/lokarpg_demo.gif" alt="Demo Web UI LokaRPG" width="760" />
</p>

| Tema Terang | Tema Gelap |
|---|---|
| <img src="docs/previews/01_pilih_game_light.png" alt="Pilih Game (Tema Terang)" width="100%" /> | <img src="docs/previews/05_pilih_game_dark.png" alt="Pilih Game (Tema Gelap)" width="100%" /> |

| Sebelum (`EN` / `JP`) | Sesudah (`ID`, aman escape & 4 baris) |
|---|---|
| `\C[6]Elder Rowan:\C[0] You hold \N[1]'s ancient crest. Bring \V[12] sunstones before nightfall.` | `\C[6]Tetua Rowan:\C[0] Kamu memegang lambang kuno milik \N[1]. Bawa \V[12] batu surya sebelum senja.` |
| `Shopkeeper: Welcome to \C[1]Dawnforge\C[0]! Gold: \G. Need herbs for \N[1]?` | `Penjaga Toko: Selamat datang di \C[1]FajarTempa\C[0]! Emas: \G. Butuh ramuan untuk \N[1]?` |
| `%1は沈黙している…` | `%1 sedang terdiam...` |

## Instalasi

> **Prasyarat singkat:**
> - **Python:** `3.11` sampai `3.14` (wajib untuk instalasi PyPI dan dari source).
> - **Ruang disk:** `~1 GB` untuk instalasi standar LokaRPG, atau `10-15 GB` jika memakai Ollama beserta satu model lokal.
> - **Koneksi:** Instalasi awal, Google Web, dan AI cloud membutuhkan koneksi internet. Pemrosesan **100% offline** tersedia lewat Chrome/Edge on-device atau Ollama setelah model terunduh.

### 1. Windows Tanpa Terminal (Portable ZIP - Paling Mudah)

1. Unduh **`LokaRPG-windows-portable.zip`** terbaru dari [GitHub Releases](https://github.com/isyanpcr/LokaRPG/releases) atau [itch.io LokaRPG](https://isyanpcr.itch.io/lokarpg).
2. Jika muncul blokir **Windows SmartScreen**, klik kanan file ZIP (atau `LokaRPG.cmd`) → **Properties** → centang **Unblock** → **Apply** → **OK**.
3. Ekstrak seluruh isi arsip ke folder yang mudah diakses (misalnya `Documents\LokaRPG`).
4. Klik ganda **`LokaRPG.cmd`**; launcher otomatis mencari port localhost kosong mulai dari `18470` lalu membuka Web UI di browser.

### 2. Via PyPI: Windows, macOS, Linux (Disarankan)

```bash
# Pasang LokaRPG
pip install lokarpg
pip install "lokarpg[mcp]"      # opsional: server MCP stdio read-only (mcp>=2,<3)
pip install "lokarpg[bench]"    # opsional: runner LokaBench-ID Lite chrF++ (sacrebleu)

# Jalankan Web UI lokal
lokarpg web

# Alternatif tanpa install permanen (butuh uv)
uvx lokarpg web

# Perbarui ke versi terbaru
pip install -U lokarpg
```

### 3. Dari Source (Developer / Kontributor)

```bash
git clone https://github.com/isyanpcr/LokaRPG.git
cd LokaRPG
```

- **Windows:** klik ganda atau jalankan [`run.bat`](https://github.com/isyanpcr/LokaRPG/blob/main/run.bat) (otomatis menyiapkan `.venv`, memasang dependensi, dan membuka Web UI).
- **Linux / macOS:**

```bash
python -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
lokarpg web
```

## Cara Pakai

> **Catatan koneksi:** Mode Gratis (Google Web) dan AI cloud membutuhkan koneksi internet. Untuk alur **100% offline** setelah model terunduh, gunakan Chrome/Edge on-device atau [Mode Offline (Ollama)](#mode-offline-ollama). Jika belum memasang LokaRPG, lihat bagian [Instalasi](#instalasi) (`pip install lokarpg` atau `run.bat` di Windows).

### Alur Cepat Web UI

1. Jalankan `lokarpg web` (atau `LokaRPG.cmd` / `run.bat`), lalu biarkan browser membuka antarmuka lokal `http://127.0.0.1:18470` (bergeser otomatis ke `18471+` bila port sibuk).
2. Pilih folder game RPG Maker MV atau MZ (atau unggah arsip data) lalu klik pindai.
3. Pilih mode terjemahan (Gratis, Hybrid, AI Cloud, atau Ollama), atur bahasa sumber (`auto`, `en`, `ja`), profil layout (`default` / `joiplay-safe`), opsi **Save-Safe**, dan gaya bahasa, lalu mulai proses.
4. Tinjau hasil di **Editor 2-panel** + pratinjau **WYSIWYG** (gunakan filter **Karantina** / **Perlu Cek**, edit manual, atau klik **Tolak Perbaikan AI** bila perlu), lalu unduh `<NamaGame>_patch_id.zip`.

### Memilih Mode Terjemahan

| Mode | Biaya | Koneksi | Cocok Untuk |
|---|---|---|---|
| **Gratis Google Web** | `$0` | Butuh internet | Uji cepat tanpa API key |
| **Gratis Chrome/Edge On-Device** | `$0` | **100% offline** setelah unduh model | Chrome 138+ / Edge 148+, tanpa batas `429` |
| **Hybrid / AI Cloud** | Free tier / BYOK | Butuh internet | Dialog paling natural dengan biaya hemat (Gemini, OpenRouter, DeepSeek, Groq, OpenAI-compat) |
| **AI Lokal (Ollama / LM Studio)** | `$0` | **100% offline** setelah unduh model | Privasi penuh di PC sendiri tanpa kuota API |

### Memasang Patch ke Game

1. **Cadangkan** folder `data/` (MZ) atau `www/data/` (MV) sebelum menimpa file apa pun.
2. Ekstrak `<NamaGame>_patch_id.zip` ke folder utama game (tempat file eksekusi game berada).
3. Untuk berbagi terjemahan ke komunitas tanpa menyertakan aset developer game, bagikan file **`patch-delta.json`** agar pemain lain bisa menerapkan patch lewat `lokarpg apply-delta`.

### Mode Offline (Ollama)

1. Pasang Ollama dari [ollama.com/download](https://ollama.com/download) dan pastikan aplikasinya berjalan.
2. Unduh model sekali saat online:
   ```bash
   ollama pull gemma4:12b
   # atau model lebih ringan:
   ollama pull qwen3:8b
   ```
3. Pilih provider **Ollama** di Web UI (Mode AI), atau jalankan `lokarpg translate "<game_dir>" --mode ai --provider ollama --model gemma4:12b`.

- **Estimasi disk:** `~1 GB` untuk instalasi standar LokaRPG, atau `10-15 GB` jika menyertakan Ollama beserta satu model lokal.

<details>
<summary>Pakai lewat CLI (<code>lokarpg</code> / alias <code>mv-id</code>)</summary>

```bash
# Pindai game & estimasi biaya
lokarpg scan "<game_dir>" --provider gemini

# Terjemah Mode Gratis (EN -> ID)
lokarpg translate "<game_dir>" --mode free --register santai

# Terjemah Mode Hybrid (JP -> ID) dengan glosarium, aturan QA, mode Save-Safe, JoiPlay-safe, & Batch API
lokarpg translate "<game_dir>" --source ja --mode hybrid --provider gemini --glossary glossary.yaml --qa-rules qa_rules.yaml --save-safe --layout-profile joiplay-safe
lokarpg translate "<game_dir>" --mode ai --provider gemini --batch-api

# Ekspor paket patch ZIP, delta komunitas, Excel review, dan katalog Gettext .po
lokarpg export "<game_dir>" --zip out/NamaGame_patch_id.zip --delta out/patch-delta.json --xlsx out/review.xlsx --collapsed-review --po out/game_id.po

# Impor ulang hasil suntingan Gettext .po dari Poedit / Weblate / Crowdin
lokarpg import-po "<game_dir>" out/game_id.po

# Jalankan server MCP stdio read-only (butuh extra: pip install "lokarpg[mcp]")
lokarpg mcp
# atau langsung lewat entry point:
lokarpg-mcp

# Terapkan patch-delta.json ke versi game terbaru
lokarpg apply-delta "<game_v1_1>" out/patch-delta.json --out out/patch-v1_1.zip
```

</details>

## Dukungan Engine & Format

- **RPG Maker MV (`www/data/`):** dukungan penuh `EN/JP → ID`, escape/ruby JP, `YEP_*`, `MOG_*`, `MPP_ChoiceEX`, `MPP_MessageEX`, `System.json`, dan `BATTLE_LOG`.
- **RPG Maker MZ (`data/`):** dukungan `EN/JP → ID`, `VisuMZ_*`, `101[4]` speakerName, `System.json → advanced`, `BATTLE_LOG`, shielding `${...}`, serta proteksi plugin command `357` (teks aman didukung; baris metadata editor `657` dilewati otomatis).
- **Format impor / ekspor:** `<NamaGame>_patch_id.zip` (siap pakai lokal), `patch-delta.json` (distribusi komunitas aman), `review.xlsx` (koreksi manusia di Excel), **Gettext `.po`** (`polib`, kompatibel Poedit/Weblate/Crowdin), **Hendrix CSV** (fallback `utf-8-sig` aman untuk karakter di luar CP932), dan **MTool JSON**.
- **Alat QA & Integrasi:** plugin RPG Maker MV/MZ **`LokaRPG_QAReporter.js`** (`F7`, simpan PNG+JSON ke `./qa_reports/` di NW.js atau unduhan PNG lokal + tautan Issue teks-saja di JoiPlay/browser), **server MCP** stdio read-only (`lokarpg[mcp]` memakai `MCPServer` `mcp>=2,<3`), serta **LokaBench-ID Lite** (`40` item uji `EN/JP → ID`, skor `chrF++` via `sacrebleu`).
- **VX Ace / XP:** direncanakan pada roadmap `v1.0`.

## Benchmark Nyata

Ringkasan pengujian **`LokaRPG v0.4.0`** (`80` unit uji sintetis MIT-safe, `gemini-3.5-flash-lite` Free tier, cold cache):

| Pipeline | Coverage | Escape | Layout 4-Line | `chrF` | Blind Judge |
|---|---:|---:|---:|---:|---:|
| **`LokaRPG v0.4.0` (Mode Gratis)** | **100.0%** | **100.0%** | **100.0%** | 75.28 | 4.62 / 5.0 |
| **`LokaRPG v0.4.0` (Mode Hybrid)** | **100.0%** | **100.0%** | **100.0%** | **77.80** | **4.70 / 5.0** |
| **`LokaRPG v0.4.0` (Mode AI Penuh)** | **100.0%** | **100.0%** | **100.0%** | 74.87 | 4.43 / 5.0 |
| Raw Gemini (tanpa Shield/Layout/QA) | 100.0% | 100.0% | 27.5% | 75.79 | 4.67 / 5.0 |

Rincian lengkap dan benchmark game nyata RPG Maker MZ (`Game-A`, `975` unit) tersedia di [`benchmarks/REPORT.md`](https://github.com/isyanpcr/LokaRPG/blob/main/benchmarks/REPORT.md). LokaRPG `v0.4.8` juga menyertakan **LokaBench-ID Lite** (`40` item uji `EN/JP → ID`, skor `chrF++` via `sacrebleu` dan tingkat kelulusan QA).

## Roadmap

- [x] **`v0.2`:** RPG Maker MV (`EN → ID`), Mode Gratis & AI, Web UI lokal, Layout 4 baris, QA.
- [x] **`v0.3`:** RPG Maker MZ, Mode Hybrid, Ollama lokal, Pause/Resume, telemetry.
- [x] **`v0.4.7`:** Chrome on-device, editor 2-panel + kontrol **Tolak Perbaikan AI**, `JP → ID` Hybrid/auto-repair terparalel, Hendrix CSV fallback `utf-8-sig`, shared transport & reservasi pacer, serta dukungan Python `3.14`.
- [x] **`v0.4.8`:** Paket portabel Windows (`LokaRPG-windows-portable.zip` + `LokaRPG.cmd` auto-port `18470+`), **JoiPlay-Safe** & **Save-Safe**, Simulator **WYSIWYG**, server **MCP** read-only (`lokarpg[mcp]`), Gettext **`.po`** (`polib`), plugin **`LokaRPG_QAReporter.js`**, **LokaBench-ID Lite** (`chrF++`), serta penguatan keamanan/CI.
- [x] **`v0.4.9` (Saat ini):** Log Aktivitas Web UI real-time dengan redaksi path lokal, penjaga draf editor & sinkronisasi antar-tab, UX mode **Campuran Pintar**, Batch API v2 deterministik & `AsyncCacheWriter` tahan timeout, pengerasan parser JS/layout/QA `EN/JP → ID` linear `O(n)`, serta penguatan gerbang CI & packaging.
- [ ] **`v0.5`:** Cakupan field `JP → ID` lanjutan serta `ZH → ID`.
- [ ] **`v1.0`:** Lintas keluarga RPG Maker (`EN / JP / ZH → ID`).

Riwayat perubahan lengkap ada di [`CHANGELOG.md`](https://github.com/isyanpcr/LokaRPG/blob/main/CHANGELOG.md).

## Developer, Keamanan & Lisensi

<details>
<summary>Perintah verifikasi developer</summary>

```bash
pytest -q
ruff check .
ruff format --check .
node --check src/lokarpg/web/static/app.js
node --check src/lokarpg/web/static/editor.js
node --check src/lokarpg/web/static/vendor/tanstack-virtual-core.js
node --check src/lokarpg/data/plugins/LokaRPG_QAReporter.js
```

</details>

Laporkan celah keamanan sesuai [`SECURITY.md`](https://github.com/isyanpcr/LokaRPG/blob/main/SECURITY.md). Repositori: [github.com/isyanpcr/LokaRPG](https://github.com/isyanpcr/LokaRPG).

Dirilis di bawah [MIT License](https://github.com/isyanpcr/LokaRPG/blob/main/LICENSE). Jangan mendistribusikan ulang `<NamaGame>_patch_id.zip` maupun berkas `data/*.json` asli milik developer game; bagikan terjemahan komunitas dalam format `patch-delta.json`.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/isyanpcr/LokaRPG/main/docs/assets/lokarpg_horizontal_dark.png" />
    <source media="(prefers-color-scheme: light)" srcset="https://raw.githubusercontent.com/isyanpcr/LokaRPG/main/docs/assets/lokarpg_horizontal_light.png" />
    <img alt="LokaRPG" src="https://raw.githubusercontent.com/isyanpcr/LokaRPG/main/docs/assets/lokarpg_horizontal_light.png" width="420" />
  </picture>
</p>

<div align="center">

Alat lokalisasi game RPG Maker MV &amp; MZ (`EN/JP → ID`) yang menjaga logika event tetap aman dan teks tidak terpotong.

<a href="https://pypi.org/project/lokarpg/"><img src="https://img.shields.io/pypi/v/lokarpg?color=16A34A&label=PyPI&logo=pypi&logoColor=white" alt="PyPI" /></a>
<a href="https://github.com/isyanpcr/LokaRPG/actions/workflows/ci.yml"><img src="https://img.shields.io/github/actions/workflow/status/isyanpcr/LokaRPG/ci.yml?branch=main&label=CI" alt="CI" height="20" /></a>
<img src="https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white" alt="Python 3.11+" />
<a href="https://github.com/isyanpcr/LokaRPG/blob/main/LICENSE"><img src="https://img.shields.io/badge/License-MIT-15803D" alt="License: MIT" /></a>
<a href="https://www.bestpractices.dev/projects/17939"><img src="https://www.bestpractices.dev/projects/17939/badge" alt="OpenSSF Best Practices" /></a>

[Fitur](#kenapa-lokarpg) · [Cara Pakai](#cara-pakai) · [Benchmark](#benchmark-nyata) · [Lisensi](#developer--lisensi)

</div>

## Kenapa LokaRPG?

- **Aman untuk event dan save game:** escape code, variabel, nama karakter, pilihan bercabang, dan `MapInfos.json` dilindungi agar patch tidak merusak skrip.
- **Anti-terpotong otomatis:** lebar font diukur langsung dan dialog panjang dibungkus maksimal 4 baris per kotak.
- **Bahasa Indonesia natural:** post-editing merapikan pronoun, calque kaku, dan tanda baca, dengan audit QA otomatis plus dukungan glosarium/aturan kustom (`--glossary`, `--qa-rules`).
- **Fleksibel (`$0` sampai AI lokal):** pilih Mode Gratis (Google Web / Chrome-Edge on-device), Mode Hybrid, AI cloud/OpenAI-compatible, atau Ollama lokal.
- **Tinggal klik lewat Web UI lokal:** jalankan di browser sendiri tanpa mengunggah file game, lengkap dengan editor 2-panel pasca-terjemah dan ekspor `patch-id.zip`, `review.xlsx`, serta `patch-delta.json`.

## Pratinjau Web UI

<p align="center">
  <img src="docs/previews/lokarpg_demo.gif" alt="Demo Web UI LokaRPG" width="760" />
</p>

| Tema Terang | Tema Gelap |
|---|---|
| <img src="docs/previews/01_pilih_game_light.png" alt="Pilih Game (Tema Terang)" width="100%" /> | <img src="docs/previews/05_pilih_game_dark.png" alt="Pilih Game (Tema Gelap)" width="100%" /> |

| Sebelum (`EN`) | Sesudah (`ID`, aman escape &amp; 4 baris) |
|---|---|
| `\C[6]Elder Rowan:\C[0] You hold \N[1]'s ancient crest. Bring \V[12] sunstones before nightfall.` | `\C[6]Tetua Rowan:\C[0] Kamu memegang lambang kuno milik \N[1]. Bawa \V[12] batu surya sebelum senja.` |
| `Shopkeeper: Welcome to \C[1]Dawnforge\C[0]! Gold: \G. Need herbs for \N[1]?` | `Penjaga Toko: Selamat datang di \C[1]FajarTempa\C[0]! Emas: \G. Butuh ramuan untuk \N[1]?` |

## Cara Pakai

> **Koneksi:** Instalasi awal, **Mode Gratis** (Google Web), dan AI cloud membutuhkan koneksi internet. Untuk pemrosesan **100% offline** setelah model terunduh, gunakan Chrome/Edge on-device atau [Mode Offline (Ollama)](#mode-offline-ollama).

### Instalasi &amp; Jalankan

- **PyPI (disarankan, Python `3.11+`):** `pip install lokarpg` lalu jalankan `lokarpg web` (atau langsung via `uvx lokarpg web`).
- **Windows QuickStart (tanpa terminal):** unduh paket ZIP di [itch.io LokaRPG](https://isyanpcr.itch.io/lokarpg), ekstrak, lalu buka `Jalankan-LokaRPG.bat`.
- **Dari source:** `git clone https://github.com/isyanpcr/LokaRPG.git`, lalu jalankan [`run.bat`](https://github.com/isyanpcr/LokaRPG/blob/main/run.bat) di Windows.

| Mode | Biaya | Koneksi | Catatan |
|---|---|---|---|
| **Gratis Google Web** | `$0` | Butuh internet | Uji cepat tanpa API key |
| **Gratis Chrome/Edge On-Device** | `$0` | **100% offline** setelah unduh model | Chrome 138+ / Edge 148+, tanpa batas `429` |
| **Hybrid / AI Cloud** | Free tier / BYOK | Butuh internet | Kualitas dialog paling natural dengan biaya hemat |
| **AI Lokal (Ollama / LM Studio)** | `$0` | **100% offline** setelah unduh model | Privasi penuh di PC sendiri |

**Dukungan engine (`v0.4.5`):**
- **RPG Maker MV (`www/data/`):** dukungan penuh `EN/JP → ID`, escape/ruby JP, `YEP_*`/`MOG_*`/`MPP_ChoiceEX`/`MPP_MessageEX`, `System.json`, dan `BATTLE_LOG`.
- **RPG Maker MZ (`data/`):** dukungan `EN/JP → ID`, `VisuMZ_*`, `101[4]` speakerName, `System.json → advanced`, `BATTLE_LOG`, dan shielding `${...}`. Plugin command `357`/`657` tetap read-only demi keamanan runtime.
- **VX Ace / XP:** direncanakan pada roadmap `v1.0`. Ekstrak `patch-id.zip` ke folder utama game setelah mencadangkan data asli.

<details>
<summary>Pakai lewat CLI (`lokarpg` / alias `mv-id`)</summary>

```bash
lokarpg scan "<game_dir>" --provider gemini
lokarpg translate "<game_dir>" --mode free --register santai
lokarpg translate "<game_dir>" --source ja --mode hybrid --provider gemini --glossary glossary.yaml --qa-rules qa_rules.yaml
lokarpg export "<game_dir>" --zip out/patch-id.zip --delta out/patch-delta.json --xlsx out/review.xlsx --collapsed-review
lokarpg apply-delta "<game_v1_1>" out/patch-delta.json --out out/patch-v1_1.zip
```

</details>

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

## Benchmark Nyata

Ringkasan pengujian **`LokaRPG v0.4.0`** (`80` unit uji sintetis MIT-safe, `gemini-3.5-flash-lite` Free tier, cold cache):

| Pipeline | Coverage | Escape | Layout 4-Line | `chrF` | Blind Judge |
|---|---:|---:|---:|---:|---:|
| **`LokaRPG v0.4.0` (Mode Gratis)** | **100.0%** | **100.0%** | **100.0%** | 75.28 | 4.62 / 5.0 |
| **`LokaRPG v0.4.0` (Mode Hybrid)** | **100.0%** | **100.0%** | **100.0%** | **77.80** | **4.70 / 5.0** |
| **`LokaRPG v0.4.0` (Mode AI Penuh)** | **100.0%** | **100.0%** | **100.0%** | 74.87 | 4.43 / 5.0 |
| Raw Gemini (tanpa Shield/Layout/QA) | 100.0% | 100.0% | 27.5% | 75.79 | 4.67 / 5.0 |

Rincian lengkap dan benchmark game nyata RPG Maker MZ (`Game-A`, `975` unit) tersedia di [`benchmarks/REPORT.md`](https://github.com/isyanpcr/LokaRPG/blob/main/benchmarks/REPORT.md).

## Roadmap

- [x] **`v0.2`:** RPG Maker MV (`EN → ID`), Mode Gratis &amp; AI, Web UI lokal, Layout 4 baris, QA.
- [x] **`v0.3`:** RPG Maker MZ, Mode Hybrid, Ollama lokal, Pause/Resume, telemetry.
- [x] **`v0.4.5` (Saat ini):** Chrome on-device, editor 2-panel, `JP → ID`, streaming patch ZIP, hardening shielding &amp; QA.
- [ ] **`v0.5`:** Cakupan field `JP → ID` lanjutan, `ZH → ID`, serta plugin command MZ `357`/`657`.
- [ ] **`v1.0`:** Lintas keluarga RPG Maker (`EN / JP / ZH → ID`).

Riwayat perubahan lengkap ada di [`CHANGELOG.md`](https://github.com/isyanpcr/LokaRPG/blob/main/CHANGELOG.md).

## Developer &amp; Lisensi

<details>
<summary>Perintah verifikasi developer</summary>

```bash
pytest -v
ruff check .
ruff format --check .
node --check src/lokarpg/web/static/app.js
node --check src/lokarpg/web/static/editor.js
```

</details>

Laporkan celah keamanan sesuai [`SECURITY.md`](https://github.com/isyanpcr/LokaRPG/blob/main/SECURITY.md). Repositori: [github.com/isyanpcr/LokaRPG](https://github.com/isyanpcr/LokaRPG).

Dirilis di bawah [MIT License](https://github.com/isyanpcr/LokaRPG/blob/main/LICENSE). Jangan mendistribusikan ulang `patch-id.zip` maupun berkas `data/*.json` asli milik developer game; bagikan terjemahan komunitas dalam format `patch-delta.json`.

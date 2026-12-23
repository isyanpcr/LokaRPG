<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/isyanpcr/LokaRPG/main/docs/assets/lokarpg_horizontal_dark.png" />
    <source media="(prefers-color-scheme: light)" srcset="https://raw.githubusercontent.com/isyanpcr/LokaRPG/main/docs/assets/lokarpg_horizontal_light.png" />
    <img alt="LokaRPG" src="https://raw.githubusercontent.com/isyanpcr/LokaRPG/main/docs/assets/lokarpg_horizontal_light.png" width="440" />
  </picture>
</p>

<div align="center">

Penerjemah otomatis game RPG Maker ke Bahasa Indonesia yang natural, aman dari *crash*, dan anti-terpotong. Saat ini mendukung **RPG Maker MV &amp; MZ (`EN/JP → ID`)**, menuju **seluruh keluarga RPG Maker (`EN / JP / ZH → ID`)** di `v1.0`.

<a href="https://pypi.org/project/lokarpg/"><img src="https://img.shields.io/pypi/v/lokarpg?color=16A34A&label=PyPI&logo=pypi&logoColor=white" alt="PyPI" /></a>
<a href="https://github.com/isyanpcr/LokaRPG/actions/workflows/ci.yml"><img src="https://img.shields.io/github/actions/workflow/status/isyanpcr/LokaRPG/ci.yml?branch=main&label=CI" alt="CI" height="20" /></a>
<img src="https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white" alt="Python 3.11+" />
<a href="https://github.com/isyanpcr/LokaRPG/blob/main/LICENSE"><img src="https://img.shields.io/badge/License-MIT-15803D" alt="License: MIT" /></a>
<a href="https://deepwiki.com/isyanpcr/LokaRPG"><img src="https://img.shields.io/badge/DeepWiki-Ask%20AI-4F46E5?logo=readthedocs&logoColor=white" alt="Ask DeepWiki" /></a>
<a href="https://www.bestpractices.dev/projects/17939"><img src="https://www.bestpractices.dev/projects/17939/badge" alt="OpenSSF Best Practices" /></a>

[Fitur](#kenapa-lokarpg) · [Cara Pakai](#cara-pakai) · [Spesifikasi](#spesifikasi-sistem) · [Benchmark](#benchmark-nyata) · [Roadmap v1.0](#roadmap-menuju-v10) · [Developer](#developer)

</div>

## Kenapa LokaRPG?

- **Aman untuk event dan save game**, melindungi skrip, variabel, nama karakter, pilihan bercabang, serta struktur data game agar tidak rusak atau *crash* (termasuk pesan pertarungan `Skills.json` `message1..2` dan `States.json` `message1..4` pada *bucket* `BATTLE_LOG`).
- **Teks rapi dan anti-terpotong**, mengukur lebar font layar game secara nyata dan membagi dialog panjang otomatis menjadi maksimal 4 baris per kotak.
- **Bahasa Indonesia yang mengalir**, mengubah terjemahan kaku seperti *Anda*, *gawai*, atau *studi saya* menjadi dialog natural lengkap dengan audit QA otomatis, dukungan *scoping* `buckets` per istilah glosarium, aturan kustom (`--glossary` & `--qa-rules`), serta **Hardening VisuMZ & Post-Editing (`v0.3.6`)** (`ShortPhraseDict`, proteksi `VisuMZ` `TextMacros`, dan pemecah stat `EP`).
- **Mode Gratis (`$0`), Mode Hybrid, atau Mode AI Penuh**, langsung berjalan tanpa API key lewat Mode Gratis Google Web (butuh internet) atau **Chrome Built-in Translator (`v0.3.8`)** langsung di browser **Chrome 138+ / Edge 148+** (*on-device*, tanpa batas rate-limit `429`, bisa dipakai di Mode Gratis maupun Hybrid), hubungkan AI cloud atau **OpenAI-Compatible Power-Up (`v0.3.7`)** (6 preset cepat: `OpenAI`, `OpenRouter`, `NanoGPT`, `LM Studio`, `llama-server`, `KoboldCpp`; *Refresh Model* live; API key opsional untuk server lokal; pengaturan `temperature` & `extra_params`), maupun **Ollama** lokal untuk terjemahan 100% offline setelah model diunduh, lengkap dengan **Tes API Key (0 token)**, **Multi-Key Pool**, dan **Multi-Provider Fallback Chain** (`--fallback`).
- **Tinggal klik lewat Web UI lokal**, berjalan di browser komputer sendiri tanpa mengunggah file game ke server luar, hadir dengan **tema Terang/Gelap Brand Kit LokaRPG**, **Mode Edit Terjemahan In-App (`v0.3.9`)** (editor 2-panel pasca-terjemah dengan daftar per file & nama map dari `MapInfos.json`, filter `Catatan Kualitas` Bahasa Indonesia, Ganti Massal aman-tag 2 langkah, rollback ke hasil mesin murni + Undo batch, dan rebuild atomik `patch-id.zip`), **state-locking**, glosarium/QA YAML kustom dengan validasi *inline*, **Live Telemetry Web UI**, **Pause/Resume lintas-mode**, serta ekspor `patch-id.zip`, `review.xlsx` (termasuk *Collapsed Review*), dan `patch-delta.json`.
- **Dukungan bahasa Jepang (`JP → ID`, `v0.4.1`)**, deteksi skrip otomatis dan opsi `--source auto|en|ja`, slot **Jepang (JP) → Indonesia (ID)** di Web UI, proteksi tag ruby dan *escape code* Jepang, penanganan `System.json` JP (`data/ja_id/`), QA & *post-edit* khusus JP, serta dukungan *overlay* JSON/YAML untuk `--qa-rules` dan `--glossary` dengan proteksi AST ReDoS dan anti *alias-bomb* YAML.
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

**Mode Edit Terjemahan (Tema Terang):** editor 2-panel pasca-terjemah untuk menyaring baris per file/status QA, menyunting aman-tag, dan membangun ulang `patch-id.zip`.

<img src="docs/previews/07_editor_terjemahan_light.png" alt="Mode Edit Terjemahan LokaRPG 2-panel dalam Tema Terang dengan daftar file, filter status, dan editor per unit" width="100%" />

</details>

## Contoh Dialog Sebelum & Sesudah (`EN → ID`)

| Sebelum (`EN`) | Sesudah (`ID`, aman *escape code* & maks. 4 baris) |
|---|---|
| `\C[6]Elder Rowan:\C[0] You hold \N[1]'s ancient crest. Bring \V[12] sunstones to the sanctum before nightfall or the seal weakens.` | `\C[6]Tetua Rowan:\C[0] Kamu memegang lambang kuno milik \N[1]. Bawa \V[12] batu surya ke tempat suci sebelum senja atau segelnya melemah.` |
| `\N[2] whispers: "Don't open \C[2]Chest #4\C[0] yet! We still have \V[7] lockpicks left and traps might trigger."` | `\N[2] berbisik: "Jangan buka \C[2]Peti #4\C[0] dulu! Kita masih punya \V[7] congkelan tersisa dan jebakan bisa aktif."` |
| `Shopkeeper: Welcome to \C[1]Dawnforge\C[0]! Current gold: \G. Need healing herbs or a sturdy shield for \N[1]?` | `Penjaga Toko: Selamat datang di \C[1]FajarTempa\C[0]! Emas saat ini: \G. Butuh ramuan penyembuh atau perisai kuat untuk \N[1]?` |
| `\C[4]Guard Captain:\C[0] Only \N[1] may pass this gate. Present \V[3] seals to unlock the eastern bridge.` | `\C[4]Kapten Pengawal:\C[0] Hanya \N[1] yang boleh melewati gerbang ini. Tunjukkan \V[3] segel untuk membuka jembatan timur.` |

## Cara Pakai

> **Info Koneksi:** Instalasi dependensi awal (`pip install`, `uvx`, atau `run.bat`) serta penerjemahan **Mode Gratis** (Google Web) dan AI cloud membutuhkan koneksi internet aktif. Untuk terjemahan **100% offline** setelah mengunduh model, gunakan **Mode Gratis Chrome/Edge On-Device**, [Mode Offline (Ollama)](#mode-offline-ollama), atau server lokal (`LM Studio` / `llama-server`).

### Perbandingan 4 Mode

| Mode | Biaya | Koneksi | API Key | Cocok Untuk |
|---|---|---|---|---|
| **Gratis Google Web** | `$0` | Butuh internet | Tidak perlu | Uji cepat & game kecil-menengah tanpa setup tambahan |
| **Gratis Chrome/Edge On-Device** | `$0` | **100% offline** (setelah model browser terunduh) | Tidak perlu | Terjemahan gratis tercepat tanpa batas rate-limit `429` |
| **Hybrid / AI Cloud** | Free tier `$0` / BYOK | Butuh internet | Perlu (BYOK) | Kualitas dialog cerita natural dengan efisiensi kuota/biaya |
| **AI Lokal (`Ollama` / `LM Studio` / `llama-server`)** | `$0` | **100% offline** (setelah model diunduh) | Tidak perlu | Privasi penuh & terjemahan offline berkualitas AI di PC sendiri |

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
| **RPG Maker MV** | Didukung penuh (`EN/JP → ID`) | `www/data/` (atau `data/`) | Mendukung 4-line wrap, deteksi/`--source auto|en|ja`, proteksi tag ruby &amp; *escape code* JP, `YEP_*`/`MOG_*`/`MPP_ChoiceEX`, `System.json` (EN &amp; JP), pesan pertarungan `Skills.json`/`States.json` (`BATTLE_LOG`), dan `patch-delta.json`. |
| **RPG Maker MZ** | Didukung (`Fase 1 & 2`, `EN/JP → ID`) | `data/` | Mendukung deteksi/`--source auto|en|ja`, proteksi tag ruby &amp; *escape code* JP, `System.json → advanced` (EN &amp; JP), `Skills.json`/`States.json` (`BATTLE_LOG`), `101[4]` `speakerName`, `VisuMZ_0_CoreEngine`/`VisuMZ_1_MessageCore` (tag &amp; layout), `GALV_MessageBustsMZ`, `FOSSIL`, `DKTools_Localization`, `CGMZ_MenuCommandWindow`, dan `touchUI`/`autosave`. Aset `.png_` serta plugin command `357`/`657` dipindai *read-only* untuk proteksi logika dan dilewati dari terjemahan agar aman. |
| **RPG Maker VX Ace / XP** | Direncanakan (`v1.0`) | - | Masuk roadmap keluarga RPG Maker lintas bahasa (`EN / JP / ZH → ID`). |

> **Batasan Cakupan `v0.4.1` (`JP → ID`):** Field tambahan seperti `terms.basic`/`params`/`elements`, `Actors.nickname`/`profile`, `description` 2 baris, serta event code `320`/`324`/`325` belum dicakup pada `v0.4.1` dan dijadwalkan pada iterasi berikutnya.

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
lokarpg translate "<game_dir>" --source ja --mode hybrid --provider gemini --glossary glossary.json --qa-rules qa_rules.json
lokarpg translate "<game_dir>" --resume "<job_id>" --mode free
lokarpg export "<game_dir>" --zip out/patch-id.zip --delta out/patch-delta.json --xlsx out/review.xlsx --collapsed-review
lokarpg apply-delta "<game_v1_1>" out/patch-delta.json --out out/patch-v1_1.zip
```

Flag `--source auto|en|ja` (bawaan: `auto`) memilih atau mendeteksi bahasa sumber game secara deterministik. Flag `--glossary` dan `--qa-rules` menerima berkas `.yaml` maupun `.json` (termasuk format *overlay* tervalidasi batas ukuran, kedalaman/pola regex, dan larangan alias YAML). Flag `--collapsed-review` menggabungkan baris `Review` yang identik pada `review.xlsx` (dengan kolom `occurrence_count` &amp; `unit_ids`), dan `import_review_xlsx` otomatis melakukan *fan-out* terjemahan ke seluruh `unit_id` anggota grup saat re-impor. Berkas `review.xlsx` juga menyertakan kolom `severity` (`high` / `medium` / `low`, kosong bila tanpa flag QA) untuk memudahkan prioritas peninjauan. Istilah pada berkas `--glossary` juga mendukung daftar `buckets` opsional (misalnya `["UI_MENU", "BATTLE_LOG"]`) untuk membatasi cakupan konteks istilah polisemik.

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

## Spesifikasi Sistem

| Skenario Penggunaan | Kebutuhan Minimum / Rekomendasi |
|---|---|
| **Dasar (CLI & Web UI)** | Windows 10/11, macOS, atau Linux · Python `3.11-3.13` · RAM `2 GB+` · Disk `~1 GB` |
| **Mode Gratis Chrome/Edge On-Device** | Desktop **Chrome 138+** atau **Edge 148+** (bukan HP/Firefox/Safari) · Disk kosong `>= 22 GB` di drive profil browser · `16 GB RAM` + CPU 4+ core atau GPU `> 4 GB VRAM` |
| **Mode AI Lokal (`Ollama` / `LM Studio` / `llama-server`)** | Rekomendasi GPU `6-8 GB+ VRAM` (atau `16 GB RAM`) untuk model 7B-8B terkuantisasi · Disk `10-15 GB` |

## Benchmark Nyata

Perbandingan **Head-to-Head** `LokaRPG v0.4.0` terhadap 3 tool OSS RPG Maker dan baseline mentah (`80` unit uji sintetis MIT-safe, model AI `gemini-3.5-flash-lite` Free tier, *isolated cache*):

| Tool / Pipeline | Coverage | Logic & `MapInfos` | Escape | Layout 4-Line | Forbidden Free | `chrF` | Blind Judge (2 LLM) |
|---|---:|---:|---:|---:|---:|---:|---:|
| **`LokaRPG v0.4.0` (Mode Gratis)** | **100.0%** | **100.0%** | **100.0%** | **100.0%** | **100.0%** | 75.28 | 4.62 / 5.0 |
| **`LokaRPG v0.4.0` (Mode Hybrid)** | **100.0%** | **100.0%** | **100.0%** | **100.0%** | **100.0%** | **77.80** | **4.70 / 5.0** |
| **`LokaRPG v0.4.0` (Mode AI Penuh)** | **100.0%** | **100.0%** | **100.0%** | **100.0%** | **100.0%** | 74.87 | 4.43 / 5.0 |
| Raw Gemini (tanpa Shield/Layout/QA) | 100.0% | N/A (`text-only`) | 100.0% | 27.5% | 93.8% | 75.79 | 4.67 / 5.0 |
| Raw Google Translate (`clients5`) | 100.0% | N/A (`text-only`) | 100.0% | 30.0% | 97.5% | 68.45 | 4.45 / 5.0 |
| `davide97l/rpgmaker-mv-translator` | 90.0% | 100.0% | 85.0% | 51.2% | 98.8% | 44.15 | - |
| `huchukato/RPGM-Translator-Tool` | 96.2% | 98.6% | 88.8% | 30.0% | 97.5% | 70.76 | - |
| `Lord0fTurk/RPGMLocalizer` | 100.0% | 97.2% | 100.0% | 30.0% | 97.5% | 72.83 | - |

Skor **Blind Judge** adalah rata-rata independen Gemini dan Claude pada 30 sampel acak (`seed=42`, skala 5.0). Raw Gemini/Google tidak bisa dipakai langsung karena hanya 27.5%-30.0% lolos Layout 4-Line; **Mode Hybrid** menjadi rekomendasi utama (tertinggi di `chrF` **77.80** dan Blind Judge **4.70/5.0**).

<details>
<summary>Lihat hasil uji game nyata (Game-A, RPG Maker MZ, 975 unit, Cold Cache)</summary>

Pengujian **Game Nyata Teranonimkan (`Game-A`)** pada proyek **RPG Maker MZ** (`54` map · `975` unit · `VisuMZ` · *cold cache*, `cache.db` dihapus sebelum tiap run) di `Windows 11 · Intel i5-11400 · 16 GB RAM · Chrome 158 · Gemini Free tier ($0.00)`:

| Mode & Engine (`Game-A`) | Coverage | Unit Terjemah | `MapInfos` & `62.329` Skrip | QA Flag | Waktu | Kecepatan | Req (AI / Free) |
|---|---:|---:|---|---:|---:|---:|---:|
| **Mode Gratis (Google Free)** | **100.00%** | `975 / 975` (`0` karantina) | **100% Aman** | `1` | `46.14s` | `1.158,4 u/m` | `0 / 38` |
| **Mode Gratis (Chrome Built-in On-Device)** | `99.59%` | `971 / 975` (`4` karantina) | **100% Aman** | `5` | **`27.51s`** | **`2.055,7 u/m`** | `0 / 43` |
| **Mode Hybrid (`gemini-3.5-flash-lite`)** | **100.00%** | `975 / 975` (`0` karantina) | **100% Aman** | `17` | `301.83s` | `160,2 u/m` | `54 / 1` |
| **Mode AI Penuh (`gemini-3.5-flash-lite`)** | **100.00%** | `975 / 975` (`0` karantina) | **100% Aman** | `11` | `595.51s` | `76,9 u/m` | `75 / 0` |

Mode Hybrid menghemat **28% request AI** (`54` vs `75`) dan selesai **~2x lebih cepat** (`301.83s` vs `595.51s`) dibanding Mode AI Penuh pada cakupan **100.00%**, sementara seluruh **62.329** entri logika/skrip dan `MapInfos.json` tetap 100% utuh di semua mode.

Lihat rincian lengkap, sub-tabel Dual Blind LLM-as-a-Judge, serta data mentah teragregasi (`Game-A`) di [`benchmarks/REPORT.md`](https://github.com/isyanpcr/LokaRPG/blob/main/benchmarks/REPORT.md).

</details>

## Roadmap Menuju v1.0

- [x] **`v0.2`:** RPG Maker MV (`EN → ID`), Mode Gratis &amp; AI, Web UI lokal, Layout Engine 4 baris, QA Bahasa Indonesia, dan benchmark 5 alat.
- [x] **`v0.3`:** RPG Maker MZ (Fase 1 &amp; 2: VisuStella &amp; FOSSIL), Mode Hybrid, multi-provider AI (termasuk Ollama Offline), Pause/Resume lintas-mode, serta panel Live Telemetry Web UI.
- [x] **`v0.4` (Saat ini):** Chrome Built-in On-Device, Mode Edit Terjemahan In-App, OpenAI-Compatible Power-Up, Hardening VisuMZ &amp; Post-Editing, Benchmark Game Nyata Teranonimkan (`v0.4.0`), serta dukungan awal **`JP → ID`** (`--source auto|en|ja`, slot Web UI `JP → ID`, proteksi ruby/escape, `System.json` JP, QA/post-edit JP, dan *overlay* JSON/YAML untuk `--glossary`/`--qa-rules`) pada `v0.4.1`.
- [ ] **`v0.5`:** Perluasan cakupan field `JP → ID` (`terms.basic`/`params`/`elements`, `Actors.nickname`/`profile`, `description` 2 baris, event code `320`/`324`/`325`), dukungan bahasa sumber **Mandarin (`ZH → ID`)**, serta dukungan lanjutan **RPG Maker MZ** (misalnya plugin command `357`/`657` dan dekripsi aset).
- [ ] **`v1.0`:** Lokalisasi otomatis lintas **keluarga RPG Maker** (MV, MZ, VX Ace, XP, dan varian lainnya) untuk bahasa **Inggris, Jepang, dan Mandarin → Indonesia**.

## Developer

<details>
<summary>Untuk Developer & Testing (1.000+ tests passed)</summary>

Suite pengujian berjalan 100% offline di Python `3.11`, `3.12`, dan `3.13`:

```bash
pytest -v
ruff check .
ruff format --check .
node --check src/lokarpg/web/static/app.js
node --check src/lokarpg/web/static/editor.js
python benchmarks/run_real_tools_benchmark.py --export-judge-pack
```

</details>

## Kontributor

<a href="https://github.com/isyanpcr/LokaRPG/graphs/contributors">
  <img src="https://contrib.rocks/image?repo=isyanpcr/LokaRPG&v=2" alt="Kontributor LokaRPG" />
</a>

## Lisensi

Dirilis di bawah [MIT License](https://github.com/isyanpcr/LokaRPG/blob/main/LICENSE). Jangan mendistribusikan ulang `patch-id.zip` maupun berkas `data/*.json` asli milik developer game secara publik; bagikan terjemahan komunitas dalam format `patch-delta.json`.

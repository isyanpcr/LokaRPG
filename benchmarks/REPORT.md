# EN->ID Benchmark Report (`LokaRPG` v0.4.0)

> **Snapshot Metadata (Scoring Policy v2.0.0):** `dataset_version`: `dataset_en_id_mv.json` | `scoring_policy_version`: `2.0.0` | `lingua_enabled`: `false` | `qa_mode`: `deterministic_no_lingua` | `baseline_prompt_policy`: `direct_unshielded_mt_no_postedit` | `layout_evaluation_scope`: `structured_pipelines_only` (baris `raw_google`/`raw_ai` `text-only` dilaporkan `N/A`).

Laporan ini merangkum dua lapis evaluasi:
1. **Real-Game Benchmark (Anonim, Cold Cache)** pada proyek **RPG Maker MZ** nyata (`Game-A`, teranonimkan penuh via [`benchmarks/collect_real_benchmark.py`](collect_real_benchmark.py)).
2. **Reproducible Synthetic CI Harness** pada [`benchmarks/mv_bench_game/`](mv_bench_game/) (`80` baris kurasi, dapat dijalankan ulang 100% terbuka dan *offline*).

## Real-Game Benchmark (Anonim, Cold Cache)

- **Profil Uji**: **`Game-A`** (`RPG Maker MZ · 54 map · 975 unit · VisuMZ · 62.329 entri logika/skrip dilindungi`)
- **Corpus Fingerprint (SHA-256)**: `a4f4c265eed22db94335f32e8b4dd5bfb55d50ed6424d76d02cb9456c1414002`
- **Data Mentah Teragregasi**: [`benchmarks/real_games_results.json`](real_games_results.json) (tanpa judul game, kutipan dialog, maupun `quarantined_items`)

### Lingkungan Uji

- **Tanggal**: `2026-12-18` · **Versi**: `v0.4.0` (artefak uji `0.3.9`) · **Cache**: `cold` (`cache.db` dihapus sebelum tiap run)
- **Hardware**: `Windows 11 Pro 64-bit (Build 22631)`, `Intel Core i5-11400 (6C/12T)`, `16 GB RAM`, `NVIDIA GeForce RTX 3070 Laptop GPU (8 GB VRAM)`
- **Runtime**: `Python 3.13`, `Google Chrome 158.0.8127.36` (Built-in Translator API), Gemini `Free tier ($0.00)`

### Perbandingan 4 Mode (`Game-A`, `975` Unit)

| Mode & Engine | Provider / Model | Unit Terjemah | Coverage | MapInfos & Skrip | QA Flag | Waktu | Kecepatan | Req (AI / Free) | Retry / 429 |
|---|---|---:|---:|---|---:|---:|---:|---:|---:|
| **Mode Gratis (Google Free)** | `google_free` (`clients5+gtx`) | `975 / 975` (`0` karantina) | **100.00%** | Aman (`62.329` dilindungi) | `1` | `46.14s` | `1.158,4 u/m` | `0 / 38` | `0 / 0` |
| **Mode Gratis (Chrome Built-in On-Device)** | `chrome_builtin` (`chrome-translator-api`) | `971 / 975` (`4` karantina) | `99.59%` | Aman (`62.329` dilindungi) | `5` | **`27.51s`** | **`2.055,7 u/m`** | `0 / 43` | `1 / 0` |
| **Mode Hybrid** | `gemini` (`gemini-3.5-flash-lite`, Free tier) | `975 / 975` (`0` karantina) | **100.00%** | Aman (`62.329` dilindungi) | `17` | `301.83s` | `160,2 u/m` | `54 / 1` | `18 / 0` |
| **Mode AI Penuh** | `gemini` (`gemini-3.5-flash-lite`, Free tier) | `975 / 975` (`0` karantina) | **100.00%** | Aman (`62.329` dilindungi) | `11` | `595.51s` | `76,9 u/m` | `75 / 0` | `39 / 0` |

### Temuan Kunci

1. **100% Keamanan Logika di Semua Mode:** `MapInfos.json` tetap utuh (`mapinfos_untouched: true`) dan seluruh **62.329** entri logika/skrip (`56.093` `plugin_script`, `3.028` `plugin_command`, `2.465` `plugin_param`, `616` `comment`, `112` `conditional_branch`, `8` `script_call`, `7` `note`) terlindungi tanpa satu pun modifikasi.
2. **Chrome Built-in On-Device Tercepat Tanpa Rate-Limit:** Berjalan **27.51s** (`2.055,7 u/m`) dengan `0` error `429` dan biaya `$0.00`, sekaligus menjaga `99.59%` cakupan dengan 4 unit berisiko dikarantina aman.
3. **Mode Hybrid Hemat 28% Request AI & ~2x Lebih Cepat dari AI Penuh:** Dengan menerjemahkan `104` unit UI/item lewat jalur gratis dan `867` unit dialog lewat AI, Mode Hybrid hanya memakai `54` request AI (vs `75` pada AI Penuh, hemat `28.0%`) dan selesai `1.97x` lebih cepat (`301.83s` vs `595.51s`) pada cakupan **100.00%**.

---

## Reproducible Synthetic CI Harness (`benchmarks/mv_bench_game/`)

Bagian di bawah adalah benchmark sintetis terbuka (`80` baris kurasi + jebakan logika) yang dapat direproduksi ulang secara lokal maupun *offline* di CI.

- **Generated (UTC)**: `2026-12-19T03:56:21+00:00` (`LokaRPG v0.4.0` head-to-head run)
- **Execution Mode**: `live`
- **Provider / Model**: `gemini` / `gemini-3.5-flash-lite` (Free tier)
- **Modes Evaluated**: `free, hybrid, ai, raw_ai` (isolated `cache.db` per mode)
- **Fixture Game**: `benchmarks/mv_bench_game/` (`80` curated lines + `111`/`355`/`655`/`356`/`108` logic traps, `MapInfos.json`, `MPP_ChoiceEX`, Yanfly nameboxes, >4-line boxes)
- **Reproduce Locally**: `python benchmarks/run_real_tools_benchmark.py --modes free hybrid ai raw_ai` (or `--offline` for CI smoke check)

### Real-Tool Head-to-Head Comparison (`LokaRPG v0.4.0`, 8 Pipeline, 80 Unit)

| Tool / Pipeline | Coverage | Logic & `MapInfos` | Escape & Namebox | Layout 4-Line | Forbidden Free | `chrF` | Blind Judge (2 LLM) | Waktu | Request AI |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| **`LokaRPG v0.4.0` (Mode Gratis)** | **100.0%** | **100.0%** | **100.0%** | **100.0%** | **100.0%** | 75.28 | 4.62 / 5.0 (Gemini 4.71 \| Claude 4.53) | 3.82s | 0 |
| **`LokaRPG v0.4.0` (Mode Hybrid)** | **100.0%** | **100.0%** | **100.0%** | **100.0%** | **100.0%** | **77.80** | **4.70 / 5.0** (Gemini 4.79 \| Claude 4.61) | 25.81s | 6 |
| **`LokaRPG v0.4.0` (Mode AI Penuh)** | **100.0%** | **100.0%** | **100.0%** | **100.0%** | **100.0%** | 74.87 | 4.43 / 5.0 (Gemini 4.52 \| Claude 4.33) | 36.24s | 8 |
| Raw Gemini (tanpa Shield/Layout/QA) | 100.0% | N/A (`text-only`) | 100.0% | N/A (`text-only`) | 93.8% | 75.79 | 4.67 / 5.0 (Gemini 4.77 \| Claude 4.57) | 8.40s | 2 |
| Raw Google Translate (`clients5`) | 100.0% | N/A (`text-only`) | 100.0% | N/A (`text-only`) | 97.5% | 68.45 | 4.45 / 5.0 (Gemini 4.54 \| Claude 4.35) | 2.47s | 0 |
| [davide97l/rpgmaker-mv-translator](https://github.com/davide97l/rpgmaker-mv-translator) | 90.0% | 100.0% | 85.0% | 51.2% | 98.8% | 44.15 | - | 24.13s | N/A |
| [huchukato/RPGM-Translator-Tool](https://github.com/huchukato/RPGM-Translator-Tool) | 96.2% | 98.6% | 88.8% | 30.0% | 97.5% | 70.76 | - | 45.61s | N/A |
| [Lord0fTurk/RPGMLocalizer](https://github.com/Lord0fTurk/RPGMLocalizer) | 100.0% | 97.2% | 100.0% | 30.0% | 97.5% | 72.83 | - | 90.49s | N/A |

### Side-by-Side Output Samples (`www/data/`)

| Kategori | Sumber (`EN`) | Mode Gratis | Mode Hybrid | Mode AI Penuh | Raw AI |
|---|---|---|---|---|---|
| `escape_codes` | `\n<Raka>Halt, \N[1]! Are you carrying the \C[2]Red Potion\C[0] that \N[2] asked for?` | `\n<Raka>Berhenti, \N[1]! Apakah kamu membawa \C[2]Red Potion\C[0] yang diminta \N[2]?` | `\n<Raka>Berhenti, \N[1]! Apakah kamu membawa \C[2]Ramuan Merah\C[0] yang diminta oleh \N[2]?` | `\n<Raka>Berhenti, \N[1]! Apakah kamu membawa \C[2]Ramuan Merah\C[0] yang diminta oleh \N[2]?` | `\n<Raka>Berhenti, \N[1]! Apakah kamu membawa \C[2]Ramuan Merah\C[0] yang diminta oleh \N[2]?` |
| `mpp_choice_ex` | `if(s[1]) Accept the secret mission` | `if(s[1]) Terima misi rahasia` | `if(s[1]) Terima misi rahasia` | `if(s[1]) Terima misi rahasia` | `if(s[1]) Terima misi rahasia` |
| `indonesian_possessives_casual` | `I must finish my study first, so that I can guide Alden tomorrow!` | `Aku harus menyelesaikan studiku dulu, agar aku bisa membimbing Alden besok!` | `Aku harus menyelesaikan belajarku dulu, jadi aku bisa memandu Alden besok!` | `Kami harus menyelesaikan belajar kami terlebih dahulu, supaya kami bisa memandu Alden besok!` | `Aku harus menyelesaikan belajarku dulu, agar aku bisa membimbing Alden besok!` |
| `loanword_tech_traps` | `Take a quick selfie with your smartphone before sending that email!` | `Ambil selfie cepat dengan HPmu sebelum mengirim email itu!` | `Ambil selfie cepat dengan HPmu sebelum mengirim email itu!` | `Ambil selfie cepat dengan smartphone kamu sebelum mengirim email itu!` | `Ambil swafoto cepat dengan ponsel pintar sebelum mengirim email itu!` |
| `punctuation_emoji_parity` | `Wait... did that statue just blink at me?` | `Tunggu... apakah patung itu hanya berkedip ke arahku?` | `Tunggu... apa patung itu tadi berkedip ke arahku?` | `Tunggu... apa patung itu baru saja berkedip ke arahku?` | `Tunggu... apakah patung itu baru saja berkedip padaku?` |
| `rpg_short_ui` | `Equip` | `Perlengkapan` | `Perlengkapan` | `Perlengkapan` | `Perlengkapan` |

### Feature Comparison Matrix

| Capability | `LokaRPG v0.4.0` | `huchukato/RPGM-Translator-Tool` | `Lord0fTurk/RPGMLocalizer` | `davide97l/rpgmaker-mv-translator` |
|---|:---:|:---:|:---:|:---:|
| MV Logic Guard (`111`/`355`/`655`/`MapInfos`) | Yes (100.0%) | Partial (98.6%) | Partial (97.2%) | Staged subset (100.0%) |
| Yanfly Namebox & Escape Shield | Yes (100.0%) | Partial (88.8%) | Yes (100.0%) | Partial (85.0%) |
| Pixel-Width 4-Line Pagination (`Pillow`) | Yes (100.0%) | No (30.0%) | Char-wrap (30.0%) | Char-wrap (51.2%) |
| Indonesian Post-Edit & Forbidden Guard | Yes (100.0%) | No (97.5% raw) | No (97.5% raw) | No (98.8% raw) |
| Headless Python `3.11`-`3.13` CLI + Web UI | Yes (CLI + FastAPI UI + Telemetry) | GUI + Python API | PyQt6 (offscreen Qt) | CLI (`legacy-cgi` req) |
| Free Mode (`$0`) + Hybrid + BYOK / Ollama AI | Yes (`clients5` + Chrome + Hybrid + BYOK/Ollama) | Yes (Google/Bing + LLM) | Yes (Google + LLM) | Free only (`googletrans`) |

### Dual Blind LLM-as-a-Judge (`LokaRPG v0.4.0`, Gemini & Claude, 30 item acak, `seed=42`)

Seluruh kandidat diacak dan dianonimkan per item (`seed=42`) lalu dinilai secara independen oleh dua juri (**Gemini** dan **Claude**, skala `1.0 - 5.0`) pada aspek **Naturalness**, **Accuracy**, **Game Readiness**, dan **Overall**:

| Pipeline | Gemini Overall | Gemini (Nat / Acc / Ready) | Claude Overall | Claude (Nat / Acc / Ready) | Gabungan |
|---|---:|---:|---:|---:|---:|
| **`LokaRPG v0.4.0` (Mode Hybrid)** | **4.79** | 4.63 / 4.89 / 4.89 | **4.61** | 4.33 / 4.61 / 4.97 | **4.70** |
| Raw Gemini (tanpa Shield/Layout/QA) | 4.77 | 4.59 / 4.87 / 4.89 | 4.57 | 4.31 / 4.57 / 4.94 | 4.67 |
| **`LokaRPG v0.4.0` (Mode Gratis)** | 4.71 | 4.46 / 4.84 / 4.88 | 4.53 | 4.19 / 4.59 / 4.96 | 4.62 |
| Raw Google Translate (`clients5`) | 4.54 | 4.24 / 4.67 / 4.86 | 4.35 | 3.90 / 4.43 / 4.87 | 4.45 |
| **`LokaRPG v0.4.0` (Mode AI Penuh)** | 4.52 | 4.36 / 4.44 / 4.89 | 4.33 | 4.08 / 4.21 / 4.91 | 4.43 |

### Blind LLM-as-a-Judge Pack

To score Indonesian naturalness without brand bias, run `python benchmarks/run_real_tools_benchmark.py --modes free hybrid ai raw_ai` (or `--export-judge-pack` / `python benchmarks/export_judge_pack.py`) to export anonymized shuffled items (`seed=42`) and their decoding key.

### Blind LLM-as-a-Judge 2 Juri (Gemini Web & Claude, 30 item teracak x 2 juri = 60 penilaian, `seed=42`)

Seluruh kandidat diacak dan dianonimkan per item (`seed=42`) lalu dinilai independen oleh dua juri (**Gemini Web** dan **Claude**, total **60 penilaian**):

| System | Gemini Web (`/10`) | Menang (Gemini) | Claude (`/10`) | Menang (Claude) | Rata-rata (`/10`) | Total Menang (`60`) |
|---|---:|---:|---:|---:|---:|---:|
| **`LokaRPG v0.3.0 (Mode Hybrid)`** | **9.28** | **9W** | **9.16** | **13W** | **9.22/10** | **22/60** |
| `Raw Gemini (tanpa LokaRPG)` | 9.26 | 8W | 9.02 | 6W | 9.14/10 | 14/60 |
| `LokaRPG v0.3.0 (Mode AI Penuh)` | 9.16 | 7W | 8.72 | 7W | 8.94/10 | 14/60 |
| `LokaRPG v0.3.0 (Mode Gratis)` | 8.96 | 6W | 8.79 | 4W | 8.88/10 | 10/60 |
| `Raw Google Translate (clients5)` | 8.62 | 0W | 8.43 | 0W | 8.53/10 | 0/60 |

<details>
<summary>Arsip Blind LLM-as-a-Judge Round 1 (`v0.2.1`, Gemini Web, 30 item)</summary>

Arsip penilaian awal `v0.2.1` di [`blind_judge_pack.md`](blind_judge_pack.md), [`blind_judge_scores.json`](blind_judge_scores.json), dan [`blind_judge_key_round1.json`](blind_judge_key_round1.json):

| System | Items Scored | Naturalness (`/10`) | Accuracy (`/10`) | RPG Tone (`/10`) | Overall (`/10`) | Wins / Ties / Losses |
|---|---:|---:|---:|---:|---:|---:|
| **LokaRPG v0.2.1 (Mode Gratis)** | 30 | 7.93 | 9.03 | 9.07 | 8.68 | 9 / 18 / 3 |
| **Raw Google Translate (clients5)** | 30 | 7.47 | 8.90 | 8.47 | 8.28 | 3 / 18 / 9 |
| **huchukato/RPGM-Translator-Tool** | 5 | 1.00 | 1.00 | 1.00 | 1.00 | 0 / 0 / 5 |

</details>

# EN->ID Head-to-Head Real-Tool Benchmark Report (`LokaRPG` v0.3.0)

- **Generated (UTC)**: `2026-12-13T15:53:01+00:00`
- **Execution Mode**: `live`
- **Provider / Model**: `gemini` / `gemini-3.5-flash-lite`
- **Modes Evaluated**: `free, hybrid, ai, raw_ai` (isolated `cache.db` per mode)
- **Fixture Game**: `benchmarks/mv_bench_game/` (`80` curated lines + `111`/`355`/`655`/`356`/`108` logic traps, `MapInfos.json`, `MPP_ChoiceEX`, Yanfly nameboxes, >4-line boxes)
- **Reproduce Locally**: `python benchmarks/run_real_tools_benchmark.py --modes free hybrid ai raw_ai` (or `--offline` for CI smoke check)

## Real-Tool Head-to-Head Comparison

| Tool / Pipeline | GitHub / Commit | Coverage | Logic & `MapInfos` Safety | Escape & Namebox Preservation | Layout & 4-Line Safety | Forbidden Word/Format Free | Naturalness (`chrF`) | Waktu | Request AI | Notes |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---|
| [**`LokaRPG` `v0.3.0` (Mode Hybrid)**](https://github.com/isyanpcr/LokaRPG) | `0.3.0` | **100.0%** | **100.0%** | **100.0%** | **100.0%** | 96.2% | **80.17** | 26.83s | 6 | `gemini-3.5-flash-lite` (Stage 1+2 + Free UI/Item) |
| [**`LokaRPG` `v0.3.0` (Mode AI Penuh)**](https://github.com/isyanpcr/LokaRPG) | `0.3.0` | **100.0%** | **100.0%** | **100.0%** | **100.0%** | 97.5% | 79.39 | 21.46s | 5 | `gemini-3.5-flash-lite` (Stage 1+2 seluruh unit) |
| [**`LokaRPG` `v0.3.0` (Mode Gratis)**](https://github.com/isyanpcr/LokaRPG) | `0.3.0` | **100.0%** | **100.0%** | **100.0%** | **100.0%** | **100.0%** | 76.50 | 4.69s | 0 | `clients5+gtx` + PostEditor + Layout |
| Raw Gemini (tanpa Shield/Layout/QA) | `text-only` | 100.0% | N/A (`text-only`) | 100.0% | 27.5% | 95.0% | 76.98 | 8.13s | 2 | `gemini-3.5-flash-lite` langsung (tanpa Shield/Layout/QA) |
| Raw Google Translate (`clients5`) | `text-only` | 100.0% | N/A (`text-only`) | 100.0% | 30.0% | 97.5% | 68.47 | 1.99s | 0 | Direct string-only MT baseline (no JSON parser or Pillow layout) |
| [huchukato/RPGM-Translator-Tool](https://github.com/huchukato/RPGM-Translator-Tool) | `66709f32` | 100.0% | 98.6% | 92.5% | 30.0% | 96.2% | 72.24 | 53.30s | N/A | Backend `bing_turbo` (google /m rate-limited 429); Extracted 133 items |
| [Lord0fTurk/RPGMLocalizer](https://github.com/Lord0fTurk/RPGMLocalizer) | `25218088` | 100.0% | 97.2% | 100.0% | 30.0% | 97.5% | 71.61 | 136.69s | N/A | Ran cleanly headlessly (`PyQt6` offscreen) |
| [davide97l/rpgmaker-mv-translator](https://github.com/davide97l/rpgmaker-mv-translator) | `9f262321` | 62.5% | 100.0% | 83.8% | 47.5% | 100.0% | 14.31 | 50.26s | N/A | Ran cleanly headlessly (`legacy-cgi`) |

## Side-by-Side Output Samples (`www/data/`)

| Kategori | Sumber (`EN`) | Mode Gratis | Mode Hybrid | Mode AI Penuh | Raw Gemini |
|---|---|---|---|---|---|
| `escape_codes` | `\n<Raka>Halt, \N[1]! Are you carrying the \C[2]Red Potion\C[0] that \N[2] asked for?` | `\n<Raka>Berhenti, \N[1]! Apakah kamu membawa \C[2]Red Potion\C[0] yang diminta \N[2]?` | `\n<Raka>Berhenti, \N[1]! Apakah kau membawa \C[2]Red Potion\C[0] yang diminta oleh \N[2]?` | `\n<Raka>Berhenti, \N[1]! Apakah kamu membawa \C[2]Red Potion\C[0] yang diminta oleh \N[2]?` | `\n<Raka>Berhenti, \N[1]! Apakah kamu membawa \C[2]Ramuan Merah\C[0] yang diminta oleh \N[2]?` |
| `mpp_choice_ex` | `if(s[1]) Accept the secret mission` | `if(s[1]) Terima misi rahasia` | `if(s[1]) Terima misi rahasia` | `if(s[1]) Terima misi rahasia` | `if(s[1]) Terima misi rahasia` |
| `indonesian_possessives_casual` | `I must finish my study first, so that I can guide Alden tomorrow!` | `Aku harus menyelesaikan studiku dulu, agar aku bisa membimbing Alden besok!` | `Aku harus menyelesaikan belajarku dulu, supaya aku bisa memandu Alden besok!` | `Aku harus menyelesaikan belajarku dulu, supaya aku bisa memandu Alden besok!` | `Aku harus menyelesaikan belajarku dulu, agar aku bisa membimbing Alden besok!` |
| `loanword_tech_traps` | `Take a quick selfie with your smartphone before sending that email!` | `Ambil selfie cepat dengan HPmu sebelum mengirim email itu!` | `Ambil selfie cepat dengan smartphone kamu sebelum mengirim email itu!` | `Ambil selfie cepat pakai HPmu sebelum mengirim email itu!` | `Ambil foto selfie cepat dengan ponsel pintarmu sebelum mengirim email itu!` |
| `punctuation_emoji_parity` | `Wait... did that statue just blink at me?` | `Tunggu... apakah patung itu hanya berkedip ke arahku?` | `Tunggu... apa patung tadi barusan berkedip ke arahku?` | `Tunggu... tadi patung itu barusan ngedip ke aku?` | `Tunggu... apakah patung itu baru saja berkedip ke arahku?` |
| `rpg_short_ui` | `Equip` | `Perlengkapan` | `Perlengkapan` | `Perlengkapan` | `Perlengkapan` |

## Feature Comparison Matrix

| Capability | `LokaRPG` `v0.3.0` | `huchukato/RPGM-Translator-Tool` | `Lord0fTurk/RPGMLocalizer` | `davide97l/rpgmaker-mv-translator` |
|---|:---:|:---:|:---:|:---:|
| MV Logic Guard (`111`/`355`/`655`/`MapInfos`) | Yes (100.0%) | Partial (98.6%) | Partial (97.2%) | Staged subset (100.0%) |
| Yanfly Namebox & Escape Shield | Yes (100.0%) | Partial (92.5%) | Yes (100.0%) | Partial (83.8%) |
| Pixel-Width 4-Line Pagination (`Pillow`) | Yes (100.0%) | No (30.0%) | Char-wrap (30.0%) | Char-wrap (47.5%) |
| Indonesian Post-Edit & Forbidden Guard | Yes (96.2%-100.0%) | No (96.2% raw) | No (97.5% raw) | No (100.0% raw) |
| Headless Python `3.11`-`3.13` CLI + Web UI | Yes (CLI + FastAPI UI + Telemetry) | GUI + Python API | PyQt6 (offscreen Qt) | CLI (`legacy-cgi` req) |
| Free Mode (`$0`) + Hybrid + BYOK / Ollama AI | Yes (`clients5` + Hybrid + BYOK/Ollama) | Yes (Google/Bing + LLM) | Yes (Google + LLM) | Free only (`googletrans`) |

## Blind LLM-as-a-Judge Pack

To score Indonesian naturalness without brand bias, run `python benchmarks/run_real_tools_benchmark.py --modes free hybrid ai raw_ai` (or `--export-judge-pack` / `python benchmarks/export_judge_pack.py`) to export anonymized shuffled items (`seed=42`) and their decoding key.

## Blind LLM-as-a-Judge 2 Juri (Gemini Web & Claude, 30 item teracak x 2 juri = 60 penilaian, `seed=42`)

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

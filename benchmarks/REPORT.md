# EN->ID Head-to-Head Real-Tool Benchmark Report (`LokaRPG` v0.2.1)

- **Generated (UTC)**: `2026-12-08T12:22:30+00:00`
- **Execution Mode**: `live`
- **Fixture Game**: `benchmarks/mv_bench_game/` (`80` curated lines + `111`/`355`/`655`/`356`/`108` logic traps, `MapInfos.json`, `MPP_ChoiceEX`, Yanfly nameboxes, >4-line boxes)
- **Reproduce Locally**: `python benchmarks/run_real_tools_benchmark.py` (or `--offline` for CI smoke check)

## Real-Tool Head-to-Head Comparison

| Tool / Pipeline | GitHub / Commit | Coverage | Logic & `MapInfos` Safety | Escape & Namebox Preservation | Layout & 4-Line Safety | Forbidden Word/Format Free | Naturalness (`chrF`) | Notes |
|---|---|---:|---:|---:|---:|---:|---:|---|
| [**`LokaRPG` v0.2.1 (Mode Gratis)**](https://github.com/isyanpcr/LokaRPG) (`0.2.1`) | `0.2.1` | 100.0% | 100.0% | 100.0% | 100.0% | 100.0% | 76.25 | Ran cleanly headlessly |
| Raw Google Translate (`clients5`) | `text-onl` | 100.0% | N/A (text-only) | 100.0% | 30.0% | 97.5% | 68.47 | Direct string-only MT baseline (no JSON parser or Pillow layout) |
| [davide97l/rpgmaker-mv-translator](https://github.com/davide97l/rpgmaker-mv-translator) (`9f262321`) | `9f262321` | 62.5% | 100.0% | 83.8% | 47.5% | 100.0% | 14.31 | Ran cleanly headlessly |
| [huchukato/RPGM-Translator-Tool](https://github.com/huchukato/RPGM-Translator-Tool) (`66709f32`) | `66709f32` | 100.0% | 98.6% | 92.5% | 30.0% | 96.2% | 72.24 | Backend `bing_turbo` (google /m rate-limited 429); Extracted 133 items (133 segmented), patched 125 |
| [Lord0fTurk/RPGMLocalizer](https://github.com/Lord0fTurk/RPGMLocalizer) (`25218088`) | `25218088` | 100.0% | 97.2% | 100.0% | 30.0% | 97.5% | 71.61 | Ran cleanly headlessly |

## Side-by-Side Output Samples (`www/data/`)

| Kategori | Sumber (`EN`) | LokaRPG v0.2.1 (Mode Gratis) |
|---|---|---|
| `escape_codes` | `\n<Raka>Halt, \N[1]! Are you carrying the \C[2]Red Potion\C[0] that \N[2] asked for?` | `\n<Raka>Berhenti, \N[1]! Apakah kamu membawa \C[2]Red Potion\C[0] itu \N[2] diminta?` |
| `mpp_choice_ex` | `if(s[1]) Accept the secret mission` | `if(s[1]) Terima misi rahasia` |
| `indonesian_possessives_casual` | `I must finish my study first, so that I can guide Alden tomorrow!` | `Aku harus menyelesaikan studiku dulu, agar aku bisa membimbing Alden besok!` |
| `loanword_tech_traps` | `Take a quick selfie with your smartphone before sending that email!` | `Ambil selfie cepat dengan HPmu sebelum mengirim email itu!` |
| `punctuation_emoji_parity` | `Wait... did that statue just blink at me?` | `Tunggu... apakah patung itu hanya berkedip ke arahku?` |
| `rpg_short_ui` | `Equip` | `Perlengkapan` |

## Feature Comparison Matrix

| Capability | `LokaRPG` `v0.2.1` | `huchukato/RPGM-Translator-Tool` | `Lord0fTurk/RPGMLocalizer` | `davide97l/rpgmaker-mv-translator` |
|---|:---:|:---:|:---:|:---:|
| MV Logic Guard (`111`/`355`/`655`/`MapInfos`) | Yes (100.0%) | Partial (98.6%) | Partial (97.2%) | Staged subset (100.0%) |
| Yanfly Namebox & Escape Shield | Yes (100.0%) | Partial (92.5%) | Yes (100.0%) | Partial (83.8%) |
| Pixel-Width 4-Line Pagination (`Pillow`) | Yes (100.0%) | No (30.0%) | Char-wrap (30.0%) | Char-wrap (47.5%) |
| Indonesian Post-Edit & Forbidden Guard | Yes (`-ku`/`-mu`, 100.0%) | No (96.2% raw) | No (97.5% raw) | No (100.0% raw) |
| Headless Python `3.11`-`3.13` CLI + Web UI | Yes (CLI + FastAPI UI) | GUI + Python API | PyQt6 (offscreen Qt) | CLI (`legacy-cgi` req) |
| Free Mode (`$0`) + BYOK / Ollama AI Mode | Yes (`clients5` + BYOK/Ollama) | Yes (Google/Bing + LLM) | Yes (Google + LLM) | Free only (`googletrans`) |

## Blind LLM-as-a-Judge Pack

To score Indonesian naturalness without brand bias, run `python benchmarks/run_real_tools_benchmark.py --export-judge-pack` (or `python benchmarks/export_judge_pack.py`) to export [`blind_judge_pack.md`](blind_judge_pack.md) (30 shuffled `System A/B/C` items ready for Gemini Web) and [`blind_judge_key.json`](blind_judge_key.json).

## Blind LLM-as-a-Judge Naturalness Evaluation (Gemini Web, 30 Shuffled Items)

All candidate outputs (`System A`/`B`/`C`) were anonymized and randomly shuffled per item (`seed=42`) in [`blind_judge_pack.md`](blind_judge_pack.md), scored independently by Gemini Web in [`blind_judge_scores.json`](blind_judge_scores.json), and decoded via [`blind_judge_key_round1.json`](blind_judge_key_round1.json) using `decode_judge_scores()`.

| System | Items Scored | Naturalness (`/10`) | Accuracy (`/10`) | RPG Tone (`/10`) | Overall (`/10`) | Wins / Ties / Losses |
|---|---:|---:|---:|---:|---:|---:|
| **LokaRPG v0.2.1 (Mode Gratis)** | 30 | 7.93 | 9.03 | 9.07 | 8.68 | 9 / 18 / 3 |
| **Raw Google Translate (clients5)** | 30 | 7.47 | 8.90 | 8.47 | 8.28 | 3 / 18 / 9 |
| **huchukato/RPGM-Translator-Tool** | 5 | 1.00 | 1.00 | 1.00 | 1.00 | 0 / 0 / 5 |

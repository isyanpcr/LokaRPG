# EN->ID Head-to-Head Real-Tool Benchmark Report (`LokaRPG` v0.2.1)

- **Generated (UTC)**: `2026-12-08T08:23:40+00:00`
- **Execution Mode**: `live`
- **Fixture Game**: `benchmarks/mv_bench_game/` (`80` curated lines + `111`/`355`/`655`/`356`/`108` logic traps, `MapInfos.json`, `MPP_ChoiceEX`, Yanfly nameboxes, >4-line boxes)
- **Reproduce Locally**: `python benchmarks/run_real_tools_benchmark.py` (or `--offline` for CI smoke check)

## Real-Tool Head-to-Head Comparison

| Tool / Pipeline | GitHub / Commit | Coverage | Logic & `MapInfos` Safety | Escape & Namebox Preservation | Layout & 4-Line Safety | Forbidden Word/Format Free | Naturalness (`chrF`) | Notes |
|---|---|---:|---:|---:|---:|---:|---:|---|
| [**`LokaRPG` v0.2.1 (Mode Gratis)**](https://github.com/isyanpcr/LokaRPG) (`0.2.1`) | `0.2.1` | 100.0% | 100.0% | 100.0% | 100.0% | 100.0% | 76.25 | Ran cleanly headlessly |
| [davide97l/rpgmaker-mv-translator](https://github.com/davide97l/rpgmaker-mv-translator) (`9f262321`) | `9f262321` | N/A | N/A | N/A | N/A | N/A | N/A | Failed (``    from ._models import Request, Response \|   File "<BENCH_TMP>\Lib\site-packages\httpx\_models.py", line 1, in <module> \|     import cgi \| ModuleNotFoundError: No module named 'cgi'``) |
| [huchukato/RPGM-Translator-Tool](https://github.com/huchukato/RPGM-Translator-Tool) (`66709f32`) | `66709f32` | 16.2% | 100.0% | 95.0% | 32.5% | 100.0% | 18.71 | Ran cleanly headlessly |
| [Lord0fTurk/RPGMLocalizer](https://github.com/Lord0fTurk/RPGMLocalizer) (`25218088`) | `25218088` | N/A | N/A | N/A | N/A | N/A | N/A | Failed (``    from .base import BaseParser \|   File "<BENCH_TMP>\src\core\parsers\base.py", line 3, in <module> \|     from PyQt6.QtCore import QObject, pyqtSignal as Signal \| ModuleNotFoundError: No module named 'PyQt6'``) |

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
| MV Logic Guard (`111`/`355`/`655`/`MapInfos`) | Yes (100.0%) | Partial | N/A | N/A |
| Yanfly Namebox & Escape Shield | Yes (100.0%) | Partial | N/A | N/A |
| Pixel-Width 4-Line Pagination (`Pillow`) | Yes (100.0%) | No | N/A | N/A |
| Indonesian Post-Edit & Forbidden Word Guard | Yes (`-ku`/`-mu`, YAML) | No | N/A | N/A |
| Headless Python `3.11`-`3.13` CLI + Web UI | Yes | CLI only | No (`PyQt6` GUI) | No (`cgi` broken on `3.13`) |
| Free Mode (`$0`) + BYOK / Ollama AI Mode | Yes | Limited | N/A | Free only |

## Blind LLM-as-a-Judge Pack

To score Indonesian naturalness without brand bias, run `python benchmarks/run_real_tools_benchmark.py --export-judge-pack` (or `python benchmarks/export_judge_pack.py`) to export [`blind_judge_pack.md`](blind_judge_pack.md) (30 shuffled `System A/B/C` items ready for Gemini Web) and [`blind_judge_key.json`](blind_judge_key.json).

## Blind LLM-as-a-Judge Naturalness Evaluation (Gemini Web, 30 Shuffled Items)

All candidate outputs (`System A`/`B`/`C`) were anonymized and randomly shuffled per item (`seed=42`) in [`blind_judge_pack.md`](blind_judge_pack.md), scored independently by Gemini Web in [`blind_judge_scores.json`](blind_judge_scores.json), and decoded via [`blind_judge_key.json`](blind_judge_key.json) using `decode_judge_scores()`.

| System | Items Scored | Naturalness (`/10`) | Accuracy (`/10`) | RPG Tone (`/10`) | Overall (`/10`) | Wins / Ties / Losses |
|---|---:|---:|---:|---:|---:|---:|
| **LokaRPG v0.2.1 (Mode Gratis)** | 30 | 7.93 | 9.03 | 9.07 | 8.68 | 9 / 18 / 3 |
| **Raw Google Translate (clients5)** | 30 | 7.47 | 8.90 | 8.47 | 8.28 | 3 / 18 / 9 |
| **huchukato/RPGM-Translator-Tool** | 5 | 1.00 | 1.00 | 1.00 | 1.00 | 0 / 0 / 5 |

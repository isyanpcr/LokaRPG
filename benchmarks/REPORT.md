# EN->ID Comparative Benchmark Report (`LokaRPG` v0.2.0)

- **Generated (UTC)**: `2026-12-08T07:24:56+00:00`
- **Execution Mode**: `live`
- **Dataset**: `80` curated RPG Maker MV EN->ID lines (`benchmarks/dataset_en_id_mv.json`)
- **Layout Measurement**: `TextWidthMeasurer` (backend: `pillow_truetype`, `safety_margin=0.85`)
- **Reproduce Locally**: `python benchmarks/run_benchmark.py` (or `--offline` for CI smoke check)

## Objective Comparison Table

| Pipeline | Escape Code Preservation | Layout & 4-Line Safety | Forbidden Word/Format Free | Punctuation & Emoji Parity | Naturalness (`chrF`) | Throughput | API Cost |
|---|---:|---:|---:|---:|---:|---:|---:|
| Raw Google Translate (`clients5`) | 100.0% | 31.2% | 98.8% | 100.0% | 68.47 | 20.7 lines/s | $0.00 |
| Standard Regex-Shield MT Baseline | 100.0% | 31.2% | 98.8% | 100.0% | 67.93 | 58.9 lines/s | $0.00 |
| **`LokaRPG` / `rpgmv-id-translator` v0.2.0 (Mode Gratis)** | 100.0% | 100.0% | 100.0% | 100.0% | 77.09 | 20.0 lines/s | $0.00 |

## Perbandingan Sampel Side-by-Side (EN -> ID)

| Kategori | Sumber (`EN`) | Raw Google | LokaRPG v0.2.0 |
|---|---|---|---|
| `escape_codes` | `\n<Raka>Halt, \N[1]! Are you carrying the \C[2]Red Potion\C[0] that \N[2] asked for?` | \n<Raka>Berhenti, \N[1]! Apakah Anda membawa \C[2]Ramuan Merah\C[0] yang diminta \N[2]? | \n<Raka>Berhenti,\N[1]! Apakah kamu membawa \C[2]Ramuan Merah\C[0] itu\N[2] diminta? |
| `mpp_choice_ex` | `if(s[1]) Accept the secret mission` | if(s[1]) Terima misi rahasia | if(s[1]) Terima misi rahasia |
| `indonesian_possessives_casual` | `I must finish my study first, so that I can guide Alden tomorrow!` | Aku harus menyelesaikan studiku dulu, agar aku bisa membimbing Alden besok! | Aku harus menyelesaikan studiku dulu, agar aku bisa membimbing Alden besok! |
| `loanword_tech_traps` | `Take a quick selfie with your smartphone before sending that email!` | Ambil selfie cepat dengan ponsel cerdas Anda sebelum mengirim email itu! | Ambil selfie cepat dengan ponsel cerdas kamu sebelum mengirim email itu! |
| `punctuation_emoji_parity` | `Wait... did that statue just blink at me?` | Tunggu...apakah patung itu hanya berkedip ke arahku? | Tunggu...apakah patung itu hanya berkedip ke arahku? |
| `rpg_short_ui` | `Equip` | Melengkapi | Pasang |

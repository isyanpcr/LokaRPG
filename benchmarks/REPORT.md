# EN->ID Comparative Benchmark Report (`LokaRPG` v0.2.0)

- **Generated (UTC)**: `2026-12-08T07:11:22+00:00`
- **Execution Mode**: `live`
- **Dataset**: `80` curated RPG Maker MV EN->ID lines (`benchmarks/dataset_en_id_mv.json`)
- **Layout Measurement**: `TextWidthMeasurer` (backend: `pillow_truetype`, `safety_margin=0.85`)
- **Reproduce Locally**: `python benchmarks/run_benchmark.py` (or `--offline` for CI smoke check)

## Objective Comparison Table

| Pipeline | Escape Code Preservation | Layout & 4-Line Safety | Forbidden Word/Format Free | Punctuation & Emoji Parity | Naturalness (`chrF`) | Throughput | API Cost |
|---|---:|---:|---:|---:|---:|---:|---:|
| Raw Google Translate (`clients5`) | 100.0% | 31.2% | 98.8% | 100.0% | 68.32 | 17.7 lines/s | $0.00 |
| Standard Regex-Shield MT Baseline | 100.0% | 31.2% | 98.8% | 100.0% | 67.77 | 36.3 lines/s | $0.00 |
| **`LokaRPG` / `rpgmv-id-translator` v0.2.0 (Mode Gratis)** | 100.0% | 100.0% | 100.0% | 100.0% | 77.14 | 17.3 lines/s | $0.00 |

## Perbandingan Sampel Side-by-Side (EN -> ID)

| Kategori | Sumber (`EN`) | Raw Google | LokaRPG v0.2.0 |
|---|---|---|---|
| `escape_codes` | `\n<Velo>Halt, \N[1]! Are you carrying the \C[2]Red Potion\C[0] that \N[2] asked for?` | \n<Velo>Berhenti, \N[1]! Apakah Anda membawa \C[2]Ramuan Merah\C[0] yang diminta \N[2]? | \n<Velo>Berhenti,\N[1]! Apakah kamu membawa \C[2]Ramuan Merah\C[0] itu\N[2] diminta? |
| `mpp_choice_ex` | `if(s[1]) Accept the secret mission` | if(s[1]) Terima misi rahasia | if(s[1]) Terima misi rahasia |
| `indonesian_possessives_casual` | `I must continue my study, so that I can impress Mentor when he returns!` | Saya harus melanjutkan studi saya, agar saya dapat mengesankan Mentor ketika dia kembali! | Aku harus melanjutkan studiku, agar aku bisa mengesankan Mentor ketika dia kembali! |
| `loanword_tech_traps` | `Take a quick selfie with your smartphone before sending that email!` | Ambil selfie cepat dengan ponsel cerdas Anda sebelum mengirim email itu! | Ambil selfie cepat dengan ponsel cerdas kamu sebelum mengirim email itu! |
| `punctuation_emoji_parity` | `Wait... did that statue just blink at me?` | Tunggu...apakah patung itu hanya berkedip ke arahku? | Tunggu...apakah patung itu hanya berkedip ke arahku? |
| `rpg_short_ui` | `Equip` | Melengkapi | Pasang |

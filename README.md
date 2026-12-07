# RPGMV-ID Translator

Penerjemah otomatis khusus **dialog game RPG Maker MV dari Bahasa Inggris ke Bahasa Indonesia (EN -> ID)**, dirancang agar aman dari crash, menjaga kode kontrol RPG Maker, dan menghasilkan bahasa Indonesia yang natural.

> **Status Saat Ini:** Langkah 0 (Persiapan & Spike Teknis) menuju `v0.01` -> `v0.1`.

## Peta Pengembangan (`v0.01` -> `v0.1`)

- **Langkah 0 (Saat ini):** Fondasi repo, fixture MV sintetis, skrip uji *round-trip* JSON, skrip uji *token survival* Google (`clients5`/`gtx`), dan *evaluation set* awal EN->ID.
- **`v0.01`:** `Project Inspector` + Golden Round-Trip JSON di CI.
- **`v0.02`:** MV Event Parser (`101/401`, `102/402`, `105/405`, `displayName`) + *String-as-Logic Scanner*.
- **`v0.03`:** Escape Shield (Mode Gratis & AI) + Normalisasi + Validator 3-Lapis.
- **`v0.04`:** SQLite WAL Cache + Translation Memory.
- **`v0.05`:** Mode 1 Gratis Instan (*Kualitas Draf* — tanpa API key + Post-Edit EN->ID).
- **`v0.06`:** Mode 2 AI Cerdas (BYOK Cloud & Ollama Lokal + Auto-Profiler + Pronoun Matrix).
- **`v0.07`:** `Layout Engine` (`Pillow font.getlength()` + Word-Wrap + Auto-Pagination aman).
- **`v0.08`:** QA Linguistik (`lingua-py`), Output Builder (`patch-id.zip`, Delta Patch, `.xlsx`), & CLI lengkap.
- **`v0.09`:** Backend FastAPI Hardened (`127.0.0.1`, `X-Local-Token`, `keyring`, `JobManager` + SSE).
- **`v0.1`:** Web UI Lokal Final + `run.bat` anti-stub Windows.

## Menjalankan Uji Langkah 0 (Spike)

```bash
# 1. Buat virtual environment (Python 3.11+)
python -m venv .venv
# Windows:
.venv\Scripts\activate
# Linux/macOS:
source .venv/bin/activate

# 2. Install dependensi dasar & dev
pip install -e ".[dev]"

# 3. Uji Golden Round-Trip JSON MV (offline)
python scripts/spike_roundtrip.py tests/fixtures/sample_mv_game/www/data

# 4. Uji Token Survival pada Google Translate gratis (butuh internet)
python scripts/spike_token_survival.py --limit 15

# 5. Jalankan unit test
pytest -v
```

## Catatan Hak Cipta & Privasi

- Output `patch-id.zip` yang berisi file JSON penuh game hanya ditujukan untuk **penggunaan pribadi**. Untuk membagikan hasil terjemahan ke publik secara legal, gunakan format **Delta Patch** (tersedia di `v0.08+`).
- Teks dialog akan dikirim ke layanan terjemahan yang Anda pilih (Google Web atau penyedia API AI), kecuali jika memakai **Ollama Lokal** (100% offline).

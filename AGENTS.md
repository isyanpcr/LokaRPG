# AGENTS.md — Panduan Agen AI untuk LokaRPG

## Ringkasan Proyek
LokaRPG (`src/rpgmv_id/`) adalah alat lokalisasi game RPG Maker MV (EN -> ID) berbasis Python >=3.11 dengan CLI (`argparse`) dan Web UI lokal (`FastAPI` + vanilla JS/HTML/CSS di `127.0.0.1:18470`).

## Aturan Teknis Wajib
1. **Jangan merusak logika game:** Semua perubahan di `shield.py`, `validator.py`, `logic_scanner.py`, dan `postedit_id.py` harus menjaga keutuhan escape code RPG Maker MV, namebox, pilihan dialog, dan `MapInfos`.
2. **Batas layout:** Perubahan di `layout.py` wajib mempertahankan pembungkusan dialog 4 baris RPG Maker MV.
3. **Keamanan kredensial:** Jangan pernah menaruh API key secara hardcoded atau menampilkannya di log; gunakan `keyring` / Pydantic `SecretStr` / `sanitize_error_text`.
4. **Cakupan edit minimal:** Ubah hanya file yang relevan dengan issue dan selalu tambahkan unit test di folder `tests/` untuk setiap perbaikan bug.
5. **Format pesan commit & judul PR:** Gunakan *Conventional Commits* (`fix:`, `feat:`, `docs:`, `chore:`, `test:`) agar sinkron dengan Release Please.

## Verifikasi Wajib Sebelum Membuka PR
Jalankan seluruh perintah ini dan pastikan semuanya lulus tanpa error:
- `pytest -v`
- `ruff check .`
- `ruff format --check .`
- `node --check src/rpgmv_id/web/static/app.js`

# AGENTS.md — Panduan Agen AI untuk LokaRPG

## Ringkasan Proyek
LokaRPG (`src/lokarpg/`) adalah alat lokalisasi game RPG Maker MV & MZ (EN/JP -> ID) berbasis Python >=3.11 dengan CLI (`argparse`) dan Web UI lokal (`FastAPI` + vanilla JS/HTML/CSS di `127.0.0.1:18470`).

## Aturan Teknis Wajib
1. **Jangan merusak logika game:** Semua perubahan di `shield.py`, `validator.py`, `logic_scanner.py`, dan `src/lokarpg/l10n/en_id/postedit.py` harus menjaga keutuhan escape code RPG Maker MV/MZ, tag ruby/escape JP, namebox, pilihan dialog, dan `MapInfos`.
2. **Batas layout:** Perubahan di `layout.py` wajib mempertahankan pembungkusan dialog 4 baris RPG Maker MV/MZ.
3. **Keamanan kredensial:** Jangan pernah menaruh API key secara hardcoded atau menampilkannya di log; gunakan `keyring` / Pydantic `SecretStr` / `sanitize_error_text`.
4. **Cakupan edit minimal:** Ubah hanya file yang relevan dengan issue dan selalu tambahkan unit test di folder `tests/` untuk setiap perbaikan bug.
5. **Format pesan commit & judul PR:** Gunakan *Conventional Commits* (`fix:`, `feat:`, `docs:`, `chore:`, `test:`) agar sinkron dengan Release Please.
6. **Jangan mem-patch global `os.name` di tes:** Patching `os.name` secara global merusak `pathlib.Path` lintas OS (mis. memicu `NotImplementedError` di Linux/CI saat menguji jalur Windows atau sebaliknya). Patch referensi modul `os` lokal target saja (mis. `patch("lokarpg.core.cache.os", SimpleNamespace(name="nt", path=os.path))`, lihat `tests/test_v041_wave10_core_perf_rules.py:390-393`).

## Verifikasi Wajib Sebelum Membuka PR
Jalankan seluruh perintah ini dan pastikan semuanya lulus tanpa error:
- `pytest -v`
- `ruff check .`
- `ruff format --check .`
- `node --check src/lokarpg/web/static/app.js`
- `node --check src/lokarpg/web/static/editor.js`
- `node --check src/lokarpg/web/static/vendor/tanstack-virtual-core.js`
- `node --check src/lokarpg/data/plugins/LokaRPG_QAReporter.js`

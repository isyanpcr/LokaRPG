# RPGMV-ID Translator (`v0.1.0`)

Alat penerjemah khusus game **RPG Maker MV dari Bahasa Inggris ke Bahasa Indonesia (EN &rarr; ID)** yang menjaga keutuhan kode kontrol MV, logika event, dan tata letak kotak dialog.

## Fitur Utama

- **Preflight & Pelindung Skrip Aman**: Membaca `www/data/` atau `data/`, mendeteksi RPG Maker MZ dan bundle Enigma terenkripsi, serta melindungi `String-as-Logic` (`355/655` skrip JS, `356` plugin command, `108/408` komentar, cabang bersyarat `111`, tag note, dan `plugins.js`).
- **Token Escape Shield + Validator 3-Lapis**: Melindungi token `\N[n]`, `\V[n]`, `\C[n]`, `\I[n]`, `\n<Nama>`, `\.`, `\|`, `\^`, `\px`, `\fs`, `%1`, `%s` serta memverifikasi struktur event `102/402` sebelum dikemas.
- **Layout Engine (`Pillow`)**: Normalisasi tipografi ASCII untuk font MV (mencegah kotak `□`) dan pembungkusan baris / *auto-pagination* 4 baris per kotak pesan berdasar lebar piksel `font.getlength()`.
- **Dua Mode Terjemahan**:
  1. **Mode Gratis Instan *(Kualitas Draf &mdash; Tanpa API Key)***: Google Translate publik (`clients5` + fallback `gtx`) + kamus frasa pendek RPG + aturan post-edit deterministik (`santai`, `netral`, `formal`).
  2. **Mode AI Cerdas *(API Sendiri / Ollama Lokal)***: Stage 1 Auto-Profiler menyusun **Pronoun Matrix** (siapa berbicara dengan siapa) + Glosarium dalam YAML yang dapat disunting sebelum menerjemahkan batch per adegan.
- **SQLite WAL Cache, QA Linguistik & Output Lengkap**: Cache anti-racun, *human edit protection*, QA EN&rarr;ID (`lingua-py`, rasio panjang, angka, tanda baca, afiks Indonesia), serta ekspor **`patch-id.zip`**, **`patch-delta.json`**, **`review.xlsx`** (anti formula-injection), dan **`ManualTransFile.json`**.

---

## Instalasi & Menjalankan (Windows & CLI)

### 1. Cara Cepat Windows (`run.bat`)

Klik dua kali **`run.bat`** (atau jalankan dari terminal):

```bat
run.bat
```

`run.bat` otomatis:
- Memeriksa **Python 3.11+** (melewati stub Microsoft Store Windows melalui `py -3`),
- Membuat lingkungan virtual `.venv` bila belum ada,
- Menginstal paket melalui `.venv\Scripts\python.exe -m pip install -e .`,
- Menyalakan server lokal `127.0.0.1` pada port tersedia (bawaan `18470`) dan membuka browser ke Web UI.

### 2. Instalasi Manual (Windows / Linux / macOS)

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate
# Linux/macOS: source .venv/bin/activate
pip install -e ".[dev]"
mv-id web
```

Opsi `mv-id web`:

```bash
mv-id web --host 127.0.0.1 --port 18470 --no-browser
```

---

## Penggunaan CLI (`mv-id`)

```bash
# 1. Scan proyek & estimasi biaya AI
mv-id scan "D:\Games\SilverbrookMV" --provider gemini

# 2. Terjemahkan (Mode Gratis atau AI)
mv-id translate "D:\Games\SilverbrookMV" --mode free --register santai
mv-id translate "D:\Games\SilverbrookMV" --mode ai --provider gemini --register netral

# 3. Ekspor patch-id.zip, Delta Patch, review.xlsx, & coverage_report.json
mv-id export "D:\Games\SilverbrookMV" --zip out/patch-id.zip --delta out/patch-delta.json --xlsx out/review.xlsx --report out/coverage.json

# 4. Impor ulang hasil suntingan Excel lalu ekspor ulang
mv-id import-xlsx "D:\Games\SilverbrookMV" out/review.xlsx
mv-id export "D:\Games\SilverbrookMV" --zip out/patch-id-revisi.zip

# 5. Terapkan patch-delta.json komunitas ke versi game baru
mv-id apply-delta "D:\Games\SilverbrookMV_v1_1" out/patch-delta.json --out out/patch-v1_1.zip
```

Untuk menyetel API key lewat environment variable:
`GEMINI_API_KEY`, `DEEPSEEK_API_KEY`, `GROQ_API_KEY`, `OPENROUTER_API_KEY`, atau `OPENAI_API_KEY`.

---

## Panduan Model AI & Ollama Lokal (EN &rarr; ID)

| Penyedia | Model Rekomendasi | Catatan |
|---|---|---|
| Google Gemini | `gemini-2.5-flash-lite` | Cepat, murah, mendukung JSON Schema + prefix cache |
| DeepSeek | `deepseek-flash` | Kualitas dialog naratif EN&rarr;ID sangat baik |
| Groq | `openai/gpt-oss-20b` | Throughput sangat tinggi |
| Ollama Lokal | `qwen3:8b`, `gemma4:e4b` | 100% offline, memakai `num_ctx: 8192/16384` dan menekan blok `<think>` |
| Ollama Stage 2 | `translategemma:4b` | Khusus Stage 2 plain-text; otomatis ditolak di Stage 1 Auto-Profiler |

> **Catatan jujur tentang model lokal kecil (7B&ndash;8B):** Model lokal ukuran 7B&ndash;8B cukup andal pada gaya bahasa **netral** dan **formal**, tetapi pada ragam **santai** atau slang/sarkasme antar tokoh hasilnya terkadang terasa kaku dibanding model cloud. Untuk hasil dialog kasual paling alami, gunakan `Mode AI Cerdas` cloud atau sunting baris kunci lewat `review.xlsx`.

---

## Cara Memasang Hasil Patch (`patch-id.zip` vs `patch-delta.json`)

### Opsi A: Memasang `patch-id.zip` (Pemakaian Pribadi)

1. **Cadangkan (backup)** folder `www/data/` (atau `data/`) asli di folder instalasi game.
2. Ekstrak seluruh isi `patch-id.zip` langsung ke folder utama game (tempat file `.exe` game berada).
3. Saat diminta menimpa file JSON di `www/data/` atau `data/`, pilih **Replace / Yes to All**.
4. Baca file `CARA_PASANG.txt` di dalam arsip ZIP untuk detail per proyek.

### Opsi B: Berbagi ke Komunitas dengan `patch-delta.json`

File `patch-delta.json` **tidak menyertakan** file JSON asli game; berkas ini hanya berisi `source_hash` dan string terjemahan bahasa Indonesia sehingga aman dibagikan ke komunitas dan tetap bertahan jika indeks event bergeser pada pembaruan minor game. Penerima patch cukup menjalankan:

```bash
mv-id apply-delta "<folder-game-asli>" patch-delta.json --out patch-id.zip
```

---

## Hak Cipta, Privasi, & Keamanan

- **Hak Cipta**: Jangan mendistribusikan ulang `patch-id.zip` maupun file `data/*.json` asli milik developer game secara publik. Bagikan terjemahan komunitas dalam format **`patch-delta.json`**.
- **Privasi**: Backend Web UI hanya mengikat ke loopback (`127.0.0.1` / `localhost`) dengan validasi `Host`, `Origin`, token sesi acak `X-Local-Token`, dan kredensial disimpan terpisah lewat memory sesi / Credential Manager OS (tidak pernah ditulis ke SQLite atau `manifest.json`).

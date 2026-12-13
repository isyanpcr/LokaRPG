@echo off
setlocal EnableExtensions
cd /d "%~dp0"

echo  _          _         ____  ____   ____
echo ^| ^|    ___ ^| ^| ____ _^|  _ \^|  _ \ / ___^|
echo ^| ^|   / _ \^| ^|/ / _` ^| ^|_) ^| ^|_) ^| ^|  _
echo ^| ^|__^| (_) ^|   ^< (_^| ^|  _ ^<^|  __/^| ^|_^| ^|
echo ^|_____\___/^|_^|\_\__,_^|_^| \_\_^|    \____^|
echo   LokaRPG - RPG Maker MV ^& MZ (EN -^> ID) Localizer
echo.

set "PY_CMD="
python -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)" >nul 2>&1
if not errorlevel 1 (
    set "PY_CMD=python"
) else (
    py -3 -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)" >nul 2>&1
    if not errorlevel 1 set "PY_CMD=py -3"
)

if not defined PY_CMD (
    echo [ERROR] Python 3.11+ tidak ditemukan atau tertutup alias Microsoft Store.
    echo Instal Python 3.11+ dari https://www.python.org/downloads/ dan centang "Add python.exe to PATH".
    pause
    exit /b 1
)

if not exist ".venv\Scripts\python.exe" (
    echo Membuat virtual environment lokal di .venv ...
    %PY_CMD% -m venv ".venv"
    if errorlevel 1 (
        echo [ERROR] Gagal membuat .venv.
        pause
        exit /b 1
    )
)

".venv\Scripts\python.exe" -c "import lokarpg, fastapi, uvicorn, multipart, keyring, lingua, openpyxl, PIL, httpx, pydantic, yaml" >nul 2>&1
if errorlevel 1 (
    echo Menginstal dependensi LokaRPG pertama kali ^(membutuhkan koneksi internet^) ...
    ".venv\Scripts\python.exe" -m pip install -e .
    if errorlevel 1 (
        echo [ERROR] Gagal menginstal dependensi proyek. Periksa koneksi internet Anda lalu coba lagi.
        pause
        exit /b 1
    )
)

echo Menjalankan LokaRPG Web UI Lokal ...
set "LOKARPG_NO_BANNER=1"
".venv\Scripts\python.exe" -m lokarpg.cli web %*
if errorlevel 1 (
    echo [ERROR] Server berhenti dengan kesalahan.
    pause
    exit /b 1
)

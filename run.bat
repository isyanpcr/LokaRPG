@echo off
chcp 65001 >nul
setlocal EnableExtensions
set "PYTHONUTF8=1"
pushd "%~dp0"
if errorlevel 1 (
    echo [ERROR] Gagal masuk ke folder proyek "%~dp0".
    pause
    exit /b 1
)
rem Peluncur otomatis LokaRPG Web UI untuk Windows
rem Menyiapkan ruang kerja lokal dan membuka browser
rem Tekan Ctrl+C atau tutup jendela ini untuk berhenti

echo.
echo   ----------------------------------------------------------
echo   LokaRPG - RPG Maker MV ^& MZ (EN/JP -^> ID) Localizer
echo   ----------------------------------------------------------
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
    echo [PERLU PYTHON] Python 3.11+ belum terpasang di komputer ini.
    echo Unduh gratis di https://www.python.org/downloads/ lalu centang "Add python.exe to PATH".
    pause
    popd
    exit /b 1
)

if not exist ".venv\Scripts\python.exe" (
    echo Menyiapkan ruang kerja lokal ^(.venv^) ...
    %PY_CMD% -m venv ".venv"
    if errorlevel 1 (
        echo [GAGAL] Tidak bisa membuat ruang kerja .venv.
        pause
        popd
        exit /b 1
    )
)

".venv\Scripts\python.exe" -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)" >nul 2>&1
if errorlevel 1 (
    echo [ERROR] Ruang kerja .venv rusak atau tidak memakai Python 3.11+. Hapus folder .venv lalu jalankan ulang run.bat.
    pause
    popd
    exit /b 1
)

".venv\Scripts\python.exe" -c "import lokarpg, fastapi, uvicorn, python_multipart, keyring, lingua, openpyxl, PIL, httpx, pydantic, yaml" >nul 2>&1
if errorlevel 1 (
    echo Memasang komponen LokaRPG pertama kali ^(membutuhkan koneksi internet^) ...
    ".venv\Scripts\python.exe" -m pip install -e .
    if errorlevel 1 (
        echo [ERROR] Gagal menginstal dependensi proyek. Periksa koneksi internet Anda lalu coba lagi.
        pause
        popd
        exit /b 1
    )
)

echo Membuka LokaRPG Web UI di browser ...
echo ^(Biarkan jendela ini tetap terbuka saat menerjemahkan game^)
set "LOKARPG_NO_BANNER=1"
".venv\Scripts\python.exe" -m lokarpg.cli web %*
if errorlevel 1 (
    echo [ERROR] Server LokaRPG berhenti karena gangguan.
    pause
    popd
    exit /b 1
)
popd

@echo off
chcp 65001 >nul
setlocal EnableExtensions
set "PYTHONUTF8=1"
pushd "%~dp0"
if not "%ERRORLEVEL%"=="0" goto :pushd_failed
rem Peluncur otomatis LokaRPG Web UI untuk Windows
rem Menyiapkan ruang kerja lokal dan membuka browser
rem Tekan Ctrl+C atau tutup jendela ini untuk berhenti

echo.
echo   ----------------------------------------------------------
echo   LokaRPG - RPG Maker MV ^& MZ (EN/JP -^> ID) Localizer
echo   ----------------------------------------------------------
echo.

if exist ".venv\Scripts\python.exe" goto :check_venv

set "PY_CMD="
python -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)" >nul 2>&1
if "%ERRORLEVEL%"=="0" set "PY_CMD=python"
if defined PY_CMD goto :have_py
py -3 -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)" >nul 2>&1
if "%ERRORLEVEL%"=="0" set "PY_CMD=py -3"
if not defined PY_CMD goto :no_python

:have_py
echo Menyiapkan ruang kerja lokal ^(.venv^) ...
%PY_CMD% -m venv ".venv"
if not "%ERRORLEVEL%"=="0" goto :venv_create_failed

:check_venv
".venv\Scripts\python.exe" -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)" >nul 2>&1
if not "%ERRORLEVEL%"=="0" goto :venv_broken

".venv\Scripts\python.exe" -c "import lokarpg, fastapi, uvicorn, python_multipart, keyring, lingua, openpyxl, PIL, httpx, pydantic, yaml, rapidfuzz, polib" >nul 2>&1
if not "%ERRORLEVEL%"=="0" goto :install_deps

".venv\Scripts\python.exe" -c "import importlib.metadata as m, re; floors=(('starlette',(0,49,1)),('python-multipart',(0,0,31)),('pillow',(13,0,0))); p=lambda r:(lambda mt:((tuple(int(x) for x in mt.group(1).split('.'))+(0,0,0))[:3],bool(re.search(r'(?:a|b|rc|dev)\d*',mt.group(2),re.I))) if mt else ((0,0,0),True))(re.match(r'^(\d+(?:\.\d+)*)(.*)$',r.strip())); ok=lambda k,f:(lambda v,pre:v>f or (v==f and not pre))(*p(m.version(k))); raise SystemExit(0 if all(ok(k,f) for k,f in floors) else 1)" >nul 2>&1
if not "%ERRORLEVEL%"=="0" goto :upgrade_deps

".venv\Scripts\python.exe" -c "import importlib.metadata as m, pathlib, tomllib; p = tomllib.loads(pathlib.Path('pyproject.toml').read_text(encoding='utf-8'))['project']['version']; raise SystemExit(0 if m.version('lokarpg') == p else 1)" >nul 2>&1
if not "%ERRORLEVEL%"=="0" goto :refresh_meta
goto :run_web

:install_deps
echo Memasang komponen LokaRPG pertama kali ^(membutuhkan koneksi internet^) ...
".venv\Scripts\python.exe" -m pip install -e .
if not "%ERRORLEVEL%"=="0" goto :install_failed
goto :run_web

:upgrade_deps
echo Memperbarui komponen keamanan LokaRPG ^(membutuhkan koneksi internet^) ...
".venv\Scripts\python.exe" -m pip install --upgrade -e .
if not "%ERRORLEVEL%"=="0" echo [PERINGATAN] Gagal memperbarui komponen keamanan ^(mungkin sedang offline^). Melanjutkan dengan instalasi yang ada ...
goto :run_web

:refresh_meta
echo Memperbarui metadata paket LokaRPG ...
".venv\Scripts\python.exe" -m pip install --no-deps -e .
if not "%ERRORLEVEL%"=="0" echo [PERINGATAN] Gagal menyegarkan metadata paket ^(mungkin sedang offline^). Melanjutkan dengan instalasi yang ada ...
goto :run_web

:run_web
echo Membuka LokaRPG Web UI di browser ...
echo ^(Biarkan jendela ini tetap terbuka saat menerjemahkan game^)
set "LOKARPG_NO_BANNER=1"
".venv\Scripts\python.exe" -m lokarpg.cli web %*
set "EXIT_CODE=%ERRORLEVEL%"
if "%EXIT_CODE%"=="0" goto :web_ok
if "%EXIT_CODE%"=="130" goto :web_ok
if "%EXIT_CODE%"=="-1073741510" goto :web_ok
if "%EXIT_CODE%"=="3221225786" goto :web_ok
goto :server_failed
:web_ok
popd
exit /b 0

:pushd_failed
echo [ERROR] Gagal masuk ke folder proyek.
pause
exit /b 1

:no_python
echo [PERLU PYTHON] Python 3.11+ belum terpasang di komputer ini.
echo Unduh gratis di https://www.python.org/downloads/ lalu centang "Add python.exe to PATH".
set "EXIT_CODE=1"
goto :fail

:venv_create_failed
echo [GAGAL] Tidak bisa membuat ruang kerja .venv.
set "EXIT_CODE=1"
goto :fail

:venv_broken
echo [ERROR] Ruang kerja .venv rusak atau tidak memakai Python 3.11+. Hapus folder .venv lalu jalankan ulang run.bat.
set "EXIT_CODE=1"
goto :fail

:install_failed
echo [ERROR] Gagal menginstal dependensi proyek. Periksa koneksi internet Anda lalu coba lagi.
set "EXIT_CODE=1"
goto :fail

:server_failed
echo [ERROR] Server LokaRPG berhenti karena gangguan ^(kode %EXIT_CODE%^).
goto :fail

:fail
pause
popd
exit /b %EXIT_CODE%

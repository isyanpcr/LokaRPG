@echo off
setlocal
chcp 65001 >nul
pushd "%~dp0"
if errorlevel 1 (
    echo [ERROR] Gagal masuk ke folder aplikasi "%~dp0".
    pause
    exit /b 1
)
set "PYTHONUTF8=1"
set "PYTHONNOUSERSITE=1"
set "PYTHONHOME="
set "PYTHONPATH="
set "LOKARPG_NO_BANNER=1"

echo.
echo   ----------------------------------------------------------
echo   LokaRPG Portable - RPG Maker MV ^& MZ (EN/JP -^> ID)
echo   ----------------------------------------------------------
echo.

if not exist "%~dp0python\python.exe" (
    echo [ERROR] Folder runtime python tidak ditemukan di "%~dp0python\python.exe".
    echo Pastikan seluruh isi LokaRPG-windows-portable.zip sudah diekstrak sebelum dijalankan.
    popd
    pause
    exit /b 1
)

echo Membuka LokaRPG Web UI di browser lokal (mulai port 18470)...
echo Biarkan jendela ini tetap terbuka selama Anda menerjemahkan game.
"%~dp0python\python.exe" -m lokarpg.cli web --port 18470 %*
set "EXIT_CODE=%ERRORLEVEL%"
popd

if "%EXIT_CODE%"=="0" exit /b 0
if "%EXIT_CODE%"=="130" exit /b 0
if "%EXIT_CODE%"=="-1073741510" exit /b 0
if "%EXIT_CODE%"=="3221225786" exit /b 0

echo.
echo [ERROR] LokaRPG berhenti dengan kode %EXIT_CODE%.
echo Pastikan berkas arsip tidak diblokir Windows SmartScreen (Klik kanan -^> Properties -^> Unblock).
pause
exit /b %EXIT_CODE%

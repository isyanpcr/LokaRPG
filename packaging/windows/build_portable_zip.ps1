[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$WheelPath,

    [Parameter(Mandatory = $false)]
    [string]$OutputZip = "dist-portable\LokaRPG-windows-portable.zip",

    [Parameter(Mandatory = $false)]
    [string]$PythonVersion = "3.12"
)

$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $true

$resolvedMatches = @(Resolve-Path -LiteralPath $WheelPath)
if ($resolvedMatches.Count -ne 1) {
    throw "Expected exactly 1 wheel matching '$WheelPath', found $($resolvedMatches.Count)."
}
$resolvedWheel = $resolvedMatches[0].Path
$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$launcherSrc = Join-Path $scriptDir "LokaRPG.cmd"
if (-not (Test-Path -LiteralPath $launcherSrc)) {
    throw "Launcher not found: $launcherSrc"
}

$outputFullPath = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($OutputZip)
$outputDir = Split-Path -Parent $outputFullPath
if ($outputDir) {
    New-Item -ItemType Directory -Force -Path $outputDir | Out-Null
}

$stageRoot = Join-Path ([System.IO.Path]::GetTempPath()) ("lokarpg-portable-" + [Guid]::NewGuid().ToString("N"))
$uvRoot = Join-Path ([System.IO.Path]::GetTempPath()) ("lokarpg-uv-" + [Guid]::NewGuid().ToString("N"))
$pythonStage = Join-Path $stageRoot "python"
$uvCache = Join-Path $uvRoot ".uv-cache"
$uvPyDir = Join-Path $uvRoot ".uv-python"
$savedUvCache = $env:UV_CACHE_DIR
$savedUvPyDir = $env:UV_PYTHON_INSTALL_DIR
$tmpZip = $null

try {
    New-Item -ItemType Directory -Force -Path $stageRoot, $uvRoot, $uvCache, $uvPyDir | Out-Null

    # Install standalone CPython runtime (python-build-standalone) via uv.
    $env:UV_CACHE_DIR = $uvCache
    $env:UV_PYTHON_INSTALL_DIR = $uvPyDir
    uv python install $PythonVersion
    if ($LASTEXITCODE -ne 0) {
        throw "uv python install failed with exit code $LASTEXITCODE."
    }
    $installedPy = (uv python find --managed-python $PythonVersion).Trim()
    if ($LASTEXITCODE -ne 0 -or -not $installedPy) {
        throw "uv python find failed with exit code $LASTEXITCODE."
    }
    $installedPyRoot = Split-Path -Parent $installedPy
    Copy-Item -LiteralPath $installedPyRoot -Destination $pythonStage -Recurse -Force

    $portablePyExe = Join-Path $pythonStage "python.exe"
    if (-not (Test-Path -LiteralPath $portablePyExe)) {
        throw "Portable python.exe missing after copying python-build-standalone runtime: $portablePyExe"
    }

    uv pip install --python $portablePyExe --break-system-packages --no-compile-bytecode $resolvedWheel
    if ($LASTEXITCODE -ne 0) {
        throw "uv pip install failed with exit code $LASTEXITCODE."
    }
    $cliVersionLines = @(& $portablePyExe -B -m lokarpg.cli --version)
    if ($LASTEXITCODE -ne 0) {
        throw "Portable CLI version smoke-test failed with exit code $LASTEXITCODE."
    }
    $cliVersionRaw = if ($cliVersionLines.Count -gt 0) { $cliVersionLines[0] } else { $null }
    $cliVersion = if ($cliVersionRaw) { $cliVersionRaw.ToString().Trim() } else { "lokarpg" }
    Write-Host "Verified portable CLI version: $cliVersion"

    $repoRoot = Split-Path -Parent (Split-Path -Parent $scriptDir)
    $verifyScript = Join-Path $repoRoot "scripts\verify_dist_assets.py"
    if (-not (Test-Path -LiteralPath $verifyScript)) {
        throw "Required verification script not found: $verifyScript"
    }
    & $portablePyExe -B $verifyScript --installed
    if ($LASTEXITCODE -ne 0) {
        throw "verify_dist_assets.py failed with exit code $LASTEXITCODE."
    }

    Copy-Item -LiteralPath $launcherSrc -Destination (Join-Path $stageRoot "LokaRPG.cmd") -Force

    $guideText = @"
LokaRPG Portable untuk Windows ($cliVersion)
=======================================

Cara Menjalankan:
1. Ekstrak seluruh isi LokaRPG-windows-portable.zip ke folder biasa (mis. Documents\LokaRPG).
2. Klik ganda LokaRPG.cmd.
3. Launcher akan otomatis mencari port localhost kosong mulai dari 18470 lalu membuka Web UI di browser.

Catatan Windows SmartScreen:
Jika Windows menampilkan peringatan "Windows protected your PC" atau blokir berkas dari internet:
1. Klik kanan file LokaRPG-windows-portable.zip (atau LokaRPG.cmd) -> pilih Properties.
2. Centang kotak "Unblock" (Buka Blokir) di bagian bawah tab General -> klik Apply lalu OK.
3. Ekstrak ulang bila perlu, atau klik "More info" -> "Run anyway" pada dialog SmartScreen.

Keamanan & Privasi:
- Server hanya berjalan secara lokal di 127.0.0.1 (tidak mengunggah game ke server mana pun).
- Untuk mode 100% offline, gunakan Chrome/Edge On-Device Translator atau Ollama lokal.
"@
    $guidePath = Join-Path $stageRoot "CARA_PAKAI_PORTABLE.txt"
    [System.IO.File]::WriteAllText($guidePath, $guideText, [System.Text.UTF8Encoding]::new($false))

    $zipTargetDir = if ($outputDir) { $outputDir } else { [System.IO.Path]::GetDirectoryName($outputFullPath) }
    $tmpZip = Join-Path $zipTargetDir (".LokaRPG." + [Guid]::NewGuid().ToString("N") + ".tmp.zip")
    $itemsToZip = Get-ChildItem -LiteralPath $stageRoot -Force | Select-Object -ExpandProperty FullName
    Compress-Archive -LiteralPath $itemsToZip -DestinationPath $tmpZip -CompressionLevel Optimal

    Add-Type -AssemblyName System.IO.Compression.FileSystem
    $zip = [System.IO.Compression.ZipFile]::OpenRead($tmpZip)
    try {
        $entryNames = @($zip.Entries | ForEach-Object { $_.FullName.Replace('\', '/').ToLowerInvariant() })
    }
    finally {
        $zip.Dispose()
    }
    foreach ($requiredEntry in @("lokarpg.cmd", "cara_pakai_portable.txt", "python/python.exe")) {
        if (-not ($entryNames -contains $requiredEntry)) {
            throw "Portable ZIP validation failed: missing required entry '$requiredEntry'."
        }
    }
    $hasPkgEntry = $false
    foreach ($entryName in $entryNames) {
        if ($entryName.StartsWith("python/lib/site-packages/lokarpg/")) {
            $hasPkgEntry = $true
            break
        }
    }
    if (-not $hasPkgEntry) {
        throw "Portable ZIP validation failed: missing 'python/lib/site-packages/lokarpg/' entries."
    }

    if (Test-Path -LiteralPath $outputFullPath) {
        [System.IO.File]::Replace($tmpZip, $outputFullPath, $null)
    } else {
        [System.IO.File]::Move($tmpZip, $outputFullPath)
    }
    Write-Host "Built portable Windows archive: $outputFullPath"
}
finally {
    if ($null -eq $savedUvCache) {
        Remove-Item Env:UV_CACHE_DIR -ErrorAction SilentlyContinue
    } else {
        $env:UV_CACHE_DIR = $savedUvCache
    }
    if ($null -eq $savedUvPyDir) {
        Remove-Item Env:UV_PYTHON_INSTALL_DIR -ErrorAction SilentlyContinue
    } else {
        $env:UV_PYTHON_INSTALL_DIR = $savedUvPyDir
    }
    if ($tmpZip -and (Test-Path -LiteralPath $tmpZip)) {
        Remove-Item -LiteralPath $tmpZip -Force -ErrorAction SilentlyContinue
    }
    if (Test-Path -LiteralPath $stageRoot) {
        Remove-Item -LiteralPath $stageRoot -Recurse -Force -ErrorAction SilentlyContinue
    }
    if (Test-Path -LiteralPath $uvRoot) {
        Remove-Item -LiteralPath $uvRoot -Recurse -Force -ErrorAction SilentlyContinue
    }
}

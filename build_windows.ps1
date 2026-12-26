# build_windows.ps1 — Windows Packaging Script for HyDownload
# ========================================================================
# Equivalent of bundle_app.sh but for Windows 10/11.
# Stages aria2c.exe and 7z.exe, then uses PyInstaller to build a
# standalone one-directory distribution in dist/
#
# Prerequisites (install once):
#   choco install python aria2 7zip -y
#   pip install -r requirements.txt
#
# Usage:
#   powershell -ExecutionPolicy Bypass -File build_windows.ps1

$ErrorActionPreference = "Stop"
$AppName = "HyDownload"

Write-Host ""
Write-Host "=====================================================" -ForegroundColor Cyan
Write-Host "  HyDownload Manager — Windows Build Script" -ForegroundColor Cyan
Write-Host "=====================================================" -ForegroundColor Cyan
Write-Host ""

# ── 1. Locate real aria2c.exe (skip Chocolatey shims!) ───────────────────
# Note: C:\ProgramData\chocolatey\bin\aria2c.exe is a ~25KB Chocolatey shim
# that fails when copied standalone. Always prefer the real binary in lib\.
$Aria2Candidates = @()
if (Test-Path "C:\ProgramData\chocolatey\lib\aria2") {
    $Aria2Candidates += Get-ChildItem -Path "C:\ProgramData\chocolatey\lib\aria2" -Filter "aria2c.exe" -Recurse -ErrorAction SilentlyContinue | Select-Object -ExpandProperty FullName
}
$Aria2Candidates += @(
    "C:\Program Files\aria2\aria2c.exe",
    "C:\Program Files (x86)\aria2\aria2c.exe",
    "$env:LOCALAPPDATA\aria2\aria2c.exe"
)
$Aria2Path = $null
foreach ($p in $Aria2Candidates) {
    if ($p -and (Test-Path $p) -and ((Get-Item $p).Length -gt 500KB)) {
        $Aria2Path = $p
        break
    }
}
if (-not $Aria2Path) {
    $found = Get-Command "aria2c.exe" -ErrorAction SilentlyContinue
    if ($found -and ((Get-Item $found.Source).Length -gt 500KB)) {
        $Aria2Path = $found.Source
    }
}
if (-not $Aria2Path) {
    Write-Host "ERROR: Real aria2c.exe (>500KB) not found. Run: choco install aria2" -ForegroundColor Red
    exit 1
}
Write-Host "✓ aria2c found: $Aria2Path ($([math]::Round((Get-Item $Aria2Path).Length / 1MB, 2)) MB)" -ForegroundColor Green

# ── 2. Locate 7z.exe (and 7z.dll) ───────────────────────────────────────
$SevenZipCandidates = @(
    "C:\Program Files\7-Zip\7z.exe",
    "C:\Program Files (x86)\7-Zip\7z.exe",
    "$env:LOCALAPPDATA\7-Zip\7z.exe",
    "$env:PROGRAMFILES\7-Zip\7z.exe"
)
if (Test-Path "C:\ProgramData\chocolatey\lib\7zip") {
    $SevenZipCandidates += Get-ChildItem -Path "C:\ProgramData\chocolatey\lib\7zip" -Filter "7z.exe" -Recurse -ErrorAction SilentlyContinue | Select-Object -ExpandProperty FullName
}
$SevenZipPath = $null
foreach ($p in $SevenZipCandidates) {
    if ($p -and (Test-Path $p) -and ((Get-Item $p).Length -gt 100KB)) {
        $SevenZipPath = $p
        break
    }
}
if (-not $SevenZipPath) {
    $found = Get-Command "7z.exe" -ErrorAction SilentlyContinue
    if ($found -and ((Get-Item $found.Source).Length -gt 100KB)) {
        $SevenZipPath = $found.Source
    }
}
if (-not $SevenZipPath) {
    Write-Host "ERROR: 7z.exe not found. Run: choco install 7zip" -ForegroundColor Red
    exit 1
}
Write-Host "✓ 7z found: $SevenZipPath" -ForegroundColor Green

# ── 3. Stage binaries (and any sibling DLLs) in build_bin_v4/ ──────────────
$BuildBin = "build_bin_v4"
if (Test-Path $BuildBin) { Remove-Item -Recurse -Force $BuildBin }
New-Item -ItemType Directory -Path $BuildBin | Out-Null

Copy-Item $Aria2Path  "$BuildBin\aria2c.exe"
$Aria2Dir = Split-Path $Aria2Path -Parent
Get-ChildItem -Path $Aria2Dir -Filter "*.dll" -ErrorAction SilentlyContinue | ForEach-Object {
    Copy-Item $_.FullName "$BuildBin\"
}

Copy-Item $SevenZipPath "$BuildBin\7z.exe"
$SevenZipDir = Split-Path $SevenZipPath -Parent
if (Test-Path "$SevenZipDir\7z.dll") {
    Copy-Item "$SevenZipDir\7z.dll" "$BuildBin\7z.dll"
}
Write-Host "✓ Binaries staged in $BuildBin\:" -ForegroundColor Green
Get-ChildItem $BuildBin | ForEach-Object { Write-Host "   - $($_.Name) ($([math]::Round($_.Length / 1KB, 0)) KB)" }

# ── 4. Clean previous build artefacts ───────────────────────────────────
foreach ($d in @("build\v4")) {
    if (Test-Path $d) { Remove-Item -Recurse -Force $d }
}
if (Test-Path "$AppName.spec") { Remove-Item -Force "$AppName.spec" }

# ── 5. Run PyInstaller ───────────────────────────────────────────────────
Write-Host ""
Write-Host "Running PyInstaller..." -ForegroundColor Cyan

python packaging/make_icon.py $BuildBin
if ($LASTEXITCODE -ne 0) { throw "Icon generation failed" }
$PyInstallerArgs = @(
    "--distpath=dist-v4",
    "--workpath=build\v4",
    "--icon=build_bin_v4\HyDownload.ico",
    "--add-data=LICENSE;.",
    "--add-data=THIRD_PARTY.md;.",
    "--collect-all=aria2p",
    "--name=$AppName",
    "--windowed",           # No console window
    "--onedir",             # Folder output (faster startup than --onefile)
    "--noconfirm",
    # Bundle aria2c, 7z, and any sibling DLLs next to the exe under bin/
    "--add-data=build_bin_v4\*;bin",
    # Bundle the browser extension folder & QSS theme
    "--add-data=extension;extension",
    "--add-data=styles.qss;.",
    # Exclude heavy QtQuick modules we don't use
    "--exclude-module=PyQt6.QtQuick",
    "--exclude-module=PyQt6.QtQuickWidgets",
    "--exclude-module=PyQt6.QtQml",
    "--exclude-module=PyQt6.QtQmlModels",
    "main.py"
)

python -m PyInstaller @PyInstallerArgs

if ($LASTEXITCODE -ne 0) {
    Write-Host "PyInstaller FAILED (exit code $LASTEXITCODE)" -ForegroundColor Red
    exit $LASTEXITCODE
}

# ── 6. Verify output ────────────────────────────────────────────────────
$DistPath = "dist-v4\$AppName"
if (-not (Test-Path $DistPath)) {
    Write-Host "ERROR: Expected dist folder not found: $DistPath" -ForegroundColor Red
    exit 1
}

$ExePath = "$DistPath\$AppName.exe"
if (-not (Test-Path $ExePath)) {
    Write-Host "ERROR: Executable not found: $ExePath" -ForegroundColor Red
    exit 1
}

Write-Host ""
Write-Host "=====================================================" -ForegroundColor Green
$Tools = "$DistPath\_internal\bin"
& "$Tools\aria2c.exe" --version
if ($LASTEXITCODE -ne 0) { throw "Bundled aria2 failed" }
& "$Tools\7z.exe" i
if ($LASTEXITCODE -ne 0) { throw "Bundled 7-Zip failed" }
Write-Host "  Build successful!" -ForegroundColor Green
Write-Host "  Output: $DistPath\" -ForegroundColor Green
Write-Host "=====================================================" -ForegroundColor Green
Write-Host ""
Write-Host "To create a release ZIP, run:" -ForegroundColor Yellow
Write-Host "  Compress-Archive -Path `"dist-v4\$AppName\*`" -DestinationPath `"dist-v4\HyDownload-Manager-Windows.zip`"" -ForegroundColor Yellow

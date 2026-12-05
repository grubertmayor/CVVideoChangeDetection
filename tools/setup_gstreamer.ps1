# Install GStreamer (conda-forge) into the bgslibrary pixi environment, Windows.
# Idempotent: does nothing when the backend is already usable. Never changes a
# package that is already locked (OpenCV, numpy, Python, their libraries): it
# pins them, and stops with the diff if the solver still wants to change any.
# Changes only bgslibrary\pixi.toml and bgslibrary\pixi.lock. See docs\gstreamer_setup.md.
#
#   powershell -ExecutionPolicy Bypass -File tools\setup_gstreamer.ps1 [-DryRun] [-Force]   (-Force: solve even if already available)

param([switch]$DryRun, [switch]$Force)
$ErrorActionPreference = 'Stop'

$Root = Split-Path -Parent $PSScriptRoot
$Bgs = Join-Path $Root 'bgslibrary'
$Python = Join-Path $Bgs '.pixi\envs\default\python.exe'
$Packages = @('gstreamer', 'gst-plugins-base', 'gst-plugins-good', 'gst-plugins-bad', 'gst-libav', 'pygobject')
$env:PYTHONPATH = $Root

function Test-Backend {
    & $Python -c "import mkl_compat, gst_support, sys; s = gst_support.gstreamer_status(); print(s.message); sys.exit(0 if s.available else 1)" | Out-Host
    return ($LASTEXITCODE -eq 0)
}

if (-not (Get-Command pixi -ErrorAction SilentlyContinue)) { throw 'pixi is not on PATH (https://pixi.sh).' }
if (-not (Test-Path $Python)) { throw "pixi environment not found: $Python (run 'pixi install' in bgslibrary first)." }

if (-not $Force -and (Test-Backend)) { Write-Host 'GStreamer backend is already available; nothing to do.'; exit 0 }

$Work = Join-Path ([System.IO.Path]::GetTempPath()) ('gst_setup_' + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $Work | Out-Null
try {
    Copy-Item (Join-Path $Bgs 'pixi.toml'), (Join-Path $Bgs 'pixi.lock') $Work
    Copy-Item (Join-Path $Work 'pixi.lock') (Join-Path $Work 'pixi.lock.orig')

    function Invoke-DrySolve([string[]]$Specs) {
        Copy-Item (Join-Path $Bgs 'pixi.toml') $Work -Force
        Copy-Item (Join-Path $Work 'pixi.lock.orig') (Join-Path $Work 'pixi.lock') -Force
        Push-Location $Work
        try { & pixi add --no-install --platform win-64 @Specs | Out-Host; if ($LASTEXITCODE -ne 0) { throw 'pixi solve failed' } }
        finally { Pop-Location }
        $diff = & $Python -m tools.gst_lock_diff (Join-Path $Work 'pixi.lock.orig') (Join-Path $Work 'pixi.lock')
        return @{ Changed = ($LASTEXITCODE -ne 0); Lines = $diff }
    }

    Write-Host 'Dry-run solve...'
    $result = Invoke-DrySolve $Packages
    if ($result.Changed) {
        $result.Lines | Out-Host
        $pins = (($result.Lines | Where-Object { $_ -like 'pins:*' }) -replace '^pins:\s*', '').Split(' ', [System.StringSplitOptions]::RemoveEmptyEntries)
        Write-Host "Pinning the current versions: $($pins -join ' ')"
        $result = Invoke-DrySolve ($pins + $Packages)
        if ($result.Changed) {
            $result.Lines | Out-Host
            throw 'The solver still changes already-locked packages; not installing. Review the diff above.'
        }
    }
    Write-Host 'Dry run: no already-locked package changes.'
    if ($DryRun) { exit 0 }

    $Backup = Join-Path $Root 'datasets\gstreamer_backup'
    if (Test-Path (Join-Path $Backup 'pixi.lock')) {
        Write-Host "Keeping the existing backup in $Backup (the files from before the first install)"
    } else {
        New-Item -ItemType Directory -Force -Path $Backup | Out-Null
        Copy-Item (Join-Path $Bgs 'pixi.toml'), (Join-Path $Bgs 'pixi.lock') $Backup
        Write-Host "Previous pixi.toml and pixi.lock saved to $Backup"
    }
    Copy-Item (Join-Path $Work 'pixi.toml'), (Join-Path $Work 'pixi.lock') $Bgs -Force
    Push-Location $Bgs
    try { & pixi install --locked; if ($LASTEXITCODE -ne 0) { throw 'pixi install failed' } }
    finally { Pop-Location }
}
finally {
    Remove-Item -Recurse -Force $Work -ErrorAction SilentlyContinue
}

if (-not (Test-Backend)) { throw 'GStreamer installed but the backend check failed; see docs\gstreamer_setup.md.' }
Write-Host 'GStreamer backend is available.'

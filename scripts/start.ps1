<#
.SYNOPSIS
    Starts the OCI Always Free A1 Claimer (dry-run by default; pass -Live for real attempts).
#>
param(
    [switch]$Live,
    [switch]$Once,
    [switch]$Yes
)

$ErrorActionPreference = "Stop"

$ProjectRoot = Split-Path -Parent $PSScriptRoot
Set-Location $ProjectRoot

$VenvPython = Join-Path $ProjectRoot ".venv\Scripts\python.exe"
if (-not (Test-Path $VenvPython)) {
    Write-Error "Virtual environment not found. Run .\scripts\setup.ps1 first."
    exit 1
}

$ArgsList = @("main.py")
if ($Live) {
    $ArgsList += "--live"
    if ($Yes) {
        $ArgsList += "--yes"
    }
    Write-Host "Starting OCI A1 Free Claimer in LIVE mode..." -ForegroundColor Green
} else {
    $ArgsList += "--dry-run"
    Write-Host "Starting OCI A1 Free Claimer in DRY-RUN mode (pass -Live for real launches)..." -ForegroundColor Yellow
}

if ($Once) {
    $ArgsList += "--once"
}

Write-Host "Press Ctrl+C at any time to stop safely.`n" -ForegroundColor Cyan
& $VenvPython @ArgsList
exit $LASTEXITCODE

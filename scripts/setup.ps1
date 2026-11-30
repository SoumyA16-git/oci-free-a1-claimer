<#
.SYNOPSIS
    Sets up the OCI Always Free A1 Claimer environment on Windows 11.
#>

$ErrorActionPreference = "Stop"

$ProjectRoot = Split-Path -Parent $PSScriptRoot
Set-Location $ProjectRoot

Write-Host "=== OCI Always Free A1 Claimer Setup ===" -ForegroundColor Cyan

# 1. Check Python installation
$PythonCmd = $null
if (Get-Command python -ErrorAction SilentlyContinue) {
    $PythonCmd = "python"
} elseif (Get-Command py -ErrorAction SilentlyContinue) {
    $PythonCmd = "py -3"
} else {
    Write-Error "Python 3.11+ was not found in PATH. Install Python 3.11+ from https://www.python.org/downloads/ and re-run this script."
    exit 1
}

$VersionOutput = & $PythonCmd.Split()[0] ($PythonCmd.Split() | Select-Object -Skip 1) -c "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}')"
Write-Host "Detected Python $VersionOutput" -ForegroundColor Green

$VersionParts = $VersionOutput.Split(".")
if ([int]$VersionParts[0] -lt 3 -or ([int]$VersionParts[0] -eq 3 -and [int]$VersionParts[1] -lt 11)) {
    Write-Error "Python 3.11 or newer is required (found $VersionOutput)."
    exit 1
}

# 2. Create virtual environment
$VenvPath = Join-Path $ProjectRoot ".venv"
$VenvPython = Join-Path $VenvPath "Scripts\python.exe"
if (-not (Test-Path $VenvPython)) {
    Write-Host "Creating virtual environment in .venv..." -ForegroundColor Yellow
    & $PythonCmd.Split()[0] ($PythonCmd.Split() | Select-Object -Skip 1) -m venv $VenvPath
} else {
    Write-Host "Virtual environment already exists at .venv" -ForegroundColor Green
}

# 3. Install requirements
Write-Host "Installing dependencies from requirements.txt..." -ForegroundColor Yellow
& $VenvPython -m pip install --upgrade pip
& $VenvPython -m pip install -r (Join-Path $ProjectRoot "requirements.txt")

# 4. Create config.yaml from example if missing
$ConfigFile = Join-Path $ProjectRoot "config.yaml"
$ConfigExample = Join-Path $ProjectRoot "config.example.yaml"
if (-not (Test-Path $ConfigFile)) {
    Copy-Item $ConfigExample $ConfigFile
    Write-Host "Created config.yaml from config.example.yaml" -ForegroundColor Green
} else {
    Write-Host "config.yaml already exists (preserved)." -ForegroundColor Green
}

# 5. Create .env from example if missing
$EnvFile = Join-Path $ProjectRoot ".env"
$EnvExample = Join-Path $ProjectRoot ".env.example"
if (-not (Test-Path $EnvFile)) {
    Copy-Item $EnvExample $EnvFile
    Write-Host "Created .env from .env.example" -ForegroundColor Green
} else {
    Write-Host ".env already exists (preserved)." -ForegroundColor Green
}

# Ensure runtime directories exist
New-Item -ItemType Directory -Force -Path (Join-Path $ProjectRoot "state") | Out-Null
New-Item -ItemType Directory -Force -Path (Join-Path $ProjectRoot "logs") | Out-Null

# 6. Display remaining configuration steps
Write-Host "`n=== Remaining Configuration Steps ===" -ForegroundColor Cyan
Write-Host "1. Ensure your OCI API Signing Key and config exist at: $env:USERPROFILE\.oci\config"
Write-Host "2. Edit .env and add TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID."
Write-Host "3. Test Telegram:   .\.venv\Scripts\python.exe main.py --test-telegram"
Write-Host "4. Discover OCI:    .\.venv\Scripts\python.exe main.py --discover"
Write-Host "5. Check config:    .\.venv\Scripts\python.exe main.py --check-config"
Write-Host "6. Dry run:         .\scripts\start.ps1"
Write-Host "7. Live run:        .\scripts\start.ps1 -Live"

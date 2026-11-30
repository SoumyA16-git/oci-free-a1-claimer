<#
.SYNOPSIS
    Safely stops a running OCI Always Free A1 Claimer process.
#>

$ErrorActionPreference = "Stop"

$ProjectRoot = Split-Path -Parent $PSScriptRoot
$LockFile = Join-Path $ProjectRoot "state\claimer.lock"

$StoppedAny = $false

if (Test-Path $LockFile) {
    try {
        $LockContent = Get-Content $LockFile -Raw | ConvertFrom-Json
        if ($LockContent.pid) {
            $Proc = Get-Process -Id $LockContent.pid -ErrorAction SilentlyContinue
            if ($Proc) {
                Write-Host "Stopping OCI Claimer process (PID $($Proc.Id))..." -ForegroundColor Yellow
                Stop-Process -Id $Proc.Id -Force
                $StoppedAny = $true
            }
        }
    } catch {
        # Fall back to command line inspection below
    }
}

if (-not $StoppedAny) {
    $Procs = Get-CimInstance Win32_Process -Filter "Name = 'python.exe'" |
        Where-Object { $_.CommandLine -like "*main.py*" -and $_.CommandLine -like "*Oracle Free VPS*" -or ($_.CommandLine -match "main\.py\s+--(?:live|dry-run)") }
    foreach ($P in $Procs) {
        Write-Host "Stopping OCI Claimer process (PID $($P.ProcessId))..." -ForegroundColor Yellow
        Stop-Process -Id $P.ProcessId -Force
        $StoppedAny = $true
    }
}

if ($StoppedAny) {
    Write-Host "OCI Claimer stopped safely." -ForegroundColor Green
} else {
    Write-Host "No running OCI Claimer process found." -ForegroundColor Cyan
}

<#
.SYNOPSIS
    Registers an optional Windows Task Scheduler job to run the claimer at user logon.
    Requires explicit execution by the user; no Administrator privileges required.
#>

$ErrorActionPreference = "Stop"

$ProjectRoot = Split-Path -Parent $PSScriptRoot
$VenvPython = Join-Path $ProjectRoot ".venv\Scripts\python.exe"
$TaskName = "OCI-Free-A1-Claimer"

if (-not (Test-Path $VenvPython)) {
    Write-Error "Virtual environment not found. Run .\scripts\setup.ps1 first."
    exit 1
}

$Action = New-ScheduledTaskAction `
    -Execute $VenvPython `
    -Argument "main.py --live --yes" `
    -WorkingDirectory $ProjectRoot

$Trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME

$Settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit (New-TimeSpan -Days 0) `
    -RestartCount 3 `
    -RestartInterval (New-TimeSpan -Minutes 2)

Register-ScheduledTask `
    -TaskName $TaskName `
    -Action $Action `
    -Trigger $Trigger `
    -Settings $Settings `
    -Description "Automatically claims an Oracle Cloud Always Free Ampere A1 VM at logon." `
    -Force | Out-Null

Write-Host "Scheduled Task '$TaskName' registered to run at logon for $env:USERNAME." -ForegroundColor Green
Write-Host "To remove it later, run: .\scripts\uninstall-task.ps1" -ForegroundColor Cyan

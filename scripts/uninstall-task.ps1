<#
.SYNOPSIS
    Unregisters the optional Windows Task Scheduler job for the OCI Always Free A1 Claimer.
#>

$ErrorActionPreference = "Stop"

$TaskName = "OCI-Free-A1-Claimer"
$Existing = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue

if ($null -eq $Existing) {
    Write-Host "Scheduled Task '$TaskName' is not currently registered." -ForegroundColor Cyan
    exit 0
}

Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
Write-Host "Scheduled Task '$TaskName' removed." -ForegroundColor Green

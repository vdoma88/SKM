<#
.SYNOPSIS
Registers or unregisters a daily Windows Task Scheduler job for SKM cnc73.ru catalog sync.

.EXAMPLE
.\scripts\setup_cnc73_schedule.ps1 -Register -Time "04:00" -Quick
.\scripts\setup_cnc73_schedule.ps1 -Register -Time "04:00"
.\scripts\setup_cnc73_schedule.ps1 -Unregister
#>
[CmdletBinding()]
param(
    [switch]$Register,
    [switch]$Unregister,
    [string]$Time = "04:00",
    [switch]$Quick,
    [string]$TaskName = "SKM-CNC73-Catalog-Sync"
)

$ErrorActionPreference = "Stop"

$RepoRoot = Split-Path -Parent $PSScriptRoot
$SyncScript = Join-Path $RepoRoot "scripts\sync_cnc73.py"
$VenvPython = Join-Path $RepoRoot ".venv\Scripts\python.exe"
$PythonExe = if (Test-Path $VenvPython) { $VenvPython } else { "python.exe" }

if ($Unregister) {
    $existing = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    if ($existing) {
        Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
        Write-Host "Unregistered scheduled task '$TaskName'."
    }
    else {
        Write-Host "Scheduled task '$TaskName' is not registered."
    }
    exit 0
}

if (-not $Register) {
    Write-Host "Usage:"
    Write-Host "  .\scripts\setup_cnc73_schedule.ps1 -Register [-Time '04:00'] [-Quick]"
    Write-Host "  .\scripts\setup_cnc73_schedule.ps1 -Unregister"
    exit 0
}

if (-not (Test-Path $SyncScript)) {
    throw "Sync script not found: $SyncScript"
}

$parsedTime = [datetime]::ParseExact($Time, "HH:mm", [System.Globalization.CultureInfo]::InvariantCulture)
$SyncArgs = if ($Quick) {
    "`"$SyncScript`" --quick --workers 8"
}
else {
    "`"$SyncScript`" --categories all --workers 8"
}

$Action = New-ScheduledTaskAction -Execute $PythonExe -Argument $SyncArgs -WorkingDirectory $RepoRoot
$Trigger = New-ScheduledTaskTrigger -Daily -At $parsedTime.ToString("HH:mm")
$Settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable

Register-ScheduledTask `
    -TaskName $TaskName `
    -Action $Action `
    -Trigger $Trigger `
    -Settings $Settings `
    -Description "Daily SKM cnc73.ru metalworking tooling catalog synchronization" `
    -Force | Out-Null

Write-Host "Registered scheduled task '$TaskName' daily at $($parsedTime.ToString('HH:mm')) using: $PythonExe $SyncArgs"

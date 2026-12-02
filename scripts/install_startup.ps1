<#
.SYNOPSIS
    Installs Auto Game-Mode Profile Switcher to start silently on Windows logon via Task Scheduler.
.EXAMPLE
    .\scripts\install_startup.ps1
    .\scripts\install_startup.ps1 -ConfigPath "$env:LOCALAPPDATA\AutoGameMode\config.json" -UseTray
#>
[CmdletBinding()]
param(
    [string]$TaskName = "AutoGameModeSwitcher",
    [string]$ConfigPath = "",
    [switch]$UseTray = $true,
    [string]$PythonExe = ""
)

$ErrorActionPreference = "Stop"

if (-not $PythonExe) {
    $pythonw = Get-Command pythonw.exe -ErrorAction SilentlyContinue
    if ($pythonw) {
        $PythonExe = $pythonw.Source
    } else {
        $python = Get-Command python.exe -ErrorAction SilentlyContinue
        if (-not $python) {
            throw "Could not find pythonw.exe or python.exe on PATH. Pass -PythonExe explicitly."
        }
        $PythonExe = $python.Source
    }
}

$argList = @("-m", "game_mode", "run")
if ($UseTray) {
    $argList += "--tray"
}
if ($ConfigPath) {
    $argList += @("--config", "`"$ConfigPath`"")
}
$arguments = $argList -join " "

$action = New-ScheduledTaskAction -Execute $PythonExe -Argument $arguments
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit (New-TimeSpan -Seconds 0) `
    -RestartCount 3 `
    -RestartInterval (New-TimeSpan -Minutes 1)

Register-ScheduledTask `
    -TaskName $TaskName `
    -Action $action `
    -Trigger $trigger `
    -Settings $settings `
    -Description "Watches for configured games, switches Windows to High Performance + Focus Assist, closes heavy apps, and reverts on exit." `
    -Force | Out-Null

Write-Host "Installed scheduled task '$TaskName' ($PythonExe $arguments)." -ForegroundColor Green
Write-Host "Start it immediately with: Start-ScheduledTask -TaskName '$TaskName'"

<#
.SYNOPSIS
    Installs Auto Game-Mode Profile Switcher to start silently on Windows logon via Task Scheduler.
.EXAMPLE
    .\scripts\install_startup.ps1
    .\scripts\install_startup.ps1 -ConfigPath "$env:LOCALAPPDATA\AutoGameMode\config.json" -UseTray
#>
[CmdletBinding()]
param(
    [ValidatePattern('^[A-Za-z0-9_.-]+$')]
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

if ($PythonExe -match '["`\r\n]') {
    throw "PythonExe contains disallowed characters."
}
$resolvedPython = (Resolve-Path -LiteralPath $PythonExe).Path
if (-not (Test-Path -LiteralPath $resolvedPython -PathType Leaf) -or ($resolvedPython -notmatch '\.exe$')) {
    throw "PythonExe must point to an existing .exe file: $resolvedPython"
}

$argList = @("-m", "game_mode", "run")
if ($UseTray) {
    $argList += "--tray"
}
if ($ConfigPath) {
    if ($ConfigPath -match '["`\r\n]') {
        throw "ConfigPath contains disallowed characters."
    }
    $resolvedConfig = [System.IO.Path]::GetFullPath($ConfigPath)
    if ($resolvedConfig -match '["`\r\n]') {
        throw "Resolved ConfigPath contains disallowed characters."
    }
    $argList += @("--config", "`"$resolvedConfig`"")
}
$arguments = $argList -join " "

$action = New-ScheduledTaskAction -Execute $resolvedPython -Argument $arguments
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

Write-Host "Installed scheduled task '$TaskName' ($resolvedPython $arguments)." -ForegroundColor Green
Write-Host "Start it immediately with: Start-ScheduledTask -TaskName '$TaskName'"

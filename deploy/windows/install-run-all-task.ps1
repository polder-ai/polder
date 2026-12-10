# Polder - scheduled task that starts `tools\run-all.py --prod` after every (Windows Update) reboot.
#
# THIS SCRIPT NEVER RUNS BY ITSELF. Run it once from a PowerShell started as ADMINISTRATOR
# (needed for at-startup tasks), from the repository root:
#
#   powershell -ExecutionPolicy Bypass -File deploy\windows\install-run-all-task.ps1
#   powershell -ExecutionPolicy Bypass -File deploy\windows\install-run-all-task.ps1 -Profile <id>
#   powershell -ExecutionPolicy Bypass -File deploy\windows\install-run-all-task.ps1 -SetActiveHours
#   powershell -ExecutionPolicy Bypass -File deploy\windows\install-run-all-task.ps1 -DisableFastStartup
#
# Prerequisites: `uv sync --all-packages` and `pnpm install` at the repository root, so the
# workspace interpreter (.venv\Scripts\python.exe) exists and uv and pnpm are on the user's PATH
# (or set POLDER_UV_BIN). See docs\operations\run-all.md.
#
# The task:
#   - starts when Windows boots, also without a signed-in user ("run whether user is logged on
#     or not"; asks once for your Windows password, which Windows itself stores - it is not in
#     this script);
#   - runs as the current user without administrator rights (RunLevel Limited);
#   - waits 60 s after boot so network and drives are ready;
#   - restarts itself 3 times (after 1 min) when run-all.py fails;
#   - watchdog: every -WatchdogMinutes (default 5) "start if it is not running". A second
#     instance is ignored (MultipleInstances IgnoreNew), so this is harmless; when run-all stops
#     unexpectedly the platform is back within minutes. For maintenance disable the task first
#     (Disable-ScheduledTask), or the watchdog starts run-all again (see the end of this script);
#   - writes its own daily log to %LOCALAPPDATA%\Polder\logs\run-all-YYYY-MM-DD.log (--log-dir;
#     ISO timestamp per line, retention from the `logging:` block in tools\run-all.yaml).
#     run-all-boot.log only catches errors from before that log exists (for example a Python
#     that does not start).
#
# Machine profile: with -Profile the script also sets POLDER_PROFILE=<Profile> as a machine
# environment variable, so every process on this machine (services, CLIs, other scheduled tasks)
# uses the same profile. When a different value is already set, the script stops with an error
# unless -ForceProfile; -SkipMachineProfile leaves it alone. Without -Profile, run-all uses the
# machine's POLDER_PROFILE if one is set, otherwise the base configuration.
# Undo:  [Environment]::SetEnvironmentVariable('POLDER_PROFILE', $null, 'Machine')
#
# Ollama runs under run-all (service `ollama` in tools\run-all.yaml). The Ollama tray app only
# starts at sign-in and therefore does not belong in `shell:startup`; this script warns when the
# shortcut is still there, but never removes it.
#
# Task history: the script turns on the Microsoft-Windows-TaskScheduler/Operational event log
# (off by default), so a started, stopped or terminated task can be traced (Event Viewer >
# Applications and Services Logs > Microsoft > Windows > TaskScheduler). -SkipTaskHistory leaves
# the log alone.
#
# Secrets (for example POLDER_FILESYSTEM_API_KEY or POLDER_KEYCLOAK_CLIENT_SECRET) belong in
# user or system environment variables, or in the gitignored .env at the repository root that
# run-all loads. This script passes none.

param(
    [string]$RepoRoot  = '',
    [string]$Python    = '',
    # Machine profile id (profiles\<id>.yaml); empty = no --profile, leave POLDER_PROFILE alone.
    [string]$Profile   = '',
    [string]$TaskName  = 'Polder-RunAll',
    [int]$DelaySeconds = 60,
    # Add --skip-build: skips `pnpm build` on every boot (the build output stays in place).
    [switch]$SkipBuild,
    # Set the Windows Update "active hours" so updates do not restart the machine mid-day.
    [int]$ActiveHoursStart = 7,
    [int]$ActiveHoursEnd   = 23,
    [switch]$SetActiveHours,
    # Only register the stop helper task (leaves a running Polder-RunAll alone).
    [switch]$OnlyStopTask,
    # Turn Windows Fast Startup off with `powercfg /h off`. Fast Startup turns "shut down" into a
    # hibernate of the kernel: the machine was never really off, which can leave services and the
    # network in an odd state after a restart. NOTE: `powercfg /h off` disables hibernate
    # completely and removes hiberfil.sys.
    [switch]$DisableFastStartup,
    # Overwrite a different machine-level POLDER_PROFILE instead of stopping.
    [switch]$ForceProfile,
    # Do not set POLDER_PROFILE at machine level.
    [switch]$SkipMachineProfile,
    # Watchdog interval in minutes: start run-all again when it is not running. 0 = off.
    [int]$WatchdogMinutes = 5,
    # Leave the TaskScheduler event log (task history) alone.
    [switch]$SkipTaskHistory
)

# Not a param() default: Windows PowerShell 5.1 can leave $PSScriptRoot empty there.
if (-not $RepoRoot) {
    $here = if ($PSScriptRoot) { $PSScriptRoot } else { Split-Path -Parent $MyInvocation.MyCommand.Definition }
    $RepoRoot = (Resolve-Path (Join-Path $here '..\..')).Path
}
if (-not $Python) { $Python = Join-Path $RepoRoot '.venv\Scripts\python.exe' }

$ErrorActionPreference = 'Stop'

# --- Preflight --------------------------------------------------------------
$isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()
           ).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $isAdmin) { throw 'Run this script from a PowerShell started as administrator.' }

$RunAll = Join-Path $RepoRoot 'tools\run-all.py'
if (-not (Test-Path $RunAll)) { throw "run-all.py not found: $RunAll" }
if (-not (Test-Path $Python)) {
    throw "Python not found: $Python (run 'uv sync --all-packages' at the repository root, or pass -Python <path>)"
}

$ProfileFile = Join-Path $RepoRoot "profiles\$Profile.yaml"
$setMachineProfile = $Profile -and -not $SkipMachineProfile -and -not $OnlyStopTask
if ($Profile -and -not $OnlyStopTask -and -not (Test-Path $ProfileFile)) {
    throw "Profile '$Profile' does not exist: $ProfileFile not found (typo in -Profile?)."
}
$currentMachineProfile = [Environment]::GetEnvironmentVariable('POLDER_PROFILE', 'Machine')
if ($setMachineProfile -and $currentMachineProfile -and $currentMachineProfile -ne $Profile -and -not $ForceProfile) {
    throw ("POLDER_PROFILE is already set to '$currentMachineProfile' at machine level, not '$Profile'. " +
           'Check that this is the right machine; use -ForceProfile to overwrite it or ' +
           '-SkipMachineProfile to leave it.')
}

# Other Polder tasks (for example a separately installed inference server) bind the same ports
# as run-all; two of them would fight over each port.
$others = @(Get-ScheduledTask -TaskName 'Polder-*' -ErrorAction SilentlyContinue |
    Where-Object { $_.TaskName -notin @($TaskName, "$TaskName-Stop") })
if ($others.Count -gt 0) {
    Write-Warning ("Other Polder tasks found ($($others.TaskName -join ', ')). They may start services on the " +
                   'same ports as run-all; remove them first with Unregister-ScheduledTask to avoid port conflicts.')
}

$LogDir = Join-Path $env:LOCALAPPDATA 'Polder\logs'
if (-not (Test-Path $LogDir)) { New-Item -ItemType Directory -Path $LogDir | Out-Null }
# Only stderr from before run-all's own log files exist (a crash at start-up).
$BootLog = Join-Path $LogDir 'run-all-boot.log'

# The Ollama tray app starts at sign-in (shell:startup), not at boot. When it runs next to the
# `ollama` service of run-all, one gives way to the other (skip_if_listening) and restarting
# Ollama depends on a sign-in again. Only warn; never remove it.
$ollamaLinks = @(
    (Join-Path ([Environment]::GetFolderPath('Startup')) 'Ollama.lnk'),
    (Join-Path ([Environment]::GetFolderPath('CommonStartup')) 'Ollama.lnk')
) | Where-Object { Test-Path $_ }
foreach ($link in $ollamaLinks) {
    Write-Warning ("Ollama shortcut found in Startup: $link. Remove the shortcut " +
                   '(and quit the tray app): run-all starts Ollama itself, also without a sign-in.')
}

# --- Task -------------------------------------------------------------------
$runArgs = 'tools\run-all.py --prod'
if ($Profile) { $runArgs += " --profile $Profile" }
$runArgs += " --log-dir `"$LogDir`""
if ($SkipBuild) { $runArgs += ' --skip-build' }

# cmd /c strips the outer quotes; this keeps paths with spaces intact. stdout goes to NUL because
# run-all writes its own daily log (--log-dir); stderr only carries crashes from before that log exists.
$cmdLine = "/c `"`"$Python`" $runArgs > NUL 2>> `"$BootLog`"`""
$action  = New-ScheduledTaskAction -Execute 'cmd.exe' -Argument $cmdLine -WorkingDirectory $RepoRoot

$trigger = New-ScheduledTaskTrigger -AtStartup
$trigger.Delay = "PT${DelaySeconds}S"
$triggers = @($trigger)

if ($WatchdogMinutes -lt 0) { throw '-WatchdogMinutes must be 0 (off) or greater.' }
if ($WatchdogMinutes -gt 0) {
    # A repeating one-shot trigger without -RepetitionDuration repeats indefinitely (Windows 10+).
    # MultipleInstances IgnoreNew (below) makes every tick a no-op while run-all is running.
    $watchdog = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) `
        -RepetitionInterval (New-TimeSpan -Minutes $WatchdogMinutes)
    $triggers += $watchdog
}

$settings = New-ScheduledTaskSettingsSet `
    -RestartCount 3 `
    -RestartInterval (New-TimeSpan -Minutes 1) `
    -StartWhenAvailable `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -DontStopOnIdleEnd `
    -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit ([TimeSpan]::Zero)   # 0 = unlimited

$cred = Get-Credential -UserName "$env:USERDOMAIN\$env:USERNAME" -Message 'Windows password for the task (stored by Windows)'

if (-not $OnlyStopTask) {
    Register-ScheduledTask `
        -TaskName    $TaskName `
        -Action      $action `
        -Trigger     $triggers `
        -Settings    $settings `
        -User        $cred.UserName `
        -Password    $cred.GetNetworkCredential().Password `
        -RunLevel    Limited `
        -Description "Polder: $runArgs at startup" `
        -Force | Out-Null
    Write-Host "Task '$TaskName' registered. Log: $LogDir\run-all-YYYY-MM-DD.log (start-up errors: $BootLog)"
    if ($WatchdogMinutes -gt 0) {
        $rep = (Get-ScheduledTask -TaskName $TaskName).Triggers |
            Where-Object { $_.Repetition.Interval } | Select-Object -First 1
        $duration = if ($rep.Repetition.Duration) { $rep.Repetition.Duration } else { 'indefinitely' }
        Write-Host "Watchdog active: every $WatchdogMinutes min (interval $($rep.Repetition.Interval), duration $duration)."
    } else {
        Write-Host 'Watchdog off (-WatchdogMinutes 0): after an unexpected stop, run-all only starts again at the next boot.'
    }
}

# --- Stop helper task ---------------------------------------------------------
# Ctrl+C to run-all only works from the same session (0) as the task above. This on-demand task
# (no trigger) runs stop-run-all.ps1 as the same user in that session.
$StopScript = Join-Path $RepoRoot 'deploy\windows\stop-run-all.ps1'
if (-not (Test-Path $StopScript)) { throw "stop-run-all.ps1 not found: $StopScript" }
$stopAction = New-ScheduledTaskAction -Execute 'powershell.exe' `
    -Argument "-NoProfile -ExecutionPolicy Bypass -File `"$StopScript`" -Direct" -WorkingDirectory $RepoRoot
$stopSettings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 10)
Register-ScheduledTask `
    -TaskName    "$TaskName-Stop" `
    -Action      $stopAction `
    -Settings    $stopSettings `
    -User        $cred.UserName `
    -Password    $cred.GetNetworkCredential().Password `
    -RunLevel    Limited `
    -Description 'Polder: clean Ctrl+C to run-all.py (see deploy\windows\stop-run-all.ps1)' `
    -Force | Out-Null
Write-Host "Task '$TaskName-Stop' registered (on demand)."

# --- Persist the machine profile ----------------------------------------------
if ($setMachineProfile) {
    if ($currentMachineProfile -eq $Profile) {
        Write-Host "POLDER_PROFILE=$Profile was already set at machine level."
    } else {
        [Environment]::SetEnvironmentVariable('POLDER_PROFILE', $Profile, 'Machine')
        Write-Host "POLDER_PROFILE=$Profile set at machine level (was: '$currentMachineProfile')."
        Write-Host '  New PowerShell windows and the scheduled task see the value after the task restarts'
        Write-Host "  (deploy\windows\stop-run-all.ps1, then Start-ScheduledTask -TaskName $TaskName);"
        Write-Host '  shells that are already open (including this one) do not: open a new one.'
    }
} elseif ($SkipMachineProfile) {
    Write-Host 'POLDER_PROFILE not set at machine level (-SkipMachineProfile).'
}

# --- Task history --------------------------------------------------------------
if (-not $SkipTaskHistory) {
    & wevtutil.exe sl Microsoft-Windows-TaskScheduler/Operational /e:true
    if ($LASTEXITCODE -ne 0) {
        Write-Warning "Turning on task history failed (wevtutil exit code $LASTEXITCODE)."
    } else {
        Write-Host 'Task history on (event log Microsoft-Windows-TaskScheduler/Operational).'
    }
}

# --- Optional: active hours -----------------------------------------------------
if ($SetActiveHours) {
    if (($ActiveHoursEnd - $ActiveHoursStart) -gt 18 -or $ActiveHoursEnd -le $ActiveHoursStart) {
        throw 'Active hours: the end must be after the start and the range may be at most 18 hours.'
    }
    $key = 'HKLM:\SOFTWARE\Policies\Microsoft\Windows\WindowsUpdate'
    if (-not (Test-Path $key)) { New-Item -Path $key -Force | Out-Null }
    Set-ItemProperty -Path $key -Name SetActiveHours   -Type DWord -Value 1
    Set-ItemProperty -Path $key -Name ActiveHoursStart -Type DWord -Value $ActiveHoursStart
    Set-ItemProperty -Path $key -Name ActiveHoursEnd   -Type DWord -Value $ActiveHoursEnd
    Write-Host "Active hours set: ${ActiveHoursStart}:00 - ${ActiveHoursEnd}:00 (no automatic restart in this window)."
}

# --- Optional: Fast Startup off ---------------------------------------------------
if ($DisableFastStartup) {
    & powercfg.exe /h off
    if ($LASTEXITCODE -ne 0) { throw "powercfg /h off failed (exit code $LASTEXITCODE)." }
    Write-Host 'Fast Startup turned off (powercfg /h off). This also disables hibernate.'
    Write-Host 'Undo:  powercfg /h on'
}

Write-Host ''
Write-Host 'Start now (without a reboot):       Start-ScheduledTask -TaskName' $TaskName
Write-Host 'Status:                             Get-ScheduledTaskInfo -TaskName' $TaskName
Write-Host 'Follow the log (newest daily file):'
Write-Host "  Get-ChildItem '$LogDir\run-all-20*.log' | Sort-Object LastWriteTime | Select-Object -Last 1 | Get-Content -Wait -Tail 50"
Write-Host 'Stop cleanly:                       powershell -ExecutionPolicy Bypass -File deploy\windows\stop-run-all.ps1'
Write-Host '  (not Stop-ScheduledTask: that is a hard kill without a clean shutdown)'
if ($WatchdogMinutes -gt 0) {
    Write-Host "Maintenance (watchdog off):         Disable-ScheduledTask -TaskName $TaskName  ...  Enable-ScheduledTask -TaskName $TaskName"
}
Write-Host 'Remove:                             Unregister-ScheduledTask -TaskName' $TaskName '-Confirm:$false'

@echo off
rem Polder for Windows (installed bundle): double-click this file to start Polder and open it in
rem your browser. Polder keeps running in the background after this window closes.
rem From a terminal in this folder: `.\Polder.cmd stop`, `.\Polder.cmd status`, `.\Polder.cmd doctor`,
rem `.\Polder.cmd diagnostics` (the redacted report for a bug report), `.\Polder.cmd shortcut` (add
rem Polder to your Start menu; `--remove` takes it out again).
rem `.\Polder.cmd tray` shows Polder's status icon in the taskbar's notification area.
rem Runs the Python that comes with Polder; nothing is downloaded or installed from here.
setlocal
cd /d "%~dp0"
set "POLDER_ROOT=%~dp0"
if "%POLDER_ROOT:~-1%"=="\" set "POLDER_ROOT=%POLDER_ROOT:~0,-1%"
set "POLDER_PYTHON=%POLDER_ROOT%\runtime\python\python.exe"
if not exist "%POLDER_PYTHON%" (
  echo Polder is incomplete: "%POLDER_PYTHON%" is missing. Install Polder again.
  pause
  exit /b 1
)
rem Without a command (a double-click, or only options such as --no-browser): start.
set "POLDER_COMMAND=start"
for %%c in (start stop status index logs doctor diagnostics backup tray shortcut) do if /i "%~1"=="%%c" set "POLDER_COMMAND="
rem -I: the launcher ignores PYTHON* variables, the user's site-packages, and this folder
rem on sys.path; it starts run-all with -E -s and every service with -I, for the same reason.
if defined POLDER_COMMAND (
  "%POLDER_PYTHON%" -I -m polder_launcher.cli start %*
) else (
  "%POLDER_PYTHON%" -I -m polder_launcher.cli %*
)
set "POLDER_EXIT=%errorlevel%"
rem Keep the window open only after a failed start: a double-click window closes at once, so the
rem message would be lost. stop, status, doctor, diagnostics, logs, index, and shortcut run from
rem a terminal, which keeps their output; `status` also exits non-zero when Polder simply is not
rem running.
if not "%POLDER_EXIT%"=="0" if defined POLDER_COMMAND pause
exit /b %POLDER_EXIT%

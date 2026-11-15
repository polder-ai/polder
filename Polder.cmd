@echo off
rem Polder for Windows: double-click this file to start Polder and open it in your browser.
rem Polder keeps running in the background after this window closes.
rem Stop Polder with `uv run polder stop` in this folder.
setlocal
cd /d "%~dp0"
rem Never download anything from here: no Python, no packages (setup does that).
set "UV_PYTHON_DOWNLOADS=never"
where uv >nul 2>nul
if errorlevel 1 (
  if exist "%USERPROFILE%\.local\bin\uv.exe" (
    set "PATH=%USERPROFILE%\.local\bin;%PATH%"
  ) else (
    echo uv was not found. Install it from https://docs.astral.sh/uv/ and run the setup first:
    echo   py -3 tools\setup.py --profile auto
    pause
    exit /b 1
  )
)
uv run --no-sync --offline polder start %*
if errorlevel 1 pause
exit /b %errorlevel%

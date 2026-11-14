# Polder for Windows PowerShell: start Polder and open it in your browser.
#   .\polder.ps1            (or right-click > Run with PowerShell)
#   .\polder.ps1 stop       (any `polder` command works)
# When Windows refuses to run it because it came from the internet, allow it once with
#   Unblock-File .\polder.ps1
# or for this PowerShell window only with
#   Set-ExecutionPolicy -Scope Process RemoteSigned
# Polder keeps running in the background after this window closes.
$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot
# Never download anything from here: no Python, no packages (setup does that).
$env:UV_PYTHON_DOWNLOADS = 'never'

$uv = (Get-Command uv -ErrorAction SilentlyContinue).Source
if (-not $uv) {
    $candidate = Join-Path $env:USERPROFILE '.local\bin\uv.exe'
    if (Test-Path $candidate) { $uv = $candidate }
}
if (-not $uv) {
    Write-Host 'uv was not found. Install it from https://docs.astral.sh/uv/ and run the setup first:'
    Write-Host '  py -3 tools\setup.py --profile auto'
    Read-Host 'Press Enter to close this window'
    exit 1
}

$command = if ($args.Count -gt 0) { $args } else { @('start') }
& $uv run --no-sync --offline polder @command
$status = $LASTEXITCODE
if ($status -ne 0) { Read-Host 'Press Enter to close this window' | Out-Null }
exit $status

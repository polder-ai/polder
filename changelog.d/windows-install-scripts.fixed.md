- `deploy\windows\install-as-task.ps1` and `install-run-all-task.ps1` no longer fail in Windows
  PowerShell 5.1 with "Cannot bind argument to parameter 'Path'" when started with
  `powershell -File`. The closing hints of `install-as-task.ps1` now name the tier and port that
  it installed.

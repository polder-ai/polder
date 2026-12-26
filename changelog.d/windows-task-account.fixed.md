- `deploy/windows/install-as-task.ps1` can now register its start-at-boot tasks for a `-User`
  other than the account that runs it. It asks for that password on each run (Windows does not
  store it, so keep it) and gives the account the right "Log on as a batch job" (#521).

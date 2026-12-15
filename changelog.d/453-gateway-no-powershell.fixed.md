- On Windows, the gateway no longer starts a hidden PowerShell, which antivirus software flagged.
  The first start (no admin token file yet) and the check of the data folder read permissions
  with `icacls`, and the built-in Administrator account is recognized without PowerShell. A
  start that finds an existing admin token file, which is every start after the first, checks
  that file's owner and permissions with Polder's own Python (`python -m polder_sdk.winacl`),
  which `polder start` passes to the gateway as `POLDER_PYTHON`. A gateway started without it
  keeps the admin token in memory for that run, with a warning.

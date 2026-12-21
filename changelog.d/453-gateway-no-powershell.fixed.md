- On Windows, the gateway no longer starts a hidden PowerShell, `whoami`, or `icacls`, which
  antivirus software flagged: it starts only Polder's own Python (`python -m polder_sdk.winacl`,
  which `polder start` passes to the gateway as `POLDER_PYTHON`), once per check. That Python
  reads your account and its Administrators membership from the process, writes the admin token
  file, private to you from the moment it exists, checks the owner and permissions of an existing
  one, creates a new data folder private to you from the moment it exists, and checks an existing
  one, all through the Windows API. A token file that an elevated run wrote (owned by the
  Administrators group) is still accepted when Polder later runs without elevation. The data
  folder check now also warns (`SECURITY:`) when the folder, or a junction in its place, belongs
  to another account. A gateway started without `POLDER_PYTHON` (such as
  `pnpm --filter @polder-ai/api dev`) keeps the admin token in memory for that run, and does not
  open the threads database in a new folder it cannot make private unless you set
  `persistence.allowUnlimitedDataFolder: true`; see `docs/operations/settings.md`. (#453)

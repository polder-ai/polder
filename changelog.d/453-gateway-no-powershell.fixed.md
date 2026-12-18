- On Windows, the gateway no longer starts a hidden PowerShell, which antivirus software flagged.
  Polder's own Python (`python -m polder_sdk.winacl`, which `polder start` passes to the gateway
  as `POLDER_PYTHON`) now writes the admin token file, private to you from the moment it exists,
  and checks the owner and permissions of an existing one through the Windows API. The data
  folder is checked with `icacls`. A token file that an elevated run wrote (owned by the
  Administrators group) is still accepted when Polder later runs without elevation. A gateway
  started without `POLDER_PYTHON` keeps the admin token in memory for that run, with a warning
  that says why.

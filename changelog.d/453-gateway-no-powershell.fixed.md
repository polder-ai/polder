- On Windows, the first start of the gateway (no admin token file yet) and its check of the data
  folder no longer start a hidden PowerShell: they read permissions with `icacls` instead, and the
  built-in Administrator account is recognized without PowerShell too. Antivirus software flagged
  the hidden PowerShell. A start that finds an existing admin token file, which is every start
  after the first, still runs one hidden Windows PowerShell to read that file's owner; what
  replaces it is pending in #453.

- On Windows, `Polder.cmd start` no longer rewrites the Start menu shortcut or the icon's Run value
  by itself, and Polder reads and writes `Polder.lnk` in its own process instead of through a
  hidden PowerShell. Antivirus software flagged both as malware behavior; the icon's menu now
  offers the change after an update instead (#453).

- On Windows, starting Polder now also shows its status icon, as on macOS, so Stop and Run doctor
  work by clicking from the first start; `Polder.cmd start --no-tray` starts without it. After an
  update, the first start from the new folder points an existing Start menu shortcut and "Start
  the tray with Windows" at that folder, so neither needs a pasted command any more. A newer
  release takes over from an older one that is still installed, never the other way round, and
  network paths are left alone (#283).

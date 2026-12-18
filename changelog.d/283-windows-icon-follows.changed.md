- On Windows, starting Polder now also shows its status icon, as on macOS, so Stop and Run doctor
  work by clicking from the first start; `Polder.cmd start --no-tray` starts without it. After an
  update, the first start from the new folder says when an existing Start menu shortcut or "Start
  the tray with Windows" still starts the old folder, and the icon's menu item "Use this folder for
  the shortcut and autostart" points both at the new one, so neither needs a pasted command. A
  newer release takes over from an older one that is still installed, never the other way round,
  and network paths are left alone (#283).

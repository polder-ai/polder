- `Polder.app` in the macOS download now carries the release's version (`CFBundleShortVersionString`
  and `CFBundleVersion`), so Spotlight can tell releases apart (betas of one
  release share its number, as Apple allows digits only), and it shows a dialog instead of
  closing silently when it cannot find its own folder (#235).

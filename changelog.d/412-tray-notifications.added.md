- The Windows status icon shows a notification when Polder stopped unexpectedly and when an index run
  finished with errors, also one on a schedule or after an upload, with the number of files Polder
  could not read and never a file name. "Show notifications" in the icon's menu switches them off.
  macOS waits for a signed app bundle or the desktop shell (#412).
- `GET /status` of run-all's control channel, and with it `polder status`, now says how an index run
  through an agent ended instead of only `started`; its `index` entries also have `at` and, once the
  run has ended, `files_failed` (#412).

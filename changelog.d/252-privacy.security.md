- Questions and retrieved text no longer reach the agents' logs. The Confluence agent logged the
  start of every question and, at debug level, the start of the prompt; the agents also logged
  the inference server's error reply, which can quote the prompt. They now log sizes, the error
  type and the status only, and the reply no longer appears in error messages or tracebacks
  (#252).
- On Linux and macOS, ending an incognito chat now also stops a LibreOffice conversion of one of
  its files. LibreOffice runs in a process session of its own, which the stop signal did not
  reach, so it could keep running on the file after the session was deleted. A stopped parse
  process now ends its conversions first, and Polder asks with `SIGTERM` before it kills (#252).

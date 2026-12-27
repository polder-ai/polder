- On macOS and Linux, `polder stop` and `polder start` now also stop a LibreOffice conversion that
  was left running after Polder itself was killed. Stopping the Jira or Confluence pipeline now also
  stops the index rebuild it started, even when the stop comes just as it starts (#459).

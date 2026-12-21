- Cancelling or deleting a project, stopping Polder, or stopping a running index pass no longer
  leaves a LibreOffice conversion running on Linux and macOS: every project job now ends its whole
  process tree, a job ends itself when its server is gone, and the pipeline command passes a stop
  on to its parse processes and the index rebuild (#396).

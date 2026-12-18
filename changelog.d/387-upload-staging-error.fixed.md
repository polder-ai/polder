- A disk error while an upload is staged (for example a full disk) no longer ends as a server
  error with a traceback that names the path. The upload is refused like any other failed write,
  and the log holds one line without the path (#387).

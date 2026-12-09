- The documents agent parses every file in a separate process with a time limit and a memory
  cap (`parsers.file_timeout_s`, `parsers.file_memory_limit_mb`), so one file that hangs a parser
  or uses unbounded memory becomes a failed file instead of stalling the run or the agent. The
  memory cap is enforced on Linux and Windows and best effort on macOS. Project uploads get the
  same limits (#244).
- A file that failed to parse is no longer parsed again on every run, only after it or its parser
  changes; `polder-filesystem-pipeline --retry-failed` parses all failed files again. A changed
  file that fails leaves the index instead of answering from its old text, and `--rollback` can
  bring that text back (#244).

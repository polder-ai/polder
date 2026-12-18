- The diagnostics report (`polder diagnostics`, **Collect diagnostics**) no longer calls an
  optional service such as Ollama "unreachable" when it does not answer: it says `not_running`
  with what the service is needed for. Whether something needs it is what `polder doctor`
  checks. The report's time is now local time with its offset, like the log lines.

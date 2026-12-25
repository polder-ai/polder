- `POST /api/ask` now records a failed answer in the thread, as the chat stream does, so a
  reloaded thread shows the failure. Asking the same question again after a failure in the Ask
  API, the chat stream, or a calculation replaces the failed turn instead of storing the question
  twice (#458).

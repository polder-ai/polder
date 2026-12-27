- Fusion limits how many questions wait for the answer model: with `fusion.maxQueuedAnswers` (8)
  already waiting, the next one gets a `429` with `Retry-After` instead of an open-ended wait. Every
  question has a deadline (`fusion.requestDeadlineS`, 600 seconds, and at most
  `fusion.queueTimeoutS` of it waiting), and one whose client left no longer keeps the model busy
  (#300).
- `fusion.maxConcurrentAnswers` lets the model write more than one answer at the same time, up to the
  inference slots of the system profile (`llama.parallel`). The default stays one at a time (#529).

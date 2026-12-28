- Fusion limits how many questions wait for the answer model: with `fusion.maxQueuedAnswers` (8)
  already waiting, the next one gets a `429` with `Retry-After` instead of an open-ended wait. Every
  question has a deadline (`fusion.requestDeadlineS`, 600 seconds, and at most
  `fusion.queueTimeoutS` of it waiting), and one whose client left no longer keeps the model busy
  (#300). A streamed answer that takes longer than this deadline is cut there now, also when
  `api.services.fusion.streamTimeoutMs` is higher: raise both for long answers.
- `fusion.maxConcurrentAnswers` lets the model write more than one answer at the same time, up to
  the inference slots of the system profile (`llama.parallel`). The default stays one at a time
  (#529).
- With sign-in, one user has at most three questions at the answer model at the same time
  (`api.services.fusion.maxQuestionsPerUser`), so a user with many questions no longer fills the queue
  for the others. The next one is told that the model is busy (#300).

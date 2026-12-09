- The note "This answer uses N of the M documents" is no longer added to an empty answer, a failed
  answer or the "nothing found" answer, and it no longer reaches the model as part of the previous
  answer in a follow-up. Fusion also cuts a snippet by characters and counts the question and the
  previous answer against its context budget, so 13 project documents fit a model with an 8192
  token context (#318).

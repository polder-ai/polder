- The fusion evaluation has ten prompt-injection questions in English and Dutch, and reports how
  often the model does nothing that a text hidden in a document asks (#530). See
  `services/fusion/EVAL.md`.
- The fusion evaluation counts source ids and numbers that the model made up. Until now a made-up id
  could not be counted, because the service removes it from the answer first. Six more questions ask
  for more than the sources hold.

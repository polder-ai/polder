- When the documents do not answer a question, the assistant now says that "the sources contain no
  information" about it, in the language of the question, and is told not to use the internal
  word "snippets". It also adds the note that a count rests on the sources shown more reliably. The
  largest gain is with Qwen3.5-9B (`cpu-32gb`, `apple-silicon-32gb`) and with Polder set to Dutch
  (#493).

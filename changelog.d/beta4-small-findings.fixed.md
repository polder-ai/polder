- When a question fails with an error that ends the answer, the chat shows one error block with
  one "Try again" instead of the same error twice (#272).
- A damaged `tools/models.yaml` no longer crashes startup planning when a profile picks the
  language model. The error names the file and the problem.

- An answer that stops at the answer length limit (`fusion.maxTokens`) now says so under the text,
  in English or Dutch, with the advice to ask about fewer documents or use Calculate in a project.
  Fusion reads the inference server's finish reason, logs it as `finish_reason`, and sends it to
  the gateway as `finishReason` (#447).

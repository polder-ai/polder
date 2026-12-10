- A project question over many documents with figures, such as price lists or digit tables, no
  longer exceeds the answer model's context and comes back as an empty answer. Fusion now
  estimates digits and symbols at about a token each and counts the system prompt and the snippet
  envelopes too (`fusion.contextBudgetTokens` is now the budget of the whole prompt, default
  6000). When the inference server still refuses the prompt as too large, for example for text
  the estimate undercounts, fusion cuts the snippets further and tries again. A model that gives
  no answer is now an error, never an empty answer, and a question that does not fit says so
  instead of "answer model not available" (#318).

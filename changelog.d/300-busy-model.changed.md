- When too many questions wait for the answer model, the web app says that the model is busy and offers
  a retry, instead of saying that it is not available. `POST /api/ask` answers 429 `fusion_busy` with
  `Retry-After`, and 429 `calculation_busy` carries that header too (#300).

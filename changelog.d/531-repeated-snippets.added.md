- The new setting `rerank.dropRepeatedSnippets` keeps snippets with the same text and title, such as
  a passage in a Word file and its PDF, from taking several of the places rerank keeps, so the next
  best snippet reaches the model. Snippets with other dates, folder numbers or images are both kept.
  It is off until measured; `tools/eval_citations.py` reports how often such repeats occur (#531).

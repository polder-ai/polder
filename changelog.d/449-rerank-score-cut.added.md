- The gateway can drop snippets whose rerank score is far below the best one of a question
  before they reach the model, with `rerank.maxScoreGap` and `rerank.minSnippetScore`. The best
  snippet, a project's snippets and a chat's own files always stay. Both are off until measured
  on hardware (#449).

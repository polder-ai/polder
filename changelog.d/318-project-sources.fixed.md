- A question about a project now draws on every document of the project, up to
  `projects.maxSources` (16), instead of at most 5 passages: the best passage of each document
  comes first, rerank no longer cuts a project question back, and fusion shares the model's context
  among the passages (`fusion.contextBudgetTokens`). When an answer used fewer documents than the
  project holds, it says so, for example "This answer uses 8 of the 13 documents" (#318).

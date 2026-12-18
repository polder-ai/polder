- The gateway now asks each agent for 10 hits per question instead of 5 (`agents.filesystem.topK`,
  `agents.confluence.topK` and `agents.jira.topK`). With 5, rerank kept every hit of a single
  agent, so the note under All-sources answers that more documents were found never appeared
  (#418). An existing `polder.yaml` keeps its own value: Polder has no migration for installed
  configuration files, so change `topK: 5` to `topK: 10` under `agents` by hand, or set
  `POLDER_AGENTS_FILESYSTEM_TOP_K=10`. The gateway logs a warning at start when no agent asks for
  more hits than `rerank.topKAfterRerank` keeps.

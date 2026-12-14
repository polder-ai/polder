- Evaluation sets per agent: a synthetic corpus with judged questions for the filesystem, Jira and
  Confluence agents, and `tools/eval_retrieval.py`, which measures Recall@5, Recall@10, MRR and
  nDCG@10 per agent and per question kind (exact terms, follow-ups, answers across two chunks, a
  period or a file type) against a baseline per profile. The citation check gains a release set
  and a multi-source coherence rate, and runs before every release (#282). See
  `docs/operations/evaluation.md`.

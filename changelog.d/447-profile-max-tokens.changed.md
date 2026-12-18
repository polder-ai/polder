- The system profiles for Macs with 32 GB or more, which run the model with a 16384-token
  context, raise the answer length limit `fusion.maxTokens` from 1024 to 1536, so a list over many
  documents runs longer before the note that the answer was cut off. A profile can now set
  `profile.fusion.max_tokens` next to `context_budget_tokens`; the profile's value wins over
  `polder.yaml` (logged at startup when it replaces a different value), and
  `POLDER_FUSION_MAX_TOKENS` still wins over both. The profile tests check that the prompt budget
  and the limit leave an eighth of the context free (#447, #381).

- An answer over many sources no longer cuts every excerpt to a few lines: each source keeps at
  least `fusion.minTokenBudgetPerSource` tokens (200), and when the model's context cannot hold
  that much for every source, the lowest-ranked ones are left out. The "uses 8 of the 13
  documents" note and the source list then show only what the model read (#381).
- The system profiles for Macs with 32 GB or more, which run the model with a 16384-token
  context, raise `fusion.contextBudgetTokens` from 6000 to 12800 to match. A profile's value wins
  over `polder.yaml`; `POLDER_FUSION_CONTEXT_BUDGET_TOKENS` still wins over both, and the fusion
  log says at startup when the profile replaces a different `polder.yaml` value (#381).
- The fusion service now reads the active system profile, so a `POLDER_PROFILE` that names no
  profile, or a profile file that is not valid, stops it at startup (#381).

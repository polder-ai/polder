- A question during an index rebuild, or a crash halfway through saving, can no longer pair the
  vectors of one version with the texts of another. An agent refuses such a pair and keeps using the
  previous version (#507). On Windows, a question at the moment of the swap waits briefly for the
  files. If they stay locked, the agent uses the previous version when it has one loaded.

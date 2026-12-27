- The Confluence and Jira agents now have hybrid search too: exact issue keys, codes, names, and
  page titles are found by keyword next to the search by meaning. It is on by default;
  `search.hybrid.enabled: false` turns it off. The next index rebuild writes the keyword index next
  to existing shards without embedding anything again (#478).

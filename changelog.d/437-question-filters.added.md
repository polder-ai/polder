- The filesystem agent now narrows a search to a period or file type named in the question, in
  English and Dutch: "the PDFs from 2024", "facturen sinds maart", "Excel Q3 2025" (#437). A filter
  that would leave no hits is dropped, and the search response reports the filter it used;
  `search.question_filters.enabled: false` searches as before.

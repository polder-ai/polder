- Hybrid search no longer drops its best hits: a chunk with the exact code from the question, such
  as an invoice number, comes first, and the best semantic hit always keeps a place, also in
  projects and incognito chats (#513). `search.hybrid.exact_code_places: 0` and
  `keep_first_dense: false` restore the old ranking.

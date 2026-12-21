- The gateway no longer writes request content into its log. An error reply of the fusion
  service, which can quote the question and the retrieved text, is no longer added to the error
  message; a failed agent, reranker, or relevance check logs the error type instead of a parse
  error that quotes the reply; and an unexpected error is logged as its type, a short message,
  and its stack, no longer whole with the query parameters a database error carries (#397).

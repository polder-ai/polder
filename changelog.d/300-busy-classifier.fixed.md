- An index run waits for a classifier server that is busy (HTTP 429 or 503), as long as its
  `Retry-After` asks. Files the server had no time for are classified on the next run; they no longer
  count as failed and so no longer end up in the fallback domain for good (#300).

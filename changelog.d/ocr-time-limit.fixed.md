- An image that keeps Tesseract busy no longer stops a Jira or Confluence indexing run or the
  document tools. One image may take 60 seconds (`media.ocr_timeout_s` for Jira, `ocr.timeout_s` for
  Confluence); the scanned pages of a document-tools job share `documentTools.jobTimeoutSeconds`.

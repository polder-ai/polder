- A file indexed while the classifier server was down no longer stays in the fallback domain for
  good. It keeps its earlier domain (a new file: the fallback domain) and the next run classifies it
  again without parsing it again. The run stops calling a server that refused the connection, and
  logs how many files it could not classify. A file the server keeps failing on is stored in the
  fallback domain after `classifier.max_failed_classifications` runs (default 3). Files that older
  versions put in the fallback domain this way are classified again on the first run after the
  upgrade (#260).

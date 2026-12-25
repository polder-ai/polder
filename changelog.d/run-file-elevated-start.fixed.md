- On Windows, Polder starts again after an earlier "Run as administrator" start that did not end
  cleanly. It refused the `run.json` that start left behind ("is not owned by you") on every later
  start, because Windows gives such a file to the Administrators group. Polder now accepts it when
  you are a member of that group and the file's permissions let in nobody but you.

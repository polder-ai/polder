- An administrator sets the largest file people can add to a project under Administration >
  Settings and in the setup wizard: 25 MB by default, at most 100. One value now drives the
  gateway, the documents agent, and its parsers, so a `.doc` or `.xls` between 20 and 25 MB is no
  longer accepted and then left unparsed, and updated installs need no configuration edits. The
  "file is too large" message says who can raise the limit (#307).

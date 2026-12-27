- A password in a table is also hidden when empty cells stand between it and its label, or when the
  label ends in a colon ("Password: | value"), and so are access codes, PINs, and SNMP community
  strings in the cell after their label (#297). An empty password cell no longer hides the first cell
  of the next row. Upgrading: the next indexing run applies this to every file; the text from before
  stays in the database as the previous version until you run
  `polder-filesystem-purge-full-text --yes`.

- Stopping Polder during an index pass or a spreadsheet calculation that the filesystem agent runs
  itself now stops them when the stop arrives: their parse processes end their LibreOffice
  conversions and end, an open calculation ends with a "stopped" error, and the pass is recorded
  as interrupted without counting the file being parsed as failed. Files it parsed but had not
  classified yet are classified on the next pass, and no index rebuild starts (#396).

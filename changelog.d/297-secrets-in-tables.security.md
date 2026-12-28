- A password in a table is also hidden when empty cells stand between it and its label, or when the
  label ends in a colon ("Password: | value"), and so are access codes, PINs, and SNMP community
  strings in the cell after their label (#297). A label may have words behind it or be bold
  ("Password (admin)", "Wachtwoord wifi", "**Password**"), and under a password or PIN heading the
  values in every row of the table are hidden. A password after a label in bold outside a table
  ("**Password:** value") is hidden too. An empty password cell no longer hides the first cell of
  the next row, and a heading next to "Password", such as "Username", stays readable. In such a
  column, and next to such a label, passwords of four to seven characters are hidden as well, and in
  a list of logins also words, numbers and passwords of several words. Upgrading: the
  next indexing run applies this to every file; the text from before stays in the database as the
  previous version until you run `polder-filesystem-purge-full-text --yes`.
- A file with very many unfinished private keys or JSON Web Tokens no longer makes the redaction of
  secrets slow, and a private key that is cut off by the next one is hidden too.

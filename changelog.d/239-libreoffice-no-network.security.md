- LibreOffice, when switched on for `.doc` and `.xls`, no longer fetches what a document links
  to. A linked image or an HTML file saved as `.doc` made it contact the server named in the
  file. Polder now starts LibreOffice only behind an operating-system network block
  (`sandbox-exec` on macOS, `bwrap` on Linux) and hands it only real Word 97 and Excel files.
  Where no block is possible (Windows, Linux without bubblewrap), LibreOffice can't be switched
  on and the built-in readers are used (#239).

- Every text chunk of a document now says where it stands (#297): under the file name comes the path
  of headings above it (`Section: Prices › Grains`) and the date of the file. A question finds a
  passage by a word that only its heading has, and the model can tell which chapter a figure belongs
  to. A long table is cut between its rows, and every part repeats the header row. Upgrading: the
  next index rebuild embeds all documents again, which can take a while on a large folder. Documents
  in a project keep their chunks until they are indexed again.

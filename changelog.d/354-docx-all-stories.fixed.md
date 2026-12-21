- Word documents are indexed with all the text Word shows: headers, footers, footnotes, endnotes,
  comments, text boxes, content controls, custom XML, and tracked insertions, in reading order;
  tracked deletions stay out (#354, #463). Confluence `.docx` attachments are read the same way and
  keep tables in place instead of after all paragraphs. Upgrading: the next indexing run reads every
  `.docx` file again, and `.doc` files with it, and the Confluence agent extracts every page again.

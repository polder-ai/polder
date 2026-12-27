- The indexing page says that scans are not read only when that is so, and then no longer advises to
  set up OCR (#486). The filesystem agent reports it as `ocr_available` and `ocr_switch` in its
  status, and a Tesseract that does not answer no longer holds up that status.

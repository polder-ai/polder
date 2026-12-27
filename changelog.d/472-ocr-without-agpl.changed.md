- OCR of scanned PDFs no longer needs the AGPL-licensed PyMuPDF: with the `ocr` extra and Tesseract a
  source checkout reads scans (#472). The `pdf-fallback-agpl` extra now only harvests the images
  inside PDFs.
- OCR reads English and Dutch by default (`parsers.ocr.languages: ["eng", "nld"]`) and uses the
  languages that are installed. A long scan keeps the pages read within half of
  `parsers.file_timeout_s` instead of failing as a whole (#472).

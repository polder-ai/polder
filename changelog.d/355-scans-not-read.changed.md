- The documentation and the indexing page now say plainly that the release bundle does not read
  scans (no OCR; it is planned in #472). A PDF that gave no text because its pages are pictures
  is reported as "scanned document" instead of as an empty file, in the shared index and in a
  project (new reason code `scanned`) (#355).

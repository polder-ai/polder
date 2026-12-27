- The release bundle reads scans in English and Dutch: it now contains Tesseract and its language
  data, so nothing has to be installed for the text in a scanned PDF to be found (#472).
- The Jira and Confluence agents and the document tools also read images with the Tesseract of the
  release bundle, not with another one on the computer (#472). To choose another, set
  `ocr.tesseract_path` (Confluence, new), `media.tesseract_path` (Jira), or
  `documentTools.tesseractPath` (new).

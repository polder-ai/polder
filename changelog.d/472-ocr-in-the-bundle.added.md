- The release bundle reads scans in English and Dutch: it now contains Tesseract and its language
  data, so nothing has to be installed for the text in a scanned PDF to be found (#472). Files that
  failed for lack of OCR are read again at the next indexing run. After an update from 0.1, the
  first start adds Dutch to a documents agent configuration that you did not edit; in an edited one,
  set `parsers.ocr.languages` yourself. The document tools read scans in both languages too.
- When the languages that OCR reads with change, the next indexing run reads the scans again. While
  OCR is off, an update that parses files again keeps the text that OCR read before (#472).
- An administrator can turn reading scans off and on under Administration > Settings, because OCR
  makes indexing slower (#472). `parsers.ocr.enabled: false` in the agent's `config.yaml` always
  wins.
- The Jira and Confluence agents and the document tools also read images with the Tesseract of the
  release bundle, not with another one on the computer (#472). To choose another, set
  `ocr.tesseract_path` (Confluence, new), `media.tesseract_path` (Jira), or
  `documentTools.tesseractPath` (new).

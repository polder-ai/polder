- `.doc` (Word 97 and newer) and `.xls` (Excel 5.0 and newer) are read by built-in readers
  instead of LibreOffice, so a default install indexes them offline on every platform (#237). The
  `.xls` reader is Polder's own, and `olefile` is the only new dependency. The readers give text
  and numbers only: no images, and for a `.doc` only the main body. See the
  [filesystem agent README](agents/filesystem/README.md#older-word-and-excel-files) and
  [ADR 0019](docs/adr/0019-built-in-legacy-office-readers.md).
- Projects accept `.doc` and `.xls` uploads (#237). Uploads never run LibreOffice, and the gateway
  checks that a `.doc` is a Word file and an `.xls` an Excel file, so a `.doc` that is really a
  `.docx` is refused. See [Projects](docs/projects.md#add-documents).
- Files that Polder cannot read in a legacy format get a new status, `unsupported` (#237):
  password-protected `.doc`, `.xls`, `.docx`, and `.xlsx`, Word 6.0/95 and older, Excel 4.0 and
  older, and RTF or HTML saved as `.doc` or `.xls`. They are stored with the parser version, so
  they are not tried again until the file or the parser changes. When a file becomes
  `unsupported`, its earlier archived versions and image references are deleted, so no old text or
  images of it stay available.

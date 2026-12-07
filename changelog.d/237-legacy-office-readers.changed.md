- `parsers.extensions.doc.method` and `parsers.extensions.xls.method` default to `native` (the
  built-in readers) (#237). `libreoffice` is an opt-in that keeps the old pre-conversion and its
  image harvesting, and needs `parsers.libreoffice_path`; if that path is empty or not found, the
  agent logs one warning per process and uses the built-in reader. Other values are refused when
  the configuration loads. An administrator switch that detects LibreOffice is planned in #239.
- A run logs one summary line for the files that became `unsupported` (counts by reason, no file
  names), and the `Pipeline done` line ends its partition with `, N unsupported` (#237). Before,
  each failed `.doc` or `.xls` was an error row, retried on every run with one warning per file.
- `projects.allowedExtensions` and the agent's `projects.allowed_extensions` default to
  `pdf, docx, xlsx, txt, md, html, doc, xls` (#237).
- **Upgrade note.** The parser versions of `doc` and `xls` are now 6, so the next index run parses
  every existing `.doc` and `.xls` once more (#237). If you indexed them through LibreOffice and
  want to keep their images, set `method: "libreoffice"` for `doc` and `xls` in your own
  `config.yaml` first; with `native` the image markers of those files disappear. A `polder.yaml`
  that sets `projects.allowedExtensions` keeps its list: add `doc` and `xls` to it, and to
  `allowed_extensions` in the agent's `config.yaml`, to accept them in projects.

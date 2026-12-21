- The gateway bounds the memory of uploads in flight (projects, chat files, incognito, document
  analysis) with `projects.maxUploadMemoryMb` (default 256), of which one user may hold at most
  half. An upload that does not fit is refused with 503 `upload_busy` before it is read, one
  without a Content-Length with 411, and one that claims more than the size limit with 413. A
  body that does not arrive within `projects.uploadTimeoutMs` (default 120000) is cut off. The
  workspace override keeps `multer` at 2.5.0 or later (#386).

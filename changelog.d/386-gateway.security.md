- The gateway bounds the memory of uploads in flight (projects, chat files, incognito) with
  `projects.maxUploadMemoryMb` (default 256). An upload that does not fit is refused with 503
  `upload_busy` before it is read, one without a Content-Length with 411, and one that claims
  more than the size limit with 413. `multer` is now a direct, pinned dependency (#386).

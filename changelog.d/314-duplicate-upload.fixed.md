- A file whose content is already in a project is no longer added and indexed a second time: the
  project page says it is already there and when it was added. Uploading the same content as a
  failed document adds it again and removes the failed one. A file with the name of a document but
  other content asks whether to replace the old document (suggested) or keep both (#314).
- API clients: an upload with the name of a document in the project but other content now fails
  with 409 `project_document_name_conflict` unless it sends `onNameConflict=keep` or
  `onNameConflict=replace` (optionally with `replaceIds`); see `docs/projects.md` (#314).

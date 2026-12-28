- A source whose search hangs no longer holds up every answer. Once one source has returned hits,
  the others get 30 seconds more (`api.sources.extraWaitMs`). After three timeouts in a row a source
  is skipped for five minutes and then tried again. The first search after a start, picked sources,
  projects, chat files, and incognito chats keep their full search time (#537).
- An answer now names a source that did not respond, also in the saved chat and in `missingSources`
  of the API, so that a count or total does not look complete (#537).

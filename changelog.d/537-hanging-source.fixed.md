- A source whose search hangs no longer holds up every answer. Once one source has returned hits,
  the others get 30 seconds more (`api.sources.extraWaitMs`). When three different questions in a
  row time out, a source is skipped for five minutes and then tried again, as long as another source
  works. The first search after a start, picked sources, projects, chat files, and incognito chats
  keep their full search time (#537).
- An answer now names a source that could not be used, and the files of the chat when their search
  failed, also in the saved chat and in `missingSources` of the API, so that a count or total does
  not look complete (#537).

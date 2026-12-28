- `polder backup <folder>` copies what Polder cannot make again: chats, settings, configuration, the
  logo, and the files of projects and chats. It works while Polder runs and sends nothing anywhere.
  The models, the logs, the search indexes, and incognito chats are not in it. The backup is not
  encrypted. The install guide says how to put it back and how to return to the previous version
  (#536).
- Before an update changes the database with your chats, Polder copies it to `db/before-update/` and
  keeps the last three copies. When the copy fails, the database is not changed (#536).

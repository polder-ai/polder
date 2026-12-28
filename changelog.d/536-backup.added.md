- `polder backup <folder>` copies what Polder cannot make again to a new, private folder in the
  folder you name: chats, settings, configuration, the logo, and the files of projects and chats. It
  works while Polder runs and sends nothing anywhere. The models, the logs, the search indexes,
  incognito chats, and what you deleted before are not in it. It refuses a folder that Polder
  indexes. The backup is not encrypted. The install guide says how to put it back and how to return
  to the previous version (#536).
- Before an update changes the database with your chats, Polder copies it to `db/before-update/` and
  keeps the last three copies. When the copy fails, the database is not changed (#536).

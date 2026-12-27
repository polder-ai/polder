- The gateway lists the `@` sources and `/` actions of the chat box for each user
  (`GET /api/commands`), with English and Dutch names, an example, and why one cannot be used now
  (#480).
- A question can name the sources to search: `picks` on `POST /api/ask`, on the chat stream, and in
  an incognito session. The gateway searches exactly those, and the files of the chat only when
  they are picked. It refuses a pick it cannot honor, never searches the other sources instead, and
  stores nothing (#480).

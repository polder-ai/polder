- The gateway lists the `@` sources and `/` actions of the chat box for each user
  (`GET /api/commands`), with English and Dutch names, an example, and why one cannot be used now
  (#480).
- A question can name the sources to search: `picks` on `POST /api/ask`, on the chat stream, and in
  an incognito session. The gateway searches exactly those, and the files of the chat only when
  they are picked. It refuses a pick it cannot honor, never searches the other sources instead, and
  stores nothing (#480).
- In the question box, `@` opens a menu of the sources to search and `/` one of actions
  (`/calculate`, `/incognito`, `/retry-failed`, `/help`), in English and Dutch. A picked source
  shows as a chip, for one question or for the whole chat. A question that starts with a name that is
  nearly a source or action (`@jir`, `/jira`, `@jira's`), or whose picks the server cannot honor, is
  not sent: the text stays, and Polder says why. See
  [Pick sources and start actions](docs/chat-commands.md) (#480).

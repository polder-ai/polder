# Pick sources and start actions in the question box

Two characters at the start of a question do something special:

- `@` picks where Polder searches: `@jira What is still open?`
- `/` starts an action: `/calculate the average price of article X`

Without them nothing changes: a question searches every source your role may use. The design is in
[ADR 0030](adr/0030-chat-commands.md).

## Pick sources with @

1. Type `@` at the start of your question. A menu opens above the question box.
2. Choose a source with the arrow keys and Enter (or Tab), or click it. The source appears as a chip
   in the question box. Escape closes the menu.
3. Pick another source the same way if you want more than one.
4. Type your question and press Enter.

Polder searches only the sources you picked. Under your question the chat shows "Picked sources"
with their names, also after you reload the page.

| Type | In Dutch | Searches |
|---|---|---|
| `@documents` | `@documenten` | The shared documents |
| `@confluence` | `@confluence` | The Confluence pages |
| `@jira` | `@jira` | The Jira issues |
| `@chat-files` | `@chatbestanden` | The [files you added to this chat](chat-files.md) |

Another agent that your administrator enabled is in the menu under its own name.

**Remove a pick.** Choose the cross on its chip, or press Backspace at the start of the question box
to remove the last chip.

**Keep a pick.** A pick counts for one question. Choose **Remember for this chat** next to the chips
to use the same sources for the next questions too. Polder forgets this when you open another chat or
reload the page. A question that you had not sent yet stays in the box with its picks.

## Start an action with /

| Type | In Dutch | What it does |
|---|---|---|
| `/calculate` | `/bereken` | Calculates over the documents of the project under "Answer from" |
| `/incognito` | `/incognito` | Starts an [incognito chat](incognito.md) |
| `/retry-failed` | `/opnieuw-proberen` | Indexes the shared documents again, with the files that failed before. For administrators, on an installation without sign-in |
| `/help` | `/hulp` | Shows every source and action with an explanation and an example |

`/calculate` shows a chip in the question box. The next question is then a calculation. The other
actions start as soon as you choose them.

A question that you type after `/incognito` stays in the question box when the incognito chat opens.
Press Enter to ask it there.

## Type it without the menu

You can type the name yourself: `@jira @confluence What did we decide?` The name must be at the
start of the question. Capitals do not matter, and the English and Dutch names both work, whatever
the language of the page. A comma, colon, or question mark right after the name is fine:
`@jira, what is open?`

A name that Polder does not know, such as `@bob`, is ordinary text and stays in your question. When it
is nearly a name, Polder does not send the question and asks what you meant: `@jir`, the other prefix
(`/jira`), or a name with an ending (`@jira's`). If it is not a source or action, put a word in front
of it: `the @jira's`.

## When something cannot be used

The menu shows why a source or action cannot be used now. The ones your role does not grant are not
in the menu. `/help` lists those too, with the reason.

When you send such a question anyway, Polder does not search other sources instead. It keeps your
text and says what to do:

| Message | What to do |
|---|---|
| A project is chosen under the box | Choose "All sources" under "Answer from". A project and picked sources cannot be combined. |
| There are no files in this chat yet | Add a file with **+**, or remove `@chat-files`. |
| An incognito chat can only pick its own files | Remove the pick, or ask the question in a normal chat. |
| Your role does not give access to this | Ask your administrator. |
| Did you mean @jira? | Correct the name, or put a word in front of it to send it as text. |
| You opened another chat or chose another project | Your question was still waiting. Press Enter to ask it in the chat that is open now. |
| This server cannot search only in the sources you picked | The gateway is older than the web app. Reload the page, or remove the picks to search everything. |
| The @ sources and / actions could not be loaded | Press Enter again. If that does not help, check that Polder runs. |

"This service does not answer right now" is only a warning. You can still pick the source.

## Try again

**Try again** under a failed answer asks the same question with the same picks, calculation, and
project, also after you reload the page and whatever you have chosen since. If the project has been
deleted, Polder says so and does not search the other sources.

## The period or file type Polder read from your question

When you ask for "the PDFs from 2024", Polder searches only those files. A line above the sources
of the answer says so: "Documents: only PDF files from 2024". When nothing matched, Polder searched
everything, and the line says that instead.

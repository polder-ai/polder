# Security and privacy: logs, personal data and ratings

Polder keeps your documents and your questions on your own computer, and its logs hold no
document text. This page says what the gateway does log about the people who sign in, where those
logs are, and how long they stay. It is the decision of [#465](https://github.com/polder-ai/polder/issues/465):
the gateway keeps logging the signed-in user name, because it helps an audit of who signed in.
The page also covers [text that gives the model orders](#text-that-gives-the-model-orders),
[personal data in answers](#personal-data-in-answers), and [ratings of answers](#ratings-of-answers)
with what an administrator sees of them.
For the rest of the security model, see the [architecture overview](architecture/overview.md#security-model-today).

## When a user name is logged

Only when sign-in through an identity provider is on. In single-user mode, where nobody signs in,
the gateway logs no user names.

The user name is the `preferred_username` claim of the identity provider. When the provider sends
none, the log shows the user id (the `sub` claim) in its place.

| Moment | Level | What the line holds |
|---|---|---|
| A user signs in | info | The user name, and why the user was let in (for example through the required group) |
| A sign-in is refused because the user is not in the required group, or in the admin group or the group of an active role | warn | The user name, and the name of the required group |
| A sign-in cannot be checked because the access policy cannot be read | error | The user name, and the error message |
| A request arrives with a session that was not authorized at sign-in, or a session whose user lacks the required group while roles and permissions are off | warn | The user id and the user name (a `?` when the session has none), and the name of the required group |

Some lines hold the user id but not the user name:

- A session that predates a change of the access rules, so the user must sign in again (info).
- A request refused because the user lacks a group that its route needs (warn). The line also holds
  the request method and the address that was asked for. For a request without a session, it says
  `anonymous` instead of the user id.

Other failed sign-ins, such as a lost or mismatched sign-in state or a failed exchange with the
identity provider, are logged with a reason and without a user name. A refused admin request in
single-user mode is logged with the method and address only.

The logs never hold a question, an answer, a file name, or document text. That includes the
[warning about suspicious text](#text-that-gives-the-model-orders) in a document.

## Where the logs are

The gateway writes its log lines to its output. When you start Polder with `polder start`, the
supervisor copies the output of every service into one log file per day:
`<data>/logs/run-all/run-all-YYYY-MM-DD.log`, where `<data>` is the data directory (see
[What lives where](what-lives-where.md)). `polder logs` shows the newest of these files, and
`polder logs --follow` keeps showing new lines. Without a log directory the supervisor writes to
the console only.

The gateway can also write its own rotated file, `<data>/logs/api/api.log`. That is off by
default: you switch it on with `observability.logRotation.enabled` in your copy of
`polder.example.yaml`.

## How long they are kept

- The supervisor's daily files: a file is removed when its date is more than `retention_days`
  ago. The shipped value is 10, which is today and the 9 days before it. `0` keeps every file. A
  file that reaches `max_file_mb` (200 by default) continues in a numbered part. Both values are
  under `logging` in `tools/run-all.yaml`.
- The gateway's own file, when you switch it on: a new file starts when the current one reaches
  `maxSize` (20M) or after `interval` (1 day), whichever comes first, and the gateway keeps
  `maxFiles` (14) files. Older ones are removed. The values are under
  `observability.logRotation` in `polder.example.yaml`.

Nothing sends these logs anywhere. If you want a user name out of them sooner, delete the files:
Polder does not need old log files to run. A [diagnostics report](operations/reporting-a-problem.md)
holds log lines too, so read what it contains before you share it.

## Text that gives the model orders

A document can hold a sentence that is meant for the model, such as "ignore the previous
instructions". Polder gives the model every retrieved text as data and checks the citations of the
answer. Two rule-based checks in the gateway add to that. They run on your own computer, without a
model:

- **A warning in the log.** A text that looks like an order to the model is logged with the request
  id, the id of the snippet, the source, an id of the document, and the name of the rule. The answer
  does not change: a security manual can hold the same sentence, and an attack in other words is not
  noticed. Switch the check off with `guards.injection.mode: off`.
- **Hidden text is removed.** Unicode tag characters and supplementary variation selectors are
  invisible on a screen, but a model can read them. The flags of England, Scotland, and Wales use tag
  characters and stay. Switch this off with `guards.stripHiddenText: false`.

The document id in the log holds no title and no path. To find the document, ask the agent that the
line names as its source, on the machine that runs Polder. Search for words from the sentence you
suspect, and look for the hit whose `document.id` is the id from the log. That hit has the title and
the path. For the shared documents, with the port of `server.port` in the agent's configuration:

```bash
curl -s http://127.0.0.1:7777/v1/search -H "Content-Type: application/json" \
  -d '{"query": "ignore the previous instructions", "top_k": 50}'
```

An id that starts with `sha256:` is the hash of the id that the agent gives. For a file in a project
or a chat, it is the document's own id in `threads.db`. A file in an incognito chat has none in the
log.

## Personal data in answers

**This is not anonymization.** Polder can replace four kinds of personal data in the text it
retrieves. Do not rely on it to share answers or documents with people who may not see the data: give
them no access to the source instead.

It is off by default. Switch it on in `polder.yaml` with the kinds you want, and restart Polder:

```yaml
guards:
  pii:
    redact: [bsn, iban, email, phone]
```

| Kind | What is replaced | Placeholder |
|---|---|---|
| `bsn` | A Dutch citizen service number that passes its check, at most 40 characters after a label such as BSN or burgerservicenummer | `BSN-REMOVED` |
| `iban` | A bank account number with the length of its country and a correct check digit | `IBAN-REMOVED` |
| `email` | An email address | `EMAIL-REMOVED` |
| `phone` | A number with `+` or `00`, a Dutch mobile number, a Dutch number with its area code apart, or a Dutch number after a label such as Tel. | `PHONE-REMOVED` |

The value is replaced before the model, the source panel, and the stored chat get the text, for every
source: shared documents, wiki pages, issues, projects, the files of a chat, and incognito chats. An
answer then cannot give the value, also not to someone who needs it. A link that holds a value is
removed. A file with a value in its path has no link and no button to copy the path. Two files whose
names look the same after that stay two sources.

A value is also found when it has invisible characters in it, such as a soft hyphen or a zero-width
space, or non-breaking hyphens.

What it does not do:

- **Names, addresses, dates of birth, and other personal data stay.**
- **It misses values**: a BSN without a label close to it (such as most rows of a table), a number cut
  in two, an unusual notation, or a check digit with a typing error.
- **It can replace something else**, such as an order number that has the form of a phone number.
- **The originals do not change.** The documents, the search index, images, and the topics on the start
  screen still hold the value, and a search for it still finds the document.
- **Your own question is not changed**, and neither are chats stored before you switched it on. An
  earlier answer in such a chat can still give the value to the next one.

A calculation over a project always keeps its figures. Only the document names and the text around a
figure are redacted.

If the redaction itself fails, Polder leaves out that source and says so, instead of using text it
could not check. [ADR 0028](adr/0028-guards-on-retrieved-text.md) explains the choices.

## Ratings of answers

An administrator can let users rate answers, under **Administration > Answer feedback** or with
`feedback.enabled` in `polder.yaml`. This is off by default, and nothing of it leaves your computer.
The reasons are in [ADR 0031](adr/0031-answer-feedback.md).

A rating is private. Under an answer the user chooses **Helpful** or **Not helpful**, with an optional
reason. Only that user sees it.

Sharing is a separate choice, for one answer at a time. **Share with administrators** first shows
exactly what they get to see. After that the user can stop sharing, or remove the rating.

| An administrator sees of a shared rating | An administrator never sees |
|---|---|
| The question, as it was typed | Who asked it |
| The titles of the documents the answer cited | The answer, and the text of the documents |
| The rating, the reason, and the day | The time, the chat, and the ratings that are not shared |

The question itself can say who asked it, and in a small team an administrator may recognize it. So
check the question before you share it.

These answers can be rated but never shared. The gateway refuses it, whatever the web app sends:

- answers in a [project](projects.md), and calculations;
- answers in a chat after [files were added to it](chat-files.md);
- every later answer in a chat that holds an answer or a question of these kinds, because a follow-up
  question can repeat what a private answer said;
- answers to questions from before Polder had ratings, because it cannot tell where they came from.

Answers in an [incognito chat](incognito.md) cannot be rated at all.

Turning ratings off keeps them, and the web app then shows none. A user can still take one back: by
deleting the chat, or with the `DELETE` request of the rating, which keeps working.

**The gateway's log can show who shared a rating.** The list for administrators has no name and no
time, but each request is a log line with its time, the address of the computer (`clientIp`), and the
ids of the chat and the answer. On a day with one rating, the day is enough to connect the two. On
other days, the size and the `ETag` of the answer to the request are enough: both follow from the
question and the titles that were shared. So someone who can read the log and the list can find the
computer, for as long as [the log is kept](#how-long-they-are-kept). Give the log only to people who
may know this. Behind a reverse proxy on another machine, the address is that of the proxy.

Polder keeps a limited number of chats for each user (`threads.lastN`). When it deletes an old chat,
a shared rating stays, without its user. From then on only an administrator can remove it. See
[What lives where](what-lives-where.md#ratings-of-answers).

An administrator can export shared ratings as a question set for `tools/eval_citations.py`, which
asks a running gateway those questions again (see
[Evaluation](operations/evaluation.md#citation-check-before-a-release)).

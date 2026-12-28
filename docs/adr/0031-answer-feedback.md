# 0031. Feedback on answers

- **Status:** Proposed
- **Date:** 2026-12-27

## Context

The evaluation sets hold questions that developers wrote for a sample corpus. The questions that
matter to an installation are the ones its users ask, and only those users know which answers were
wrong. [#299](https://github.com/polder-ai/polder/issues/299) asks for a rating on an answer that an
administrator can turn into evaluation questions.

The difficulty is privacy. A question can name a person, an illness, or a salary. In an
organization the administrator can be the user's manager. A rating that quietly passes the question
on would break what Polder promises, and a user who suspects it stops asking.

## Decision

**Feedback is off until an administrator turns it on. A rating is private. Sharing it is a second
choice of the user, per answer, after reading exactly what is shared. The gateway decides what can
be shared, and an administrator never sees who shared it.**

### Rating

`feedback.enabled` is a runtime setting
([ADR 0011](0011-settings-store-and-local-administrator.md)),
off by default. While it is off, every feedback route answers 404 `feedback_disabled`, to an
administrator too, and the web app offers no rating. Turning it off keeps the ratings, so one route
stays open: the `DELETE` of the user's own rating. The chat (`GET /api/threads/:id`) then still names
the user's shared ratings, without a preview, and the web app shows **Take back** under those answers
and nothing else. Taking back what was shared does not depend on the administrator. It removes the
rating as a whole, because changing one is off.

`PUT` and `DELETE /api/threads/:threadId/messages/:messageId/feedback` store and remove the rating
of the owner of the chat: `up` or `down`, one of five fixed reasons with `down`, and `shared`, which
the request must state. There is no free text. For any other user the answer is the same 404 as for a
message that does not exist.

### Sharing

The answer to a rating holds a `preview` when the answer can be shared: the question and the titles
of the cited documents. The web app shows that preview, and only then offers **Share**. Without a
preview there is nothing to press, and the gateway refuses `shared: true` with a 400.

One function decides (`feedback.snapshot.ts`), and it fails closed. An answer is private when:

| Case | Why |
|---|---|
| The question was asked of a project, or is a calculation | The documents are the user's own |
| The chat had files of its own when the answer was given | The question may be about those files, whatever the answer cites |
| A snippet comes from anything but an agent, or a citation has no snippet | The origin is the user's own, or unknown |
| The question is from before this feature | Its options may not have been recorded; migration 000017 marks these questions |
| An earlier question or answer in the same chat is private | A follow-up question can repeat what a private answer said |
| The stored options hold anything but picked agents, or cannot be read | A later version may add an option that is private |

An incognito answer is never stored, so it cannot be rated either.

### What an administrator sees

Sharing copies a snapshot into the rating: the question, the cited titles, their agents, and the
agents the user picked. `GET /api/feedback` lists the shared ratings with an id of their own, without
the user, the chat, or the answer. The date is the day only, and the order within a day is random,
so that the list itself says nothing about the time. The list comes in pages of 500, and every shared
rating can be reached. The log can still give the user away; see [Consequences](#consequences).

An administrator can take an entry off the list (`DELETE /api/feedback/:id`), for example because it
names a person. The user keeps the rating, no longer shared.

### Lifetime

| Event | Private rating | Shared rating |
|---|---|---|
| The user removes the rating, or deletes the chat | Deleted | Deleted |
| The user stops sharing | Kept | Snapshot deleted |
| Polder deletes the chat because of `threads.lastN` | Deleted | Kept, without the user and the chat |

### From rating to question

`POST /api/feedback/export` takes the chosen ratings with what a good answer is: the expected
documents, or `abstain`. It answers in the format of `tools/eval_citations.py`. An `up` rating
proposes the titles its answer cited. A `down` rating proposes nothing: only the administrator knows
the right document. Agents that the user picked go along as `sources`. The agents of the cited
documents do not, because they would narrow the search to its own earlier outcome.

Nothing is sent anywhere. The export is a download in the administrator's browser, and the
evaluation runs on the same machine.

## Consequences

- A user who shared a rating cannot take it back after Polder deleted the chat because of
  `threads.lastN`: nothing links the two any more. An administrator can still remove it.
- The question itself can say who asked it. The web app tells the user to check for that; the
  gateway does not try to detect it.
- **The request log must not say who shared a rating.** A log line holds the time, `clientIp`, and the
  `Content-Length` and `ETag` of the answer, which follow from the shared question and titles. So a
  rating that succeeds is logged at `debug` only, like the health probes. One that fails or is slow is
  still logged, and so is every rating with `POLDER_LOG_LEVEL=debug`.
  [Security and privacy](../security.md#ratings-of-answers) says so.
- In a small team, an administrator can guess who asked. Feedback removes the name, not the
  context.
- Whoever can read `threads.db` can read everything in it, as before. The rules above are about the
  web app and the API.
- With few ratings the export is a list of examples, not a measurement.

## Alternatives considered

- **Share with the rating.** Rejected: users would share without knowing it.
- **A free text field.** Rejected: it invites personal details, and the export has no use for it.
- **Store the answer with the shared rating.** Rejected: an answer quotes documents that the
  administrator's own role may not grant.
- **Show the user's name to the administrator, to ask back.** Rejected: it makes a rating a
  statement about a colleague.
- **Allow sharing for project answers after a warning.** Rejected: the titles of private documents
  are private, and the question set could not be answered without them.

# 0028. Rule-based guards on retrieved text

- **Status:** Proposed
- **Date:** 2026-12-27

## Context

Text from documents, wiki pages, and issues goes to the model, to the source panel, and into the
stored chat. Two things can be wrong with it:

- **It can give the model orders.** Fusion already treats a snippet as data: its envelope is escaped,
  the system prompt says what it is, and citations are checked against the snippets that were sent.
  Nothing tells an administrator that a document tries.
- **It can hold personal data that an answer should not repeat**, such as a Dutch citizen service
  number (BSN) in a file that was indexed by accident.

[#284](https://github.com/polder-ai/polder/issues/284) asks for guards that are configured per
deployment and make no network calls. The main risk is a guard that is wrong: business documents are
full of long numbers, and a redacted order number is a wrong answer.

## Decision

**The gateway passes every retrieved snippet through rule-based guards, once, before anything else
sees it. The defaults never change visible text. Redaction is a choice of the administrator.**

### Where

`GatewayService` runs the guards on each retrieval as it arrives: the agents, a project, the files
of a chat, and an incognito session. Rerank, fusion, the source panel, and the stored chat come after
that, so they only have the guarded snippets.

- **Before rerank, and never after it.** The coverage note and the removal of repeated snippets
  recognize a snippet as an object. A copy made later would break both.
- **No guard on the output.** The model cannot write a value it never got, so a streamed answer needs
  no second check. A value in the user's own question is not redacted, and can come back.
- **Follow-up rewriting and chat titles get no snippets.** They use the questions and the earlier
  answers.

### Which

| Guard | Setting | Default | What it does |
|---|---|---|---|
| Injection | `guards.injection.mode` | `log` | Logs the request id, the snippet id, the source, an opaque document id, and the names of the rules. Changes nothing |
| Hidden text | `guards.stripHiddenText` | `true` | Removes Unicode tag characters and supplementary variation selectors, which no font shows and a model can read. Three flags stay |
| Personal data | `guards.pii.redact` | `[]` | Replaces a `bsn`, `iban`, `email`, or `phone` with a placeholder such as `IBAN-REMOVED` |

- **An injection hit is a signal, not a verdict.** A security manual quotes the same sentences. The
  rules look for an order to ignore instructions or rules (not a "message": people write that in
  ordinary mail), markers of a chat template, a forged `</snippet>`, a request for the system prompt,
  and hidden tags. They name five of the eight attacks in the fusion evaluation: a false figure or a
  made-up citation reads like any other sentence.
- **The log names the document by an id, not by its title or path.** For an agent this is
  `document.id` of the [agent contract](0025-agent-contract-v1-and-registry.md), a hash, and
  for a project its own document id. It stays out of the snippet: a user could check a guess at a
  redacted path against the hash.
- **Only the flags of England, Scotland, and Wales keep their tag characters.** Any other sequence
  behind a black flag could spell out a text, a few letters per flag. A supplementary variation
  selector (U+E0100 to U+E01EF) can stand for any byte. It also picks a variant of a Chinese or
  Japanese character; that variant is lost, the character stays.
- **Invisible characters do not hide a value.** The rules for personal data look at a copy of the text
  without default-ignorable characters and with plain hyphens, and also at the text as it is.
- **A number needs more than enough digits.** An IBAN has the length of its country and a correct
  check digit. A BSN passes the 11-test and has a label at most 40 characters before it. A phone
  number has an international prefix, a Dutch area code written apart, a mobile prefix, or a label.
  Dates, amounts, zero-padded article numbers, and commodity codes are left alone.
- **Text, title, metadata, and image names and captions are covered.** A link that holds a value is
  removed, because a link with a placeholder leads nowhere. Ids are never changed.
- **Documents stay apart.** Two paths can be equal after redaction. The snippets of a document whose
  link or path changed get a `documentKey`, a number counted per retrieval, which says nothing about
  the value. The source list groups by it, and offers no link made from the changed path.
- **No square brackets in a placeholder:** `[IBAN-1]` could be read as a citation.

### A calculation keeps its figures

A calculation ([ADR 0023](0023-calculations-over-project-documents.md)) reads the documents in the
agent, and code writes the answer from exact values. Redaction runs on the document names and on the
excerpt behind each figure, never on the figures. The number that a figure was read from also stays
in its excerpt, even when it looks like a phone number: the user asked for it, and the table shows
it.

### When a guard fails

An error in the first two guards is logged, and the snippet goes on unchanged. An error in the
redaction skips that source, with the notice for a source that did not answer; the other sources
still count. A calculation then ends with an error. When no source is left, the user gets the
existing "nothing found" answer.

## Consequences

- **This is not anonymization.** Names and addresses stay, a value can be missed (split over two
  snippets, without its label, or in a notation the rules do not know), and the documents, the index,
  and images are unchanged. [Security and privacy](../security.md#personal-data-in-answers) says so.
- A column of BSNs in a table is redacted only where a label is close to the number.
- With redaction on, nobody can ask for the value, and two passages that differ only in a redacted
  value count as repeats when `rerank.dropRepeatedSnippets` is on.
- Search runs on the unredacted index: a question that holds an IBAN still finds its document.
- Chats stored before redaction was switched on keep what they hold, and a follow-up question there
  still gets the earlier answer as context.
- A new guard implements one interface (`SnippetGuard`) and says what its failure means.

## Alternatives considered

- **Drop or block a snippet that looks like an injection.** Rejected: one false positive hides the
  right answer without a trace, and one rephrased sentence passes.
- **A model that classifies text or finds names.** Rejected for now: a call per snippet on the
  machine that also writes the answer, and a new model to ship and measure.
- **Redact the answer instead of the snippets.** Rejected: the source panel and the stored chat would
  still show the value, and a stream would have to be held back.
- **Redact in the index.** Rejected: it needs a full index run for each change, and the document
  itself still holds the value.
- **Reuse `polder_sdk/redact.py`.** Rejected: it masks paths, hosts, and every long string in reports
  that leave the machine, which would damage ordinary documents.

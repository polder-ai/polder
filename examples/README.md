# Sample corpus

`examples/corpus/` holds eight short documents of an invented company, Kestrelbrook Software,
which makes a shift-scheduling app called Rotawick. The filesystem agent indexes this folder by
default (`agents/filesystem/config.example.yaml`), so a fresh checkout can answer a first
question with citations without any documents of your own.

Everything in it is fictional: the company, the product, the people and the figures. Any
resemblance to a real organization or product is coincidental. Hosts and
addresses use `example.com`, `*.example.test` and RFC 5737 ranges. The corpus is plain text on
purpose (Markdown, text and HTML), so it stays reviewable in a diff. This README sits next to the
corpus, not inside it, so it is not indexed.

To index your own folder instead, set `POLDER_FILESYSTEM_ROOT` to its absolute path.

To run these questions end to end, follow the
[first-answer tutorial](../docs/first-answer.md).

## Documents

| File | Language | What it holds |
|---|---|---|
| `onboarding-guide.md` | English | First weeks: laptop at 09:30, security course within 10 working days, two-month probation |
| `expense-policy.md` | English | Claim limits (meals EUR 25 per day), pre-approval above EUR 500, 30-day claim window |
| `oncall-runbook.md` | English | Weekly rotation, SEV1 acknowledged within 10 minutes, rollback procedure R-3 |
| `product-faq.txt` | English | 21-day trial, 250 staff per workspace, 120 API requests per minute |
| `security-incident-policy.html` | English | Report within 1 hour, triage within 4 hours, customer notice within 72 hours |
| `vergadernotulen-planning-q3.md` | Dutch | Release 4.2 on 14 October, EUR 18.000 pen-test budget, action items with deadlines |
| `verlofregeling.txt` | Dutch | 25 vacation days, request 2 weeks ahead, carried-over days expire on 1 April |
| `werkplek-faq.html` | Dutch | Home-working allowance EUR 2,15 per day, office 07:30 to 18:30, 12 parking spaces |

## Demo questions

| # | Question | Expected answer | Document |
|---|---|---|---|
| 1 | How quickly must the on-call engineer acknowledge a SEV1 page? | Within 10 minutes; after that the pager escalates to the secondary | `oncall-runbook.md` |
| 2 | Hoeveel mag ik per dag declareren aan maaltijden op zakenreis? (Dutch question, English document) | EUR 25 per day | `expense-policy.md` |
| 3 | Hoeveel vakantiedagen heb ik en wanneer vervallen meegenomen dagen? | 25 days per year for full-time; at most 5 carry over and expire on 1 April | `verlofregeling.txt` |
| 4 | How long is the Rotawick free trial and how many staff fit in one workspace? | 21 days; up to 250 staff members | `product-faq.txt` |
| 5 | What is the salary range for a senior engineer? | Not answerable: no document in the corpus mentions salaries. A good answer says it found nothing and does not guess | none |

A cited answer to questions 1 to 4 should name the document in the right-hand column. For
question 5 a grounded answer says that nothing relevant was found; an invented figure means the
answer is not based on the documents.

To ask all five several times and count cited, uncited, and abstained answers, run
`uv run python tools/eval_citations.py` (see the
[live citation check](../services/fusion/EVAL.md#live-quickstart-citation-check)).

Question 5 is what the fusion relevance gate is for: when the best rerank score of a question
stays below `fusion.minRerankScore` (`-5.0` in `polder.example.yaml`), Polder answers "No
information found in the sources." without citations and without asking the model. That threshold
was measured on one small Dutch corpus, not on these questions, and is not tuned for any domain:
re-measure it on your own corpus. When question 5 still gets an
answer that lists documents, compare the `best_rerank_score` field in the fusion log with the
threshold (see the [fusion README](../services/fusion/README.md#relevance-gate)).

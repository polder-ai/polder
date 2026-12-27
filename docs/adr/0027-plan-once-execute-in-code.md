# 0027. The model plans once, the code executes

- **Status:** Proposed
- **Date:** 2026-12-27

## Context

Some features use the model to decide what the code does next: which figure to compute, what to
search for, or which category a file belongs to. More of them are planned: query and model routing
([#302](https://github.com/polder-ai/polder/issues/302)) and agentic retrieval
([#438](https://github.com/polder-ai/polder/issues/438)).

A loop that asks the model after every step costs one inference call per step. On a local machine
those calls compete with the answers that users wait for. Each call is also another chance for a
wrong decision, or for text in a document to steer one. Calculations over project documents
([ADR 0023](0023-calculations-over-project-documents.md)) already avoid this: the model turns the
question into a request, and code computes the figures.

## Decision

**A model-driven feature asks the model for one plan. Code validates the plan, executes it, and
checks each step against a guard. The model is asked again only for a new decision, within a fixed
bound.**

- **One plan.** The model answers in a shape that a JSON schema constrains. Code parses and checks
  the whole answer before anything runs, also when the server was asked to enforce the schema.
- **Code executes.** A plan selects only among operations that the code already has. It gets no
  rights of its own: the caller's access rules apply to every step.
- **Guards are code.** Each step's result is checked by a rule, not by another model call.
- **Asking again.** The model is called again only when a guard fails or the input is new. The
  feature limits these calls with a bound from configuration. Falling back or refusing without
  asking again is always allowed. At the bound, the feature does one of the two; it never guesses.
- **Server failures.** A retry because the server did not answer is not a new decision. It has a
  bound of its own, and it does not repeat an answer that failed a guard.
- **Document text is data.** When it reaches the planning call, it cannot add operations or skip a
  check: only the validated plan steers the code.
- **Logs.** Every step logs ids, counts, and codes: never the question or document text, also not
  through a model answer that quotes them.

This applies to every new model-driven feature, including #302, #438, and any later agent loop.
Schema-constrained decoding ([#300](https://github.com/polder-ai/polder/issues/300)) is the way to
get the shape. Free-text answers, such as the synthesized answer, are out of scope.

## Existing cases

| Case | Plan, guard, and bound | Fit |
|---|---|---|
| Calculations (ADR 0023) | One call that sees only the question. Code checks the request, reads the documents, and computes. A failed guard refuses, or leaves a document out with a reason. The model is not asked again. | Follows the rule |
| Follow-up rewrite (`services/fusion/src/polder_fusion/rewrite.py`) | One call for a one-step plan: a search query. Fusion parses it and the gateway checks it. On failure, the question is searched as typed. | Follows the rule |
| Document classifier (`agents/filesystem/src/polder_agent_filesystem/classifier/`) | A keyword pass needs no model. A cache asks again only for new input. Code maps the answer onto the taxonomy. | In part |

The calculation's optional explanation (`projects.calculation.explain`, off by default) is a second
call. It writes free text about computed figures and decides nothing.

The classifier differs from the rule in three ways:

- The schema constrains the domain only with `classifier.structured_output`. The code default is
  off; the filesystem agent's `config.example.yaml` turns it on.
- An answer that is not JSON is asked again with a correction, and the transport retry repeats that
  pair. One file can cost up to eight calls in one run, and a file that failed is tried again in
  later runs, up to `classifier.max_failed_classifications`.
- Its logs name file paths and suggested domains, and debug logs can hold model output.

This ADR changes no code. Bringing the classifier in line is separate work.

## Consequences

- The number of model calls per request has a known upper limit.
- A feature can be tested offline with fixed plans, including a failed guard and the bound.
- Agentic retrieval needs an evidence check that code can run. Using the model as the judge after
  each search would need a new ADR.
- A feature gives up some flexibility: what the plan schema and the code do not cover ends in a
  fallback or a refusal.

## Alternatives considered

- **Ask the model after every step.** Rejected: it costs more calls, has no upper limit of its
  own, and puts each step's result into a prompt.
- **Let a second model call judge each step.** Rejected as the default: it costs the same calls, and
  text in a document could steer the judge.
- **No rule, decide per feature.** Rejected: each new loop would settle bounds and logging again.

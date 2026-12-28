# 0030. Commands in the chat box

- **Status:** Proposed
- **Date:** 2026-12-27

## Context

A chat question goes to every source that the user's role grants. A user who knows where the answer
is cannot say so, and the actions of the chat (a calculation, an incognito chat) each have their
own button. [#480](https://github.com/polder-ai/polder/issues/480) asks for two prefixes in the
chat box: `@` picks where to look, `/` picks what to do.

Two things make this more than a menu:

- **A pick is a restriction.** A gateway that ignores a pick it does not know answers from more
  sources than the user asked for, and the user cannot see that. The same lesson as `AskRequest` in
  [ADR 0024](0024-files-in-a-saved-conversation.md).
- **The set of sources is open.** Agents come from manifests
  ([ADR 0025](0025-agent-contract-v1-and-registry.md)), so a third-party agent can have an id that
  reads as a built-in source, such as `documents`.

## Decision

**The gateway owns the list of commands and checks every pick. The web app turns a typed prefix
into request fields. A pick that cannot be honored is refused; it never widens the search.**

### The registry

`GET /api/commands` lists the commands for the current user, with `Cache-Control: no-store`. Each
has an id, its names, aliases, description, and example in English and Dutch, and whether the user
can use it now.

| Command | English | Dutch |
|---|---|---|
| The shared documents | `@documents` (`@files`, `@filesystem`) | `@documenten` (`@bestanden`) |
| Confluence | `@confluence` | `@confluence` |
| Jira | `@jira` | `@jira` |
| The files of the chat | `@chat-files` | `@chatbestanden` |
| Calculate over a project | `/calculate` | `/bereken` (`/berekenen`) |
| Start an incognito chat | `/incognito` | `/incognito` |
| Index again, with the failed files | `/retry-failed` | `/opnieuw-proberen` |
| List every command | `/help` (`/info`) | `/hulp` (`/info`) |

- **Names of both languages always work**, whatever the language of the page. Within one prefix no
  two commands share a name.
- **Another agent is typed by its id.** Its display name works too, as one word (`Team wiki` is
  `@team-wiki`), unless that is taken.
- **A built-in name wins a collision**, also while that built-in agent is off. An agent with the id
  `files` is typed as `@agent-files`, and the gateway logs a warning at startup. The pick in the
  request stays the agent's id.
- **Nothing is hidden.** A command that the user cannot use is listed with the reason, so that
  `/help` can explain it. Source names are no secret: the capabilities route already lists the
  enabled agents to every user.

The first reason that applies is given:

| Reason | Meaning | Effect |
|---|---|---|
| `projects_off`, `calculation_off`, `incognito_off`, `single_user_only` | Switched off, or not possible on this installation | Blocks |
| `role` | The user's role does not grant it | Blocks |
| `agent_unavailable`, `model_unavailable` | The service does not answer now | Warns only |

The last two only warn because they can be out of date: the gateway keeps the health of a service
for 15 seconds (5 after a failure). Fusion asks its inference server at that moment, so the answer
does not depend on when the last question came.

### Picks

`AskRequest.picks` holds agent ids and `conversation`, the files of the chat. The gateway searches
exactly these. It searches the chat's files only when they are picked, or when nothing is.

Every check runs before the first byte of the answer stream and before anything is stored:

| Request | Answer |
|---|---|
| An unknown name, an empty list, or `picks` with `sources` | 400 `invalid_request`, `field` `picks` |
| `picks` with `projectId` | 400 `project_sources_conflict` |
| A source the role does not grant | 403 `source_not_granted` |
| `conversation` without the `documents` feature | 403 `feature_not_granted` |
| `conversation` in a chat without files | 409 `source_pick_unavailable` |
| `conversation` on `POST /api/ask`, which never searches chat files | 400 `invalid_request` |
| Any pick but `conversation` in an incognito session | 400 `invalid_request` |

A chat of another user gets the same 409 as a chat without files, so the answer does not tell that
the chat exists.

- **One refused pick refuses the question**, also next to picks that are allowed.
- **The gateway never reads a prefix from the question.** A question that starts with `@jira` and
  has no `picks` is searched as typed. The web app removes the prefix before it sends the question,
  and does not send one that starts with a name that is nearly a command: as text it would search
  every source. That is a typing error (`@jir`), a whole name with the other prefix (`/jira`), and a
  name with an ending (`@jira's issues`). The last is not taken as a pick, because the rest of the
  question would lose a word; the user chooses.
- **The list is a hint.** The gateway does not trust it: the question routes and the action's own
  route check each request again.
- **Picks are stored with the question** ([#458](https://github.com/polder-ai/polder/issues/458)),
  so a retry asks the same thing. A retry passes the same checks, with the role the user has then.

### Actions

An action adds no route. `/calculate` is `mode: calculate` with a project
([ADR 0023](0023-calculations-over-project-documents.md)), `/incognito` starts a session
([ADR 0020](0020-upload-targets-and-incognito-sessions.md)), and `/retry-failed` is
`POST /api/setup/index` with `retryFailed`. That route exists only without sign-in, so with OIDC
the command is `single_user_only` for everyone.

## Consequences

- A new agent gets a command without a change in the gateway or the web app.
- A client that sends `picks` to a gateway from before this ADR gets an answer from every source,
  because that gateway ignores the field. The web app therefore sends picks only when
  `GET /api/commands` exists, and else refuses a question that still has them.
- A question that names a source without the menu, such as "what does Jira say", is not a pick.
  Routing by meaning is [#302](https://github.com/polder-ai/polder/issues/302).
- The answer still gets the earlier turns of the chat as context, whatever sources those came from.
  A pick restricts the search, not the memory of the chat.
- Loading the menu can wait for a service that hangs: at most 2 seconds for a health check, and up
  to 5 for the project status of the filesystem agent.

## Alternatives considered

- **Parse the prefix in the gateway.** Rejected: a question that happens to start with `@` or `/`
  would change meaning, and every client would inherit the rule.
- **Use `sources` for picks.** Rejected: `sources` has no value for the chat's files, and with it
  the chat's files are still searched.
- **Drop a refused pick and search the rest.** Rejected: the user would read an answer from other
  sources as if it came from the picked one.
- **A project as a source (`@project-name`).** Left out: a project question searches no agent, and
  the project selector stays the one place to choose it.
- **List only what the user can use.** Rejected: `/help` could then not say why a command is
  missing.

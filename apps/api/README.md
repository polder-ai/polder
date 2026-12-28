# @polder-ai/api: NestJS API gateway

The gateway serves the local-first path only: it fans a question out to the configured agents
(file shares, wiki, issue tracker), reranks the hits, and streams a cited answer from the local
fusion service. It also owns threads, document analysis, the media proxy, OIDC sign-in through
Keycloak, and roles and permissions. Nothing in this package calls a hosted LLM provider or an
analytics service.

## Quickstart

```bash
pnpm --filter @polder-ai/api dev
```

With no `polder.yaml`, the gateway reads `polder.example.yaml` from the project root (with a
warning) and starts on `http://127.0.0.1:3000` in anonymous single-user mode: no sign-in, one
browser-chosen identity, loopback only.

On Windows, set `POLDER_PYTHON` to Polder's own Python before you start the gateway with `dev` or
`start` (`polder start` sets it through `tools/run-all.py`). The gateway starts no other program
to create its data folders private to you and to write and check the admin token file:

```powershell
uv sync                                                  # once, in the repository root
$env:POLDER_PYTHON = "$PWD\.venv\Scripts\python.exe"     # an absolute path with a drive letter
pnpm --filter @polder-ai/api dev
```

Without it the gateway does not open the threads database in a folder it has to create (the
boot stops with a `SECURITY:` error; set `persistence.allowUnlimitedDataFolder: true` to open it
anyway in a folder with the permissions of the folder above), keeps the admin token in memory,
and logs a `SECURITY:` warning that it cannot check an existing data folder. See
[Where the token lives](../../docs/operations/settings.md#where-the-token-lives).

## Configuration

The gateway reads the shared platform file with the same rules as the Python SDK:

1. `POLDER_CONFIG`, when set (a missing file is an error);
2. otherwise `polder.yaml` in the project root: `POLDER_ROOT`, else the nearest ancestor of the
   working directory that contains `profiles/`, `polder.yaml` or `polder.example.yaml`, else the
   working directory;
3. otherwise `polder.example.yaml` there, with a warning.

It owns the sections `api`, `agents`, `threads`, `identity`, `rateLimit`, `observability`,
`persistence`, `media`, `access`, `projects`, `branding` and `settings`; in them an unknown key or
an invalid value stops the boot.
From `web`, `fusion`, `rerank` and `documentTools` it reads only the address and shared limits
(the owners validate the rest). It also reads the top-level `language` (`en` or `nl`, default
`en`), which it shares with fusion: the gateway writes its fixed answers in it, such as the
`no_results` answer when no agent found anything. The `answerCode` on those answers does not
change, and the web app shows its own text for it. Relative paths resolve against the project root.
`polder.example.yaml` documents every key with its default.

The top-level `assistant` section, which fusion reads too, names the assistant: `name` (default
`Berta`; after NFC normalization 1 to 24 letters, digits, spaces, and `. ' -`, starting with a
letter or digit, so no markup, newlines, or invisible characters) and `gender` (`female`, `male`,
or `neutral`, default `female`). An invalid value stops the boot with the file path, like
`language`. The gender is validated only: it never reaches a prompt, and texts name the assistant
instead of using a pronoun.

- A question that asks who the assistant is, such as "what is your name?", "who are you?",
  "hoe heet je?", or "wie ben je?" (the whole question, in any case and with any closing
  punctuation, optionally after a greeting; see `src/common/assistant-intent.ts`), is answered
  before retrieval with `answerCode: 'identity'`: "My name is Berta. I answer questions from your
  documents and cite the source." in the platform `language`. It has no citations, is never
  `uncited`, is stored with the thread like any answer, and works on `/api/ask` and
  `/api/chat/stream`. A question that only contains such words ("what is the name of the
  policy?") goes to retrieval as before.
- Every fusion request carries the name as `persona`, so fusion's prompt introduces the assistant
  by it; `GET /api/config/capabilities` returns it as `assistantName` for the web app. While an
  admin has saved a language (see [Runtime settings](#runtime-settings)), the request also carries
  it as `language`.

### Runtime settings

An admin can change some settings in the web app (Administration → Settings) without a restart
(ADR 0011). The gateway stores them as overrides in the `app_settings` table of its database
(migration 000010); the effective value of a key is its override, else `polder.yaml`, else the
code default:

| Key                                               | `polder.yaml` default             | Rule                         |
| ------------------------------------------------- | --------------------------------- | ---------------------------- |
| `branding.productName`                            | `branding.productName`, Polder AI | 1 to 60 characters, one line |
| `branding.colors.{light,dark}.{accent,secondary}` | `branding.colors.*`               | `#rrggbb`                    |
| `branding.mascot`                                 | `branding.mascot`, on             | `true` or `false`            |
| `assistant.name`, `assistant.gender`              | the `assistant` section           | as in the section            |
| `language`                                        | top-level `language`              | `en` or `nl`                 |
| `projects.maxFileSizeMb`                          | `projects.maxFileSizeMb`, 25      | a whole number, 1 to 100     |
| `feedback.enabled`                                | `feedback.enabled`, off           | `true` or `false`            |

- The gateway reads the effective language and assistant per request, so the identity answer, the
  fixed answers and fusion's `persona` follow a change at once. While a language is saved, the
  gateway also sends it with every fusion request as `language`, so fusion's prompt, its "nothing
  found" answer and its uncited check follow it without a restart, and it wins over
  `fusion.language`. Without a saved language the field is left out and fusion uses its own.
- `GET /api/branding` is public: the product name, the colors, the assistant's name and whether
  the web app shows the mascot (`mascot`), nothing else. The web app loads it at startup, with
  `public/branding.json` as the fallback.
- `GET /api/settings` and `PUT /api/settings` are for admins. `PUT` takes a partial update by
  key (`{"branding.productName": "Acme Docs", "language": null}`; `null` removes the override).
  An invalid value is a 400 `invalid` with `fieldErrors` per key, and nothing is written. Every
  change writes an audit row (`access_audit_log`, `target_type` `settings`) in the same
  transaction; the access change log does not list these rows.
- `settings.locked: true` in `polder.yaml` makes every `PUT` a 409 `locked` and the web form
  read-only, for installations whose configuration is managed elsewhere.
- These routes, `/api/access-admin/*`, `/admin/claim` and `/admin/logout` accept only a `Host`
  of `127.0.0.1`, `localhost` or `[::1]` with `api.port` (with sign-in on and `api.publicUrl`
  set, that host too), and an `Origin`, when sent, that is the gateway's own. The origins of
  `api.corsOrigins` count only while the gateway does not serve the web app (dev mode). Anything
  else is a 403 `untrusted_request`. Admin writes take JSON only (415 otherwise).
- `api.corsOrigins` is empty by default: the gateway serves the web app on its own origin.
  `run-all --dev` sets `POLDER_API_CORS_ORIGINS` for the `ng serve` dev server on :4200 and
  points `POLDER_API_WEB_ROOT` at a folder without a build, so the gateway is an API only.

### Example questions on the start screen

`GET /api/suggestions` answers with the topics the web app builds its example questions from:
what each agent with the `topics` capability says its shards are about (`GET /v1/topics`, ADR
0025). It holds labels only, no document counts, shard keys or titles.

- A user sees topics of the sources their role grants, and none without local questions. The
  gateway caches per agent (60 seconds, 5 after a failure) and applies the role to every request.
- The sources take turns, at most 12 topics. An agent that is down, slow (3 seconds) or older
  than this route adds nothing; with no topics the web app shows no example questions.
- A label that is not one printable line of at most 60 characters, or holds `{{` or `}}`, is
  dropped. The log gets the number, never the label.

### Commands and picked sources

`GET /api/commands` lists the `@` sources and `/` actions of the chat box for the current user, with
their English and Dutch names, an example, and why a command cannot be used now ([ADR
0030](../../docs/adr/0030-chat-commands.md)).

- It is a hint for the menu. The question routes check every pick again.
- The health of an agent and of the answer model is cached per service (15 seconds, 5 after a
  failure). `agent_unavailable` and `model_unavailable` are warnings; every other reason blocks.
- An agent whose id is a name of a built-in source, such as `files`, is typed as `@agent-files`. The
  gateway logs a warning about it at startup.

A question with `picks` searches exactly those sources:

```json
{ "question": "What did we decide on the release date?", "picks": ["jira", "confluence"] }
```

- A pick is the `id` of a source in the list: an agent id, or `conversation` for the files of the
  chat (`POST /api/chat/stream`) or of the incognito session.
- A pick the gateway cannot honor refuses the question, before the stream starts and before anything
  is stored. It never searches the other sources instead.
- The gateway does not read a prefix from the question: `@jira` in the text is only text.

### Feedback on answers

With `feedback.enabled` (a runtime setting, off by default) users can rate the answers in their saved
chats ([ADR 0031](../../docs/adr/0031-answer-feedback.md)). While it is off, every route below
answers 404 `feedback_disabled`.

- `PUT /api/threads/:threadId/messages/:messageId/feedback` stores the rating of the chat's owner:
  `{ "rating": "down", "reason": "wrong_source", "shared": false }`. `shared` is required, and
  `reason` goes with `down` only. `DELETE` removes it. Another user gets the 404 of an answer that
  does not exist.
- `shared: true` is a 400 for an answer that cannot be shared, such as one from a project.
- `GET /api/feedback` lists the shared ratings for an admin, without the user, the chat, or the
  answer. `POST /api/feedback/export` turns the chosen ones into a question set for
  `tools/eval_citations.py`, and `DELETE /api/feedback/:id` takes one off the list.

### Admin in single-user mode

With sign-in off there is no admin group, so the gateway makes its own proof: a per-installation
admin token, 32 random bytes (base64url). Single-user mode is for a single-user machine: whoever
can read the token is the admin, of these settings and of roles and permissions alike.

- It lives in the file `admin-token` in `POLDER_DATA_DIR` when that is set, else next to the
  threads database (`threads.databasePath`, so `data/admin-token` by default; `data/` is
  gitignored). The gateway creates it at the first start with mode 0600. On Windows, Polder's
  own Python (`POLDER_PYTHON`, see [Quickstart](#quickstart)) writes it, owner-only from the
  moment it exists, in a folder it creates private to you, and checks an existing one; without
  that Python the token lives in memory for that run, with a `SECURITY:` warning. It opens an
  existing file with `O_NOFOLLOW` and refuses one owned by another user. `POLDER_ADMIN_TOKEN`
  replaces the file: at least 32 characters, each a letter, a digit, `_` or `-`.
- The token never leaves the file: not in a URL, not in a log. On a loopback bind the gateway
  logs where it lives, once at startup: "admin token: _path_; run `python3 tools/admin-url.py`
  for a sign-in link" (in an installed Polder, whose root has `bundle.json`, the line says to
  start Polder again with `Polder.command` or `Polder.cmd` instead). That stdlib-only tool reads
  the token with the same rule and prints `http(s)://127.0.0.1:<api.port>/admin/claim?code=…`
  to stdout: a claim code
  `v1.<iat>.<nonce>.<HMAC-SHA256(token, "claim|iat|nonce")>`, valid for five minutes
  (`CLAIM_CODE_TTL_S`) and once (the gateway remembers used nonces until they expire).
  `https` when `api.tls` is set or `identity.requireHttps` is on.
- Opening that link (in the browser that runs the web app) sets the `polder_admin` cookie
  (HttpOnly, SameSite=Strict, Secure on HTTPS; an HMAC-signed epoch and issue time, valid for
  `settings.adminSessionMaxAgeMs`, default 12 hours) and redirects (303) to the web app: `/` on
  the gateway's own origin when it serves the built app (`api.webRoot`), else the dev server on
  `web.port`. `/admin/claim` is a gateway path, so the app's fallback never shadows it. An
  invalid, expired or used code is a 403 `admin_required` that says which, and how to get a new
  link: the tool in a checkout, the launcher in an installed Polder.
- `POST /admin/logout` (the Settings page's "Sign out") raises the revocation epoch, stored as
  the internal `app_settings` row `admin.sessionEpoch`, which ends every admin session also
  across restarts, and clears the cookie.
- The `RoleGuard` treats a valid cookie as admin for `@RequireAdmin()` routes, and
  `GET /api/config/capabilities` says `admin: true`, which shows the web app's admin entry. The
  audit records this admin as `local-admin`, never by the client's user id.
- The request log censors claim codes, `token` and `code` query parameters (by their decoded
  name) and a redirect's Location. With `identity.requireHttps`, a request over http that carries
  such a parameter, or the claim path, gets a 400 instead of a redirect.
- Rotate the token by deleting the file and restarting the gateway: every admin cookie becomes
  invalid with it.
- With sign-in on, the admin group decides as before: no token is created, the claim route
  answers 404, and the cookie is ignored.

- `${VAR}` and `${VAR:-default}` references are resolved per section; an unset variable without
  a default is a startup error.
- Environment variables win over the file: `POLDER_<SECTION>_<KEY>`, with one more `_<KEY>` per
  nesting level, for example `POLDER_API_PORT`, `POLDER_FUSION_PORT` (the variable the fusion
  service reads too), `POLDER_IDENTITY_KEYCLOAK_ISSUER` or `POLDER_ASSISTANT_NAME`. A top-level
  key has no section: `POLDER_LANGUAGE`. Lists are JSON arrays.

| Variable                        | Purpose                                                                            |
| ------------------------------- | ---------------------------------------------------------------------------------- |
| `POLDER_CONFIG`, `POLDER_ROOT`  | Which file to read, and the root for relative paths                                |
| `POLDER_MODE`                   | `dev` (default) or `prod`: the `identity.keycloakProd` overlay and `api.publicUrl` |
| `POLDER_LOG_LEVEL`              | Log level; wins over `api.logLevel`                                                |
| `POLDER_SESSION_SECRET`         | Session signing key, at least 32 characters; required in prod mode                 |
| `POLDER_DATA_DIR`               | Directory of the single-user admin token file (default: next to the threads DB)    |
| `POLDER_ADMIN_TOKEN`            | Single-user admin token instead of the file, at least 32 characters                |
| `POLDER_KEYCLOAK_CLIENT_SECRET` | OIDC client secret (the name is `identity.keycloak.clientSecretEnv`)               |
| `POLDER_DOCUMENT_TOOLS_TOKEN`   | Token for document-tools, set by run-all; read once at startup, then unset         |

## Security defaults

- A non-loopback `api.host` requires `api.tls`; anonymous identity is refused on any
  non-loopback host.
- The session is our own HS256 JWT in an HTTP-only cookie (`polder_session`); the sign-in checks
  state, PKCE and the id_token nonce, and verifies tokens against the provider's JWKS.
- `GET /api/auth/me` returns the first name (`givenName`) only from the `given_name` claim, when
  that is one printable line of at most 40 characters; it is never derived from `name`. When the
  session cookie would not fit with it, the gateway signs the user in without it.
- Group names for the sign-in gate, admin access and custom roles come from config
  (`identity.keycloak.requiredGroup`, `adminGroup`, `access.roleGroupPrefixes`).
- Cookies, authorization headers (`Authorization`, `Proxy-Authorization`, `X-API-Key`) and the
  anonymous identity header `X-User-Id` are redacted from the request log, and so are `token` and
  `code` query parameters and the whole query of the admin sign-in link.
- Successful `GET /healthz` probes (the web app polls it) log at debug, so `polder logs` stays
  readable; set `POLDER_LOG_LEVEL=debug` to see them. A failed probe still logs at info.
- Single-user mode has no admin until someone opens a one-time sign-in link made from the admin
  token; the admin routes check the `Host` and `Origin` headers against DNS rebinding and
  cross-site requests.

## Errors the web app shows

| Status                 | Body `code`                                              | Meaning                                          |
| ---------------------- | -------------------------------------------------------- | ------------------------------------------------ |
| 302 to `/?auth_error=` | `forbidden`, `failed`, `cancelled`                       | Sign-in callback outcome                         |
| 401                    | `session_missing`, `session_invalid`, `session_outdated` | Sign in (again); `/api/auth/me` adds `autoLogin` |
| 403                    | `group_required`, `admin_not_configured`                 | Signed in, but no access                         |
| 403                    | `admin_required`                                         | Single-user mode without the admin cookie        |
| 403                    | `untrusted_request`                                      | Settings route with a foreign `Host` or `Origin` |
| 400                    | `invalid_request` (`field` `picks`)                      | A pick that is unknown, or next to `sources`     |
| 400                    | `project_sources_conflict`                               | `picks` or `sources` next to a project           |
| 403                    | `source_not_granted`                                     | The role does not grant a picked source          |
| 409                    | `source_pick_unavailable`                                | The chat has no files to search                  |
| 404                    | `feedback_disabled`, `feedback_message_not_found`        | Ratings are off, or there is no such answer      |
| 400, 409               | `invalid` (with `fieldErrors`), `locked`                 | `PUT /api/settings` refused                      |
| 429                    | `rate_limited`                                           | Too many requests; honor `Retry-After`           |
| 429                    | `fusion_busy`                                            | The answer model is busy; honor `Retry-After`    |
| 429                    | `calculation_busy`                                       | Another calculation runs; honor `Retry-After`    |

## Endpoints (summary)

| Method                           | Path                          | Purpose                                                  |
| -------------------------------- | ----------------------------- | -------------------------------------------------------- |
| `POST`                           | `/api/ask`                    | Synchronous question over the agents                     |
| `POST`                           | `/api/chat/stream`            | The same question as a Server-Sent Events stream         |
| `GET`, `POST`, `PATCH`, `DELETE` | `/api/threads/*`              | Thread history of the current user                       |
| `GET`, `POST`                    | `/api/documents/*`            | Document tools (local service)                           |
| `GET`, `POST`, `PATCH`, `DELETE` | `/api/projects/*`             | Private projects, indexed by the filesystem agent        |
| `GET`                            | `/api/media/:source/:mediaId` | Images referenced by hits, proxied from the owning agent |
| `GET`                            | `/api/config/capabilities`    | The assistant's name and the current user's access       |
| `GET`                            | `/api/suggestions`            | Topics for the example questions, per user               |
| `GET`                            | `/api/commands`               | Commands of the chat box, per user                       |
| `GET`                            | `/api/branding`               | Product name, colors, assistant name, mascot (public)    |
| `GET`, `PUT`                     | `/api/settings`               | Runtime settings (admins only)                           |
| `GET`, `POST`, `DELETE`          | `/api/feedback/*`             | Shared ratings and their export (admins only)            |
| `GET`                            | `/api/index/status`           | Indexing progress and indexed folders (admins only)      |
| `GET`                            | `/admin/claim?code=…`         | Single-user admin sign-in: sets `polder_admin`           |
| `POST`                           | `/admin/logout`               | Single-user admin sign-out: ends every admin session     |
| `GET`                            | `/api/whoami`                 | The current user id (anonymous single-user identity)     |
| `*`                              | `/api/access-admin/*`         | Roles and permissions (admin group only)                 |
| `*`                              | `/api/auth/*`                 | OIDC sign-in, BFF pattern (when enabled)                 |
| `GET`                            | `/healthz`                    | Liveness and version                                     |

An answer on `/api/chat/stream` ends when its connection closes: with Stop, by closing or reloading
the tab, or by switching to another chat. The gateway then ends the searches, the model call, or the
calculation. The part of an answer that was already written is stored in the thread, marked as
interrupted; a stopped calculation stores no answer. Incognito questions end the same way, and store
nothing.

## Migrations

On first run (or after a pull):

```bash
pnpm --filter @polder-ai/api migration:run
```

With `persistence.autoMigrate` (the default) the API applies pending migrations at boot. The
chain is never renumbered: a migration whose work is no longer needed keeps its slot with an
empty `up()`, so every database records the same names. Migration 000008 gives the two system
roles the English labels "Administrator" and "Standard" where they still carry an older label;
the seed is keyed by role kind, so no duplicate roles appear. Migration 000009 adds
`messages.uncited` (default 0), so an answer fusion could not link to a source keeps its note
after a reload; existing answers stay unmarked. Migration 000010 adds the empty `app_settings`
table of the runtime settings; its `down` drops the table and every override. Migration 000011
drops tables that no code uses, if present, so every database ends with the same schema.

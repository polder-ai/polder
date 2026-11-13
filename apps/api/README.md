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

## Configuration

The gateway reads the shared platform file with the same rules as the Python SDK:

1. `POLDER_CONFIG`, when set (a missing file is an error);
2. otherwise `polder.yaml` in the project root: `POLDER_ROOT`, else the nearest ancestor of the
   working directory that contains `profiles/`, `polder.yaml` or `polder.example.yaml`, else the
   working directory;
3. otherwise `polder.example.yaml` there, with a warning.

It owns the sections `api`, `agents`, `threads`, `identity`, `rateLimit`, `observability`,
`persistence`, `media` and `access`; in them an unknown key or an invalid value stops the boot.
From `web`, `fusion`, `rerank` and `documentTools` it reads only the address and shared limits
(the owners validate the rest). It also reads the top-level `language` (`en` or `nl`, default
`en`), which it shares with fusion: the gateway writes its fixed answers in it, such as the
`no_results` answer when no agent found anything. The `answerCode` on those answers does not
change, and the web app shows its own text for it. Relative paths resolve against the project root.
`polder.example.yaml` documents every key with its default.

- `${VAR}` and `${VAR:-default}` references are resolved per section; an unset variable without
  a default is a startup error.
- Environment variables win over the file: `POLDER_<SECTION>_<KEY>`, with one more `_<KEY>` per
  nesting level, for example `POLDER_API_PORT`, `POLDER_FUSION_PORT` (the variable the fusion
  service reads too) or `POLDER_IDENTITY_KEYCLOAK_ISSUER`. A top-level key has no section:
  `POLDER_LANGUAGE`. Lists are JSON arrays.

| Variable                        | Purpose                                                                            |
| ------------------------------- | ---------------------------------------------------------------------------------- |
| `POLDER_CONFIG`, `POLDER_ROOT`  | Which file to read, and the root for relative paths                                |
| `POLDER_MODE`                   | `dev` (default) or `prod`: the `identity.keycloakProd` overlay and `api.publicUrl` |
| `POLDER_LOG_LEVEL`              | Log level; wins over `api.logLevel`                                                |
| `POLDER_SESSION_SECRET`         | Session signing key, at least 32 characters; required in prod mode                 |
| `POLDER_KEYCLOAK_CLIENT_SECRET` | OIDC client secret (the name is `identity.keycloak.clientSecretEnv`)               |

## Security defaults

- A non-loopback `api.host` requires `api.tls`; anonymous identity is refused on any
  non-loopback host.
- The session is our own HS256 JWT in an HTTP-only cookie (`polder_session`); the sign-in checks
  state, PKCE and the id_token nonce, and verifies tokens against the provider's JWKS.
- Group names for the sign-in gate, admin access and custom roles come from config
  (`identity.keycloak.requiredGroup`, `adminGroup`, `access.roleGroupPrefixes`).
- Cookies and authorization headers are redacted from the request log.

## Errors the web app shows

| Status                 | Body `code`                                              | Meaning                                          |
| ---------------------- | -------------------------------------------------------- | ------------------------------------------------ |
| 302 to `/?auth_error=` | `forbidden`, `failed`, `cancelled`                       | Sign-in callback outcome                         |
| 401                    | `session_missing`, `session_invalid`, `session_outdated` | Sign in (again); `/api/auth/me` adds `autoLogin` |
| 403                    | `group_required`, `admin_not_configured`                 | Signed in, but no access                         |
| 429                    | `rate_limited`                                           | Too many requests; honor `Retry-After`           |

## Endpoints (summary)

| Method                           | Path                          | Purpose                                                  |
| -------------------------------- | ----------------------------- | -------------------------------------------------------- |
| `POST`                           | `/api/ask`                    | Synchronous question over the agents                     |
| `POST`                           | `/api/chat/stream`            | The same question as a Server-Sent Events stream         |
| `GET`, `POST`, `PATCH`, `DELETE` | `/api/threads/*`              | Thread history of the current user                       |
| `GET`, `POST`                    | `/api/documents/*`            | Document tools (local service)                           |
| `GET`                            | `/api/media/:source/:mediaId` | Images referenced by hits, proxied from the owning agent |
| `GET`                            | `/api/config/capabilities`    | The effective access of the current user                 |
| `GET`                            | `/api/whoami`                 | The current user id (anonymous single-user identity)     |
| `*`                              | `/api/access-admin/*`         | Roles and permissions (admin group only)                 |
| `*`                              | `/api/auth/*`                 | OIDC sign-in, BFF pattern (when enabled)                 |
| `GET`                            | `/healthz`                    | Liveness and version                                     |

## Migrations

On first run (or after a pull):

```bash
pnpm --filter @polder-ai/api migration:run
```

With `persistence.autoMigrate` (the default) the API applies pending migrations at boot. Every
migration stays in the chain, including those that created tables of features that no longer
exist: existing databases upgrade without losing rows, and a fresh install gets the same schema.
Migration 000008 renames the system roles that earlier releases seeded with Dutch labels to
"Administrator" and "Standard"; the seed is keyed by role kind, so no duplicate roles appear.
Migration 000009 adds `messages.uncited` (default 0), so an answer fusion could not link to a
source keeps its note after a reload; existing answers stay unmarked.

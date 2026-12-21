# 0011. Settings store and local administrator

- **Status:** Proposed
- **Date:** 2026-11-13

## Context

All configuration is read from YAML at startup: `polder.yaml` for the platform and
`agents/<id>/config.yaml` per agent. Branding comes from a static file,
`apps/web/public/branding.json`. Nothing in the app can change a setting, so a setup wizard or a
settings page has nowhere to write.

Who may change settings is also open. With OIDC turned on, the gateway's role guard requires the
administrator group (`apps/api/src/auth/role.guard.ts`). In the local single-user mode there is no
login: identity is an anonymous cookie on loopback (`apps/api/src/app.module.ts`,
`apps/api/src/config/configuration.ts`). Any process or web page that can reach the loopback port
could then change the product name, the logo, or the assistant name, which is text that ends up in
the prompt ([ADR 0013](0013-assistant-persona.md)). Two browser attacks matter here: cross-site
request forgery from another site the user visits, and DNS rebinding, where a hostile domain
resolves to `127.0.0.1`.

The gateway already uses SQLite through TypeORM with migrations (`threads.databasePath` in
`polder.example.yaml`).

## Decision

**Storage:**

- A new `app_settings` table in the gateway database stores settings that the app may change at
  runtime: branding ([ADR 0012](0012-branding-and-theme-contract.md)) and the assistant persona
  ([ADR 0013](0013-assistant-persona.md)). A migration creates it. Each key has a schema, and the
  gateway validates every write.
- `polder.yaml` provides the defaults (`branding.*`, `assistant.*`) and a lock,
  `settings.locked`. When the lock is on, the YAML values win and the settings page is read-only.
  That suits managed deployments that keep configuration in files.
- A missing or invalid stored value falls back to the default for that field only.
- Reading branding is public (`GET /api/branding`), because the UI needs it before anyone logs in.

**Who may write:**

- **OIDC mode:** members of the administrator group, as today.
- **Single-user mode:** only the holder of the **local administrator token**:
  - The launcher creates one random token per installation and stores it in the data directory
    ([ADR 0007](0007-per-user-data-directory.md)), readable by the current user only.
  - To open the settings, the launcher opens a one-time URL on `127.0.0.1`. The gateway exchanges
    it for an `HttpOnly` cookie with `SameSite=Strict`, invalidates the URL, and redirects to a
    clean address, so the token does not stay in the browser history.
  - The gateway accepts a write only when the `Host` header names the loopback address and port it
    listens on, and the `Origin` header, when present, matches it.
  - The launcher can issue a new one-time URL at any time. In a checkout, the supervisor does the
    same and prints the URL.

**Validation in three layers:** the web app, the gateway, and, for persona fields, the fusion
service each validate what they receive.

## Consequences

- The wizard and the settings page can save without a restart for branding and the persona.
  Settings that change processes, such as the profile, still take effect on the next start.
- Branding and persona become a write path and a route into the prompt. Both changes get a
  security review.
- Someone with access to the user's account can read the token file. That is the same trust
  boundary as the data itself, and we accept it.
- A user who closes the browser keeps access while the cookie lives. A new browser needs a new
  one-time URL from the launcher.
- Backups of the gateway database now include settings. Moving `polder.yaml` alone no longer
  moves every setting; the docs say so.
- New gateway endpoints and shared types: `AppSettings`, `/api/settings`, `/api/branding`. All are
  additive.

## Alternatives considered

- **Anyone on loopback may change settings.** Simplest, but any local process, and any web page
  that gets past the browser's loopback checks, could rebrand the app or inject text into the
  persona. Rejected.
- **Settings only in YAML.** Safe and simple, but requires a text editor and a restart, which a
  non-developer cannot be expected to do. Kept as the locked mode.
- **A shared JSON file that both the UI and the services write.** Rejected: file-level coupling
  and races between writers.
- **A password that the user sets in the wizard.** Adds a credential the user can forget and that
  we would have to store and reset. Rejected for the single-user desktop; the launcher already
  proves the user owns the installation.

## Amendments

**Amendment (2026-11, issue #48).** The one-time URL may carry `next`, the page of the web app to
open after the sign-in, so the launcher can send the user straight to the setup wizard. The
gateway follows `next` only when it exactly matches an entry of an allow-list in code (today only
`/setup`), and always on its own origin or, in development, on the web app's dev server on the
same loopback host. Any other value, including another origin, a protocol-relative URL, or a path
with a query, opens the start page instead. The sign-in link is therefore never an open redirect.

**Amendment (2026-11, issue #124).** The platform `language` is a runtime setting as well. While an
admin has saved one, the gateway sends it with every fusion request as the optional `language`
field of `FusionRequest`. Fusion uses that catalog for the system prompt, the abstain answer, and
the uncited check, for that request only. Without the field, fusion keeps its configured language
(`fusion.language`, else the top-level `language`, else `en`; issue #461: the gateway refuses to
start when `fusion.language` differs from the top-level `language`). A saved language therefore wins over
`fusion.language`, as any stored override wins over `polder.yaml`, and a change applies without
restarting fusion. This holds while `settings.locked` is on as well: a language saved before
locking keeps reaching fusion until it is reset. The field is a closed set (`en`, `nl`: the catalogs fusion ships), and fusion
answers any other value with 422. A request can only select a shipped catalog; it never carries
text into the prompt.

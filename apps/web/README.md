# @polder-ai/web: Angular web app

The Polder web app: chat over the local agents with cited answers, document analysis, and the
access administration (roles, change log). Angular 22 with standalone components, signals,
zoneless change detection and OnPush. It talks to the API gateway (`apps/api`) and loads nothing
from third parties.

## Quickstart

```bash
pnpm --filter @polder-ai/api dev   # gateway on http://127.0.0.1:3000
pnpm --filter @polder-ai/web dev   # ng serve on http://127.0.0.1:4200
```

`ng serve` binds to loopback. To serve over TLS, put a certificate in `certs/server.crt` and
`certs/server.key` at the repository root and run `pnpm --filter @polder-ai/web exec ng serve
--configuration development,tls`.

The API base URL is derived from the page (`src/environments/environment.ts`): on the default
port (behind a reverse proxy) the gateway shares the page origin; on an explicit port (dev) it is
port 3000 of the same host, with the page's scheme.

## Verify

```bash
pnpm --filter @polder-ai/web lint
pnpm --filter @polder-ai/web test    # Vitest + jsdom through `ng test`, no browser needed
pnpm --filter @polder-ai/web build
```

Every TestBed gets Transloco with the English catalog (`src/test-providers.ts`, the
`providersFile` of the test target), so specs assert English texts.

## Precompressed files

`pnpm --filter @polder-ai/web build` runs `ng build`, then `scripts/precompress.mjs`. The script
writes a Brotli (`.br`, quality 11) and a gzip (`.gz`, level 9) file next to each `.js`, `.css`,
`.html`, `.json`, and `.svg` file in `dist/web/browser` that is at least 1 KiB, and keeps a
variant only when it saves at least 10%. The files operators replace (`images/`, `favicon.svg`,
and `branding.json`) get no variants. The output is deterministic. run-all and the bundle build
run this build too. The script deletes the old variants first, so it only runs on the default
folder (or one given with `--dir <path>`) and only when it holds a production build (`index.html`
and a hashed `main-*.js`).

The gateway picks a variant from the request's `Accept-Encoding` header and answers with
`Content-Encoding` and `Vary: Accept-Encoding`. It never compresses anything while it runs, and
it never compresses API responses. A range request gets the original file, and a request for a
`.br` or `.gz` file by name gets 404. The bundle build checks that every variant equals a fresh
compression of its original, byte for byte, and that the folder holds no symlinks.

On 2026-12-02 the 25 compressible files (1,009,569 bytes) came to 263,149 bytes as Brotli and
303,196 bytes as gzip. Browsers usually offer Brotli only over HTTPS, so on
`http://127.0.0.1:3000` they mostly get gzip.

To check the variants of a build yourself (the command is the same on Windows):

```bash
node apps/web/scripts/precompress.mjs --check apps/web/dist/web/browser
```

## Bundle size

The production build checks its output against budgets in `angular.json` and fails when one hits
its error limit. Angular counts raw (minified, not compressed) bytes, with 1 kB = 1000 bytes.

| Budget                  | Warning | Error  | Why                                                                                     |
| ----------------------- | ------- | ------ | --------------------------------------------------------------------------------------- |
| `initial`               | 420 kB  | 500 kB | The code and styles every visit downloads: 17% (warning) and 39% (error) above baseline |
| `anyScript`             | 700 kB  | 800 kB | A backstop per script, sized for the largest Mermaid chunk (see below)                  |
| `bundle` `chat-routes`  | 330 kB  | 340 kB | The lazy chat chunk (Markdown rendering and code highlighting) has its own limit        |
| `bundle` `admin-routes` | 150 kB  | 170 kB | The lazy administration chunk has its own limit                                         |

The lazy limits are the measured size times 1.2 (warning) and 1.4 (error), rounded up to 10 kB.
The `chat-routes` limits are the exception: the chunk grew from 240 kB to 306 kB (marked 69 kB,
highlight.js 50 kB with five languages, the rest the chat components), so its warning was raised
to 320 kB and its error stays at 340 kB (#398). The start screen brought it to 327 kB and the
warning to 330 kB; the cow has a chunk of her own. In 0.2.0 it is 311 kB: the `@` and `/` menu and
`/help` are chunks of their own. Lower the warning again when the chunk shrinks further.
The `anyScript` limits were 430 kB and 500 kB until Mermaid diagrams (#362). Mermaid, DOMPurify,
and the libraries Mermaid uses are lazy chunks of their own that load only when an answer holds a
closed Mermaid block, and none is in `chat-routes` (which grew by 3.7 kB). The largest, Mermaid's
parser for the newer diagram types, is 654 kB raw (114 kB brotli); the limits are its size times
about 1.07 and 1.22, so a Mermaid update that grows it shows up. `initial` still covers `main`.
Mermaid's optional ELK layout is left out: `elkjs` (1.5 MB, EPL-2.0 OR GPL-3.0-or-later) is
removed in the `pnpm-workspace.yaml` overrides and listed under `externalDependencies`, so a
diagram that asks for that layout stays a code block.
The production build also writes `dist/web/browser-stats.json`, next to `browser/` and not inside
it, so the web server never serves it. A `bundle` budget matches a chunk by name, and the name
comes from the entry file (`chat.routes.ts` becomes `chat-routes`); when a route file is renamed,
rename its budget too.

To see where the bytes are, build and run the script from the repository root. It prints a
Markdown table of the initial and the lazy chunks with raw and brotli sizes (1 kB = 1000 bytes;
brotli is Angular's "estimated transfer size"), and CI adds the same table to the summary of the
TypeScript job:

```bash
pnpm --filter @polder-ai/web build
node tools/web-bundle-sizes.mjs apps/web/dist/web
```

The baseline of the budgets, measured on 2026-12-02 with Angular 22, and 0.2.0, measured on
2026-12-27:

| Output                         | Baseline raw (kB) | Brotli (kB) | 0.2.0 raw (kB) | Brotli (kB) |
| ------------------------------ | ----------------: | ----------: | -------------: | ----------: |
| Initial (`main` + `styles`)    |             357.2 |        97.5 |          373.3 |       100.9 |
| `chat-routes` (lazy)           |             240.0 |        58.6 |          311.2 |        74.1 |
| `admin-routes` (lazy)          |             121.1 |        28.6 |          139.6 |        32.4 |
| `command-bar-component` (lazy) |                 - |           - |           20.3 |         6.6 |

## For contributors new to Angular

You do not need to know Angular to fix a text, a style, or a small bug. This section shows where
things live, which patterns the code uses, and how to add a component. The choice of Angular is
recorded in [ADR 0018](../../docs/adr/0018-web-ui-framework.md).

### Where things live

| You want to change                                    | Look here                                                                                                                                                                  |
| ----------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| A screen and its URL                                  | `src/app/app.routes.ts` lists the top-level routes. Each area has its own routes file and folder: `src/app/pages/chat/`, `pages/projects/`, `pages/admin/`, `pages/setup/` |
| A piece of a screen                                   | `src/app/components/<name>.component.ts`                                                                                                                                   |
| Logic that talks to the gateway or holds shared state | `src/app/services/<name>.service.ts`                                                                                                                                       |
| A text users read                                     | `public/i18n/<lang>/<area>.json` (see [Adding translations](#adding-translations))                                                                                         |
| A color or spacing token                              | `src/styles/tokens.css`                                                                                                                                                    |
| A test                                                | Next to the file it tests: `<name>.spec.ts`                                                                                                                                |

Pages load lazily. `app.routes.ts` points at a `*.routes.ts` file with `loadChildren`, so a screen
only downloads when someone opens it. The route's `title` is a translation key under
`shell.titles.*`.

### Patterns you will see

- **Standalone components.** A component lists what its template uses in `imports: [...]`. There are
  no NgModules. The selector prefix is `pl-`, as in `<pl-loading-indicator />`. Templates and
  styles sit inline in the `.ts` file for small components.
- **State in signals.** `signal(0)` holds a value (`count()` reads it, `count.set(1)` writes it).
  `computed(() => ...)` derives a value that updates itself. `effect(() => ...)` runs a side effect
  when the signals it reads change; use it sparingly. See `services/theme.service.ts` for a small
  example. The app runs zoneless: views refresh when a signal changes, so keep state in signals.
- **Inputs and outputs are functions.** `readonly active = input<boolean>(false)` receives a
  value from the parent; `readonly retry = output<void>()` sends an event (`retry.emit()`).
  Use `input.required<T>()` when the parent must pass a value. See
  `components/thinking-indicator.component.ts` and `components/error-inline.component.ts`.
- **`inject()` instead of constructor parameters.** `private readonly api = inject(ApiService)`.
  Services are classes marked `@Service()`. Any component can `inject()` them.
- **`resource()` for loading data.** `resource({ loader: () => this.svc.listRoles() })` gives you
  signals for the value, the loading state, and the error. See `pages/admin/access-roles.component.ts`.
  Streams use `rxResource()` (`services/capabilities.service.ts`).
- **Built-in control flow in templates.** Write `@if (x) { ... } @else { ... }` and
  `@for (item of items(); track item.id) { ... }`. `@for` needs a `track` expression.
- **Signal forms.** The admin pages use `form()` and `FormField` from `@angular/forms/signals`
  (`pages/admin/access-roles.component.ts`).
- **Text through Transloco.** Never write a user-visible string in a template. Use the `transloco`
  pipe: `{{ 'chat.loading.label' | transloco }}`, with parameters as
  `{{ 'chat.sources.toggle' | transloco: { count: n } }}`.
- **Logic without Angular.** Parsing, math, and formatting live in `*.util.ts` files that import
  nothing from Angular, for example `services/palette.util.ts` and `services/access.util.ts`. Put new
  pure logic there and test it with plain functions.

### Run one spec

The tests run with Vitest through `ng test`, with `describe`, `it`, and `expect` as globals. To run
one spec file, pass its path relative to `src`:

```bash
pnpm --filter @polder-ai/web exec ng test --watch=false --include app/components/error-inline.component.spec.ts
```

To run only the tests whose suite or test name matches a regular expression, add the `ng test`
option `--filter`, for example `--filter "agent-skipped"`. Without `--include` and `--filter` the
command runs all specs, as `pnpm --filter @polder-ai/web test` does.

### Walkthrough: add a small component with a translation and a test

This example adds a label that shows how many documents a project holds. The names are
illustrative; adapt them to what you build.

**1. Add the texts.** Add the same key to both languages. `catalog.spec.ts` fails if `en` and `nl`
differ. In `public/i18n/en/projects.json`:

```json
"docCount": "Documents: {{ count }}"
```

In `public/i18n/nl/projects.json`:

```json
"docCount": "Documenten: {{ count }}"
```

Keys start with their area, so this one is `projects.docCount`.

**2. Add the component** in `src/app/components/doc-count.component.ts`:

```ts
/** Shows how many documents a project holds. */

import { Component, input } from '@angular/core';
import { TranslocoPipe } from '@jsverse/transloco';

@Component({
  selector: 'pl-doc-count',
  imports: [TranslocoPipe],
  template: `<span data-testid="doc-count">{{
    'projects.docCount' | transloco: { count: count() }
  }}</span>`,
})
export class DocCountComponent {
  readonly count = input.required<number>();
}
```

**3. Use it** in the template of the parent. Add `DocCountComponent` to the parent's
`imports: [...]` array, then write `<pl-doc-count [count]="documents().length" />`.

**4. Add a test** in `src/app/components/doc-count.component.spec.ts`. Every TestBed already has
the English catalog, so the test asserts the English text:

```ts
import { TestBed } from '@angular/core/testing';

import { DocCountComponent } from './doc-count.component';

describe('DocCountComponent', () => {
  it('shows the number of documents', () => {
    const fixture = TestBed.createComponent(DocCountComponent);
    fixture.componentRef.setInput('count', 3);
    fixture.detectChanges();
    const el = fixture.nativeElement.querySelector('[data-testid="doc-count"]');
    expect(el?.textContent).toBe('Documents: 3');
  });
});
```

**5. Check it.** Run the spec as shown above, then `pnpm --filter @polder-ai/web lint`. The full
checks and the commit rules are in [CONTRIBUTING.md](../../CONTRIBUTING.md).

## Adding translations

The app uses [Transloco](https://jsverse.gitbook.io/transloco/) (`@jsverse/transloco`). English
is the default and the fallback; Dutch (`nl`) is available. The start language is the user's
stored choice (`localStorage` key `polder.lang`), else the first browser language the app ships,
else English. `<html lang>` follows the active language. The switch sits next to the theme toggle
(`components/language-switch.component.ts`).

**Files.** One file per language and area: `public/i18n/<lang>/<area>.json`. The areas are
`common`, `shell`, `chat`, `admin`, `auth`, `errors`, `setup` and `projects` (`I18N_AREAS` in
`src/app/i18n/i18n.config.ts`). `AreaTranslationLoader` loads all areas of a language and puts
each file under its area name, so a file holds only its own subtree and parallel work never edits
the same file.

| Area       | What goes there                                                                                                                                                                         |
| ---------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `common`   | Generic words shared everywhere (actions, yes/no, source and feature names). Treat it as frozen: if you need a generic word that is not there, add it to your own area.                 |
| `shell`    | Header, sidebar chrome, admin shell navigation, theme and language switch, offline banner, page titles                                                                                  |
| `chat`     | The chat page body and its components: message list, messages, sources, citation panel, image lightbox, start screen and cow, composer, thinking indicator, thread rows, document tools |
| `admin`    | The admin pages: roles, preview, change log, import and export                                                                                                                          |
| `auth`     | Sign-in status and the login and access-blocked overlays                                                                                                                                |
| `errors`   | Every text for a message code from the API, plus client-side error texts                                                                                                                |
| `setup`    | The setup wizard at `/setup`: its steps, job progress, and the texts for the setup API's error codes                                                                                    |
| `projects` | The projects pages at `/projects`: list, detail, upload checks, document statuses and the texts for a document's failure code                                                           |

**Key naming.** A key starts with its area, then groups by component or feature, in camelCase:
`shell.header.openSidebar`, `chat.sources.toggle`, `admin.roles.form.label`. Parameters use
Transloco's `{{ name }}` syntax. API message codes keep the code verbatim as the last segment, so
code can compute the key: `errors.api.<ApiErrorCode>`, `errors.access.<AccessDeniedCode>`,
`errors.stream.<StreamErrorCode>`, `errors.answer.<AnswerCode>`,
`errors.admin.<AccessAdminErrorCode>`, `errors.auth.session.<code>.title|body`,
`errors.auth.callback.<code>.title|body`, `errors.auth.forbidden.<code>`, `errors.rate_limited`.
The mapping lives in `src/app/i18n/error-texts.ts`; never show the API's English `message` to
users.

**Every key needs a Dutch translation.** `src/app/i18n/catalog.spec.ts` fails when the languages
differ in keys, when a text is empty, when a translation uses other `{{ params }}` than English,
or when an API code has no text.

**In templates**, import `TranslocoPipe` and write `{{ 'chat.sources.toggle' | transloco }}` or
`[attr.aria-label]="'shell.header.openSidebar' | transloco"`. Code that decides _what_ to say but
not the language (services, utils) returns an `I18nText` (`{ key, params }`,
`src/app/i18n/i18n-text.ts`); templates render it with the `plText` pipe, which also translates
nested `I18nText` parameters. Code that needs a plain string uses `translateText()` or
`TranslocoService.translate()` inside a `computed()` that reads `LanguageService.lang()`, so it
follows a language switch. A parameter that is not ours (a topic label from a source, a user's name)
goes through `translateLiteral()` (`src/app/i18n/translate-literal.ts`): Transloco would read
`{{ x }}` inside it as a placeholder. Route titles are keys too (`shell.titles.*`, see `I18nTitleStrategy`).

**Specs** render with the English catalog: assert the English text from
`public/i18n/en/<area>.json`. `TRANSLATIONS` and `CATALOG_FILES` in `src/testing/i18n-testing.ts`
give access to the catalogs, `provideI18nTesting('nl')` renders Dutch.

## Branding and theme

Colors are design tokens in `src/styles/tokens.css` (light on `:root`, dark on
`[data-theme='dark']`). The palette follows `docs/brand/README.md` (`--pl-color-polder`,
`--pl-color-field`, `--pl-color-dike`, `--pl-color-water`, `--pl-color-sand`, `--pl-color-ink`);
components only use the semantic tokens (`--pl-bg`, `--pl-fg`, `--pl-accent`, `--pl-on-accent`,
`--pl-focus-ring`, …). Text tokens clear WCAG AA (4.5:1) on every surface of their theme, graphic
tokens 3:1; the comments in `tokens.css` list the ratios. Links are underlined, and every control
shares one focus ring (`global.css`). Form controls use the shared classes in `global.css`:
`pl-btn` (with `--primary`, `--danger`, `--sm`), `pl-input`, `pl-select`, `pl-color`, and the
`pl-file__button` / `pl-file__input` pair for file pickers.

The product name and the brand colors come from the gateway: `GET /api/branding` answers what an
admin saved under Administration > Settings, else the `branding` section of `polder.yaml` (see
the API README). Operators rebrand the logos without rebuilding. Add your own image files to
`images/` next to `index.html`, under their own names. Then point `logo.light` and `logo.dark` in
`branding.json` at them (`public/images/` and `public/branding.json` in the source tree). The name
and colors in `branding.json` are the fallback while the gateway is unreachable. The default file:

```json
{
  "name": "Polder AI",
  "logo": { "light": "images/polder-logo.svg", "dark": "images/polder-logo-dark.svg" },
  "mark": "images/polder-mark.svg",
  "primaryColor": { "light": "#2A7354", "dark": "#9AD3A9" },
  "secondaryColor": { "light": "#7A5810", "dark": "#E3C26B" }
}
```

Do not overwrite `images/polder-logo.svg` or `images/polder-logo-dark.svg` in place. The app
recognizes the default logo by its path, not its content, because those files spell out the default
name. With a product name other than "Polder AI" and no uploaded logo, a theme that points at one
of these paths shows the `mark` image with the product name as text beside it. This applies to the
sidebar and to the compact header of narrow screens.

The branding files (`branding.json`, `favicon.svg`, and everything in `images/`) get no
variants, so replacing them needs no cleanup. If you replace any other file, delete the `.br` and
`.gz` files next to it: they no longer match (they carry the old modification time), so the
gateway serves the file uncompressed. That is correct, only larger. In a checkout, run the build
again to compress it.

`BrandingService` loads both before the first screen renders (the gateway gets three seconds).
Every field is optional; an invalid one keeps the next source's value, down to the default. Logo
paths must be on the web app's own origin. The primary color sets `--pl-accent` per theme, with
white or ink text on it (a near-black when neither reaches 4.5:1), and the neutrals (`--pl-bg`,
`--pl-bg-muted`, `--pl-hover`, `--pl-border`, `--pl-fg`, `--pl-fg-muted`) take its hue at a low
chroma; the default accent keeps today's green-tinted values. The secondary color sets the accent
fills (`--pl-accent-special`). The status colors never change. The math lives in
`src/app/services/palette.util.ts`, a byte-for-byte copy of the gateway's
`apps/api/src/common/palette.ts`. The settings page and the gateway refuse a palette below
WCAG 2.2 AA (see `docs/operations/settings.md`); a failing palette from `branding.json` or
`polder.yaml` is applied with a console warning. After a save on the settings page the new
branding applies at once. The product name and colors the gateway reported last are cached in
`localStorage` (`polder.branding`), and `public/theme-init.js` applies them before the first
paint, so a rebranded app never flashes the default brand.

### Start screen and cow

A new, empty chat shows `StartScreenComponent`: a greeting by the browser's clock, with the user's
first name when the sign-in gives one, and at most three example questions. The questions are
translated templates (`chat.start.questions`) around the topics from `GET /api/suggestions`, which
lists only what the user may search. Without topics, in an incognito chat, and in a chosen project
there are no example questions, only a hint. A picked question goes into the composer and is not
sent.

The cow on the composer (`CowComponent`) is the Polder mascot. Her colors are fixed on purpose: the
one exception to "components only use the semantic tokens". She is decoration, hidden from
assistive technology and without a tab stop, and stands still when the system asks for reduced
motion. A user hides her with the button on the start screen (`localStorage` key `polder.mascot`);
an administrator turns her off for everyone under Administration > Settings or with
`branding.mascot: false` in `polder.yaml`. She also stays away in a window that is too low for her
and the questions.

The administration (`/admin`) opens for members of the admin group with sign-in on, and in
single-user mode for the browser that opened the gateway's admin claim URL
(`GET /api/config/capabilities` then says `admin: true`). There the Settings page edits the
runtime settings (`GET`/`PUT /api/settings`), read-only when `settings.locked` is set. The
gateway decides; the route guard only spares others the download. The start-up splash in
`src/index.html` shows the cached uploaded logo, else `images/polder-mark.svg`. It does not read
`mark` from `branding.json`.

Inter and JetBrains Mono are self-hosted (`src/styles/fonts/`, SIL Open Font License; the build
copies the `OFL-*.txt` files to `fonts/`).

## Sign-in, access and errors

`AuthService` probes `GET /api/auth/me` at start-up. On the first "no session" answer it signs
the user in automatically (single sign-on), with safety nets in `services/login-flow.ts`: a loop
guard, no automatic sign-in right after a logout, `autoLogin: false`, and a session that ends later
in the page load only brings up the manual overlay. The overlay text comes from the API's codes:

| Answer                                          | Overlay                       |
| ----------------------------------------------- | ----------------------------- |
| `?auth_error=forbidden`, 403 `group_required`   | No access                     |
| `?auth_error=failed` (or an unknown value)      | Sign-in failed                |
| `?auth_error=cancelled`                         | Sign-in cancelled             |
| later 401 `session_invalid` / `session_missing` | Session expired               |
| later 401 `session_outdated`                    | Access changed, sign in again |

The `auth_error` value is removed from the URL and never rendered. A probe without a usable answer
(429 `rate_limited`, 5xx, gateway down) keeps the last known state and retries with backoff,
honoring `Retry-After`.

With roles and permissions on, `CapabilitiesService` publishes the user's effective access
(`CURRENT_ACCESS`). Without local chat the composer is disabled with the reason; without
`documents` the "+" menu has no "Add to this chat (only you)" or "Analyze a PDF (not saved)"
item; a policy 403 (`AccessDeniedBody`) shows an inline notice and puts the question back in the
composer; `basis: 'none'` shows the blocking overlay.

Chat errors render per kind (`ChatErrorState`): a skipped source, all sources failed, the fusion
model unavailable, or a fatal error whose text comes from the stream error code or the HTTP
status. A fixed gateway answer (`answerCode: 'no_results'`) shows the app's own text.

## Structure

| Path                   | Contents                                                                                                    |
| ---------------------- | ----------------------------------------------------------------------------------------------------------- |
| `src/app/i18n/`        | Transloco setup, area loader, language service, `plText`, title strategy, error-code mapping                |
| `src/app/services/`    | API transport, auth and login flow, capabilities and access, chat, threads, document tools, branding, theme |
| `src/app/components/`  | Shell and chat components                                                                                   |
| `src/app/pages/chat/`  | The chat page (lazy route, keeps marked and highlight.js out of the initial bundle)                         |
| `src/app/pages/admin/` | Administration: shell, roles, preview, change log (lazy, behind `adminGuard`)                               |
| `public/`              | `branding.json`, `i18n/`, logos and icons, served from the site root                                        |

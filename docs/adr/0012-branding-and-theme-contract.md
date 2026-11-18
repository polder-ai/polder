# 0012. Branding and theme contract

- **Status:** Proposed
- **Date:** 2026-11-13

## Context

The web app already supports runtime branding: a product name, logos, and one accent color per
theme, loaded from `apps/web/public/branding.json` by
`apps/web/src/app/services/branding.service.ts`. Page titles use a `{{ product }}` placeholder.
The design tokens are CSS custom properties in `apps/web/src/styles/tokens.css`, with light values
on `:root` and dark values under `[data-theme='dark']`.

The gaps:

- There is no secondary color token.
- The neutral colors are fixed and green-tinted, so a non-green accent sits on green surfaces.
- The contrast check only warns, and the name has no character rules.
- `apps/web/src/index.html` hardcodes the title, the favicon, and the splash screen, so the
  default brand shows before the script runs. There is no favicon set or web manifest.
- There is no way to upload a logo.

Settings become writable through [ADR 0011](0011-settings-store-and-local-administrator.md).
Uploads are a classic attack route: the
[OWASP file upload cheat sheet](https://cheatsheetseries.owasp.org/cheatsheets/File_Upload_Cheat_Sheet.html)
advises an allow-list of types, a signature check, generated file names, size limits, and storage
outside the web root. [WCAG 2.2](https://www.w3.org/TR/WCAG22/) level AA requires a contrast of
4.5:1 for normal text and 3:1 for user interface components. Logotypes are exempt.

## Decision

**The contract:**

| Field | Rule | Default |
|---|---|---|
| `branding.productName` | 1 to 40 characters, letters, digits, spaces, and `.'-`; no control or invisible characters | `Polder AI` |
| `branding.colors.light.accent`, `.secondary` | `#rrggbb` | the current light palette |
| `branding.colors.dark.accent`, `.secondary` | `#rrggbb` | the current dark palette |
| `branding.logo` | generated asset ids, never a file path | the Polder logo |

- **Product name.** The default changes from "Polder" to "Polder AI". Internal identifiers do not
  change: package names, the `POLDER_` environment prefix, storage keys, cookie names, and the data
  directory ([ADR 0007](0007-per-user-data-directory.md)) stay "polder".
- **Colors.** Each theme has an accent and a secondary color. The secondary color never replaces
  the status colors for success and danger.
- **Neutrals are derived.** Backgrounds, borders, and muted text take the accent's hue at a low
  chroma, so they fit any accent.
- **A contrast gate blocks saving.** The settings page refuses to save a palette below WCAG 2.2 AA
  in either theme: 4.5:1 for text (the accent as text on each background, and text on the accent)
  and 3:1 for UI components such as the focus ring. It offers the nearest tone that passes as a
  one-click fix.
- **Logos are processed in the browser.** The browser draws the uploaded image on a canvas and
  produces a PNG favicon set (16, 32, 180, 192, and 512 pixels, plus a maskable 512) and a web
  manifest. It suggests a palette from the logo with
  `@material/material-color-utilities` (Apache-2.0).
- **The server accepts PNG only.** It checks the file signature, the byte size, and the pixel
  dimensions, stores files under generated names in the data directory, and serves them with
  `X-Content-Type-Options: nosniff`. It never stores SVG.
- **No flash of the default brand.** The inline script in `index.html` applies the last known
  branding from local storage before the first paint, as it already does for the theme.

## Consequences

- An organization can make Polder look like its own product without a rebuild, and the result is
  readable for users with low vision.
- No native image library on the server, and no SVG parser. The cost is no vector favicon. An
  `.ico` file needs a small writer or an extra MIT-licensed dependency.
- Users with a strict brand palette may be told their color fails. The gate is deliberate; logos
  keep their own colors.
- New tokens, a new endpoint (`/api/settings/logo`), and a `Branding` type in
  `packages/shared-types`. The existing `branding.json` keeps working as the default.
- The docs, screenshots, and the default `branding.json` move to "Polder AI".

## Implementation notes

Recorded with the logo upload ([#50](https://github.com/polder-ai/polder/issues/50)):

- **One logo for both themes.** `branding.logo` holds the id of one uploaded asset set, used on
  light and dark surfaces alike. The default Polder logo keeps its light and dark files.
- **The web manifest is written by the gateway**, not by the browser:
  `GET /api/branding/manifest.webmanifest` builds it from the current product name, colors, and
  icons on every request, so it can never disagree with the stored branding and the browser
  uploads only PNG files.
- **No `.ico` file.** Current browsers take PNG favicons from `<link rel="icon">`, so neither a
  writer nor an extra dependency is needed.
- **The palette proposal** uses `@material/material-color-utilities` 0.3.0: 0.4.0 publishes
  relative imports without file extensions, which Node's module loader (and so the unit tests)
  cannot resolve.
- **The server's PNG check** walks the chunk list without decoding: signature, IHDR first, a
  CRC per chunk, an allow-list of chunk types (no APNG, text, or Exif chunks), IEND last with
  nothing after it, and exact dimensions per file.

## Alternatives considered

- **Process logos on the server with a native image library.** Better quality and vector input,
  but a native binary per platform in the bundle and more code that parses untrusted files.
  Rejected.
- **Accept SVG and sanitize it.** SVG can carry scripts and external references, and safe
  sanitizing needs a DOM on the server. Rejected for the beta.
- **Warn on low contrast instead of blocking.** That is today's behavior. Rejected: a warning is
  easy to ignore, and the people affected are not the person who chose the color.
- **APCA contrast instead of WCAG 2.2.** APCA is not normative, the
  [WCAG 3 working draft](https://www.w3.org/TR/wcag-3.0/) leaves its contrast method open, and the
  reference implementation's license is not compatible with Apache-2.0. Rejected.

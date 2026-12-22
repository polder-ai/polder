# Brand

![Polder logo](polder-logo.svg)

## Concept

A polder is land reclaimed from the water and kept dry behind a dike. The mark shows one from
the dike: fields and ditches running to the horizon, and a gravel path leading into the
landscape. Your data stays on your own land, and the path is the way in. A Holstein cow stands
on the dike, a nod to the Dutch landscape. The low sun keeps it
friendly.

The mark is responsive. The cow only appears where it can be drawn properly. The favicon keeps
the landscape and drops the cow, so it stays crisp at 16 px.

| File | Use |
|---|---|
| [`polder-mark.svg`](polder-mark.svg) | App icon, splash, avatars (48 px and up) |
| [`polder-favicon.svg`](polder-favicon.svg) | Favicon and small UI (16–40 px) |
| [`polder-logo.svg`](polder-logo.svg) | Mark plus wordmark on light backgrounds |
| [`polder-logo-dark.svg`](polder-logo-dark.svg) | Mark plus wordmark on dark backgrounds |

## The cow as mascot

The cow of the mark also stands on the question field of a new chat in the web app. She is drawn
larger there, with a tail, ears, and legs that move, and she can be clicked and dragged.

- Her colors are fixed: white, ink, a pink muzzle, sand horns, and a yellow ear tag. An ink outline
  keeps her visible on a light page. She does not follow the brand colors of a deployment.
- She is there for a new, empty chat only, and never moves while someone reads an answer.
- What she says is translated like every other text, and says nothing untrue about the product.
- She is our own drawing, under the same license as the logo.

An administrator can turn her off; see [the settings page](../operations/settings.md).

## Palette

| Token | Hex | Role |
|---|---|---|
| `--pl-color-polder` | `#2E7D5B` | Primary: sky in the mark, buttons, links |
| `--pl-color-field` | `#215F45` | Deep field green, hover and pressed states |
| `--pl-color-dike` | `#9AD3A9` | Light accent, focus rings, highlights |
| `--pl-color-water` | `#BFE6F2` | Information, citations |
| `--pl-color-sand` | `#F3E3B5` | Warm accent, the path and the sun |
| `--pl-color-ink` | `#1E3D31` | Text on light backgrounds, wordmark |

The wordmark is set in Inter (SIL Open Font License) at semibold weight with slightly tight
tracking. The SVGs fall back to the system UI font where Inter isn't installed.

## Usage

- Keep clear space around the mark of at least a quarter of its width.
- Don't recolor, stretch, or rotate the mark, and don't add effects.
- Use `polder-favicon.svg` below 48 px.
- Deployments can replace the logo and colors through the web app's theme settings. The default
  brand is for the project itself.

The logo files are part of this repository and licensed under Apache-2.0. Using the name or
logo in a way that suggests endorsement by the project requires permission from the
maintainers.

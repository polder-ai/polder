# 0018. Web UI framework: stay on Angular

- **Status:** Accepted
- **Date:** 2026-12-02

## Context

The web app in `apps/web` is an Angular 22 single-page app. The gateway serves it as static files.
It has 40 standalone components, 19 services, and 7 routed screens in about 23,400 lines of
TypeScript, with 913 unit tests in 89 spec files. It is zoneless and signal-based, and it uses
signal forms and `resource()`. It has no NgModules, no Angular Material, and no CDK.

We asked whether Angular is still the right base for the next years. We compared it with SvelteKit,
Vue, Astro with islands, Solid, Lit, and React against four goals. The weights are assumptions of
the evaluators, not measurements.

| Goal | Weight |
|---|---|
| Maintainability and upgrade burden | 30% |
| Runtime speed and bundle size | 25% |
| Attracting outside contributors | 20% |
| Migration cost and risk | 25% |

What we found:

- **Size.** The production build has 96 kB of initial JavaScript (brotli). About 77 kB of that is
  Angular. A spike measured the initial floor of an empty app with router and translations: 84 kB
  for Angular, 50 kB for Vue, 36 kB for SvelteKit. The app is served from loopback by default and
  today without compression (see #188), so the transfer cost is small either way.
- **Upgrades.** Since version 22, Angular ships one major release a year with 24 months of support.
  The last minor upgrade changed no source file.
- **Tests.** 79 of the 89 spec files depend on `TestBed`. A rewrite of the app and its tests
  would take an estimated 55 to 95 person-days, depending on the target.
- **SvelteKit and the CSP.** The static fallback page of SvelteKit has an inline script. The
  gateway's content security policy (`script-src 'self'`) forbids it.
- **Astro.** It is designed for content sites, not for an app with a chat stream and an
  administration. Its CLI has telemetry that we would have to disable.
- **Contributors.** Well-known open-source local AI web UIs use Svelte or React. Angular has a
  smaller pool of people who already know it.

## Weighted totals

| Option | Score (of 5) |
|---|---|
| Angular (stay) | 3.91 |
| Vue | 3.62 |
| SvelteKit | 3.54 |
| React | 3.52 |
| Lit | 2.87 |
| Solid | 2.71 |
| Astro | 2.50 |

The migration weight decides the result. Without the migration criterion the order flips:
SvelteKit 4.05, React 4.03, Vue 3.99, Angular 3.55. Angular stays first while migration weighs
more than about 15% and contributor appeal weighs less than about 33%.

## Decision

Polder stays on Angular, on the current major version, within its support window.

- **The present style is the rule for new code:** standalone components, signals, built-in control
  flow (`@if`, `@for`), signal forms, and zoneless change detection. No NgModules.
- **Framework-free logic stays free of Angular.** Stream parsing, Markdown handling, palette math,
  and the access and project utilities live in files that import nothing from Angular, so they
  would survive a later move.
- **No Astro for the web app.** The website and the app share design tokens as plain CSS.

## Consequences

- We pay no migration cost and take no regression risk.
- Angular has the largest initial bundle of the options. Precompressed assets reduce the transfer
  size (#188).
- The contributor pool is smaller. The
  [newcomer guide](https://github.com/polder-ai/polder/blob/main/apps/web/README.md#for-contributors-new-to-angular)
  in the web app README shows where things live and how to add a component.
- Two Angular libraries have a single maintainer. We replace ngx-markdown (#189). We keep
  Transloco and watch it.
- We revisit this decision if any of these happens:
    - Contributors repeatedly name Angular as a barrier.
    - A full redesign of the app is planned anyway.
    - Transloco loses its maintenance.
    - A constrained client makes the framework floor matter.

## Alternatives considered

- **Vue 3 with Vite.** The lowest-risk target. Rejected: the rewrite takes 55 to 75 person-days for
  about 35 kB less initial JavaScript.
- **SvelteKit 3 as a single-page app.** The smallest and fastest option. Rejected: its major
  version is two months old, the static fallback page conflicts with our CSP, and the rewrite
  takes 60 to 80 person-days.
- **Astro.** A tool for content sites. It adds a layer without helping an interactive app.
- **React 19.** The largest contributor pool, but the model farthest from the signals we use now.
- **Solid 2.** Its stable release is two weeks old.
- **Lit 3.** Leaves the router, translations, and data loading to us.

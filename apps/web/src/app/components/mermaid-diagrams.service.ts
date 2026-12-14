/**
 * Mermaid diagrams in chat answers (#362).
 *
 * `renderChatMarkdown` (app.highlight.ts) gives every closed ```` ```mermaid ```` block the class
 * `MERMAID_SOURCE_CLASS`. After each render MarkdownComponent calls `enhance()`, which puts a
 * `<figure>` in the place of each such block: the diagram, and the code behind a "Show code"
 * toggle. A block that does not parse, or a library that does not load, stays a code block.
 *
 * Loading: mermaid and DOMPurify are dynamic imports, so they ship as their own chunks (bundled,
 * no CDN) and load the first time an answer holds a closed Mermaid block. Mermaid only lays out
 * text into SVG; it fetches nothing (no fonts, no icon packs: none is registered). Its optional
 * ELK layout is not shipped (`elkjs` is removed in pnpm-workspace.yaml and external in
 * angular.json): a diagram that asks for it fails to load that chunk and stays code.
 *
 * The source is untrusted: it comes from documents and from the model. Hence:
 *   - mermaid runs with `securityLevel: 'strict'` (no click handlers, links, or HTML in labels)
 *     and `htmlLabels: false` (labels are SVG text, no `<foreignObject>`), and a diagram's own
 *     `%%{init}%%` or front matter cannot change those settings (`secure`);
 *   - its SVG passes DOMPurify with the SVG profile in this file's own DOMPurify instance:
 *     no `<a>`, `<foreignObject>`, `<image>`, event handlers or scripts, no reference other than
 *     to an element of the diagram itself (`#id`), and no `url()` or `@import` in CSS that leaves
 *     the diagram;
 *   - the sanitized SVG is inserted as nodes (never as an HTML string) into a shadow root, so
 *     the diagram's `<style>` cannot reach the rest of the page.
 * The app's Content-Security-Policy (img-src and font-src 'self') blocks remote loads as a last
 * layer.
 *
 * Streaming: the answer re-renders every animation frame, which replaces the figure. A diagram
 * that has been drawn is kept (per source, last `CACHE_SIZE`) and put back synchronously, so it
 * does not flicker; a block is laid out once.
 */

import { Injectable, InjectionToken, inject } from '@angular/core';
import { TranslocoService } from '@jsverse/transloco';
import type { DOMPurify } from 'dompurify';
import type { MermaidConfig } from 'mermaid';

import { MERMAID_SOURCE_CLASS } from '../app.highlight';

/** The part of mermaid's API this file uses (the default export of `mermaid`). */
export interface MermaidApi {
  initialize(config: MermaidConfig): void;
  render(id: string, text: string): Promise<{ svg: string }>;
}

/** Loads mermaid. A dynamic import by default; tests provide a stand-in. */
export const MERMAID_LOADER = new InjectionToken<() => Promise<MermaidApi>>('MERMAID_LOADER', {
  factory: () => () => import('mermaid').then((module) => module.default),
});

/**
 * Settings for untrusted diagrams. `secure` lists the keys a diagram's own `%%{init}%%` or
 * front matter may not change.
 */
export const MERMAID_CONFIG: MermaidConfig = {
  startOnLoad: false,
  securityLevel: 'strict',
  htmlLabels: false,
  flowchart: { htmlLabels: false },
  suppressErrorRendering: true,
  theme: 'default',
  secure: [
    'secure',
    'securityLevel',
    'startOnLoad',
    'maxTextSize',
    'maxEdges',
    'suppressErrorRendering',
    'htmlLabels',
    'flowchart',
    'dompurifyConfig',
    'themeCSS',
    'fontFamily',
    'altFontFamily',
  ],
};

/** Sanitized diagrams per source; Map insertion order is the LRU order. */
const CACHE_SIZE = 32;

/** Styles inside the shadow root: the page's styles do not reach the diagram, nor its out. */
const CANVAS_STYLE =
  ':host { display: block; }' +
  ' svg { display: block; max-width: 100%; height: auto; margin: 0 auto; }';

/** A `url(...)` that points anywhere but at an element of the diagram (`url(#id)`). */
const FOREIGN_URL = /url\(\s*(?!['"]?#)[^)]*\)/gi;
const CSS_IMPORT = /@import[^;]*;?/gi;

/** True when a reference attribute points outside the diagram. */
function isForeignReference(value: string): boolean {
  return !value.trim().startsWith('#');
}

/** CSS without remote references: `url()` to anything but `#id` and `@import` are removed. */
export function stripForeignCss(css: string): string {
  return css.replace(CSS_IMPORT, '').replace(FOREIGN_URL, 'none');
}

/** A DOMPurify instance of its own: mermaid's internal one keeps its own hooks. */
function createSvgPurifier(factory: DOMPurify): DOMPurify {
  const purify = factory(window);
  purify.addHook('uponSanitizeElement', (node, data) => {
    if (data.tagName === 'style') {
      node.textContent = stripForeignCss(node.textContent ?? '');
    }
  });
  purify.addHook('uponSanitizeAttribute', (_node, data) => {
    const name = data.attrName;
    if (
      (name === 'href' || name === 'xlink:href' || name === 'src') &&
      isForeignReference(data.attrValue)
    ) {
      data.keepAttr = false;
    } else if (name === 'style') {
      data.attrValue = stripForeignCss(data.attrValue);
    }
  });
  return purify;
}

/** The SVG element of mermaid's output, sanitized; null when nothing of it is left. */
export function sanitizeDiagramSvg(purify: DOMPurify, svg: string): SVGSVGElement | null {
  const fragment = purify.sanitize(svg, {
    USE_PROFILES: { svg: true, svgFilters: true },
    FORBID_TAGS: ['a', 'foreignObject', 'image', 'feImage', 'script', 'use'],
    RETURN_DOM_FRAGMENT: true,
  });
  const root = fragment?.firstElementChild;
  return root instanceof SVGSVGElement ? root : null;
}

interface Entry {
  /** The sanitized diagram, null when the block did not render; undefined while pending. */
  svg?: SVGSVGElement | null;
  pending: Promise<SVGSVGElement | null>;
}

@Injectable({ providedIn: 'root' })
export class MermaidDiagramsService {
  private readonly loader = inject(MERMAID_LOADER);
  private readonly i18n = inject(TranslocoService);

  private readonly cache = new Map<string, Entry>();
  private libraries: Promise<{ mermaid: MermaidApi; purify: DOMPurify }> | null = null;
  private renderCount = 0;

  /**
   * Draws every closed Mermaid block in `root`: at once when its diagram is ready, else once
   * the library has laid it out (if the block is still on the page then).
   */
  enhance(root: HTMLElement): void {
    for (const pre of Array.from(
      root.querySelectorAll<HTMLElement>(`pre.${MERMAID_SOURCE_CLASS}`),
    )) {
      const source = (pre.textContent ?? '').trim();
      if (!source) {
        continue;
      }
      const entry = this.entry(source);
      if (entry.svg !== undefined) {
        this.mount(pre, entry.svg);
        continue;
      }
      void entry.pending.then((svg) => {
        if (pre.isConnected) {
          this.mount(pre, svg);
        }
      });
    }
  }

  /** Waits until every diagram started so far has rendered or failed (tests). */
  async settled(): Promise<void> {
    await Promise.all(Array.from(this.cache.values(), (entry) => entry.pending));
  }

  private entry(source: string): Entry {
    const hit = this.cache.get(source);
    if (hit) {
      this.cache.delete(source);
      this.cache.set(source, hit);
      return hit;
    }
    const entry: Entry = { pending: Promise.resolve(null) };
    entry.pending = this.draw(source).then((svg) => (entry.svg = svg));
    this.cache.set(source, entry);
    if (this.cache.size > CACHE_SIZE) {
      this.cache.delete(this.cache.keys().next().value as string);
    }
    return entry;
  }

  private load(): Promise<{ mermaid: MermaidApi; purify: DOMPurify }> {
    this.libraries ??= Promise.all([this.loader(), import('dompurify')]).then(
      ([mermaid, dompurify]) => {
        mermaid.initialize(MERMAID_CONFIG);
        return { mermaid, purify: createSvgPurifier(dompurify.default) };
      },
      (error: unknown) => {
        // A chunk that did not load (an update replaced it) is tried again for the next new
        // diagram; the block that failed stays code.
        this.libraries = null;
        throw error;
      },
    );
    return this.libraries;
  }

  /** The sanitized diagram of `source`; null when it does not parse or the library fails. */
  private async draw(source: string): Promise<SVGSVGElement | null> {
    const id = `pl-mermaid-${++this.renderCount}`;
    try {
      const { mermaid, purify } = await this.load();
      const { svg } = await mermaid.render(id, source);
      return sanitizeDiagramSvg(purify, svg);
    } catch {
      // Not a diagram mermaid can draw: the block stays code. The source is not logged.
      return null;
    } finally {
      // Mermaid lays out in a temporary element of the page; never leave one behind.
      document.getElementById(`d${id}`)?.remove();
    }
  }

  /** Replaces `pre` with the diagram and the code behind a toggle; leaves it when `svg` is null. */
  private mount(pre: HTMLElement, svg: SVGSVGElement | null): void {
    if (!svg) {
      return;
    }
    const doc = pre.ownerDocument;
    const figure = doc.createElement('figure');
    figure.className = 'pl-mermaid';

    const canvas = doc.createElement('div');
    canvas.className = 'pl-mermaid-canvas';
    canvas.setAttribute('role', 'img');
    canvas.setAttribute('aria-label', this.i18n.translate('chat.diagram.label'));
    const shadow = canvas.attachShadow({ mode: 'open' });
    const style = doc.createElement('style');
    style.textContent = CANVAS_STYLE;
    shadow.append(style, doc.importNode(svg, true));

    const details = doc.createElement('details');
    details.className = 'pl-mermaid-code';
    const summary = doc.createElement('summary');
    summary.textContent = this.i18n.translate('chat.diagram.showCode');

    pre.replaceWith(figure);
    details.append(summary, pre);
    figure.append(canvas, details);
  }
}

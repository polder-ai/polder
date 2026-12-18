/**
 * Mermaid diagrams in chat answers (#362).
 *
 * `renderChatMarkdown` (app.highlight.ts) gives every closed ```` ```mermaid ```` block the class
 * `MERMAID_SOURCE_CLASS`. After each render MarkdownComponent calls `enhance()`, which puts a
 * `<figure>` in the place of each such block: the diagram, and the code behind a "Show code"
 * toggle. A block that does not parse, or a library that does not load, stays a code block.
 *
 * Loading: mermaid and DOMPurify are dynamic imports, so they ship as their own chunks (bundled,
 * no CDN) and load the first time an answer holds a closed Mermaid block. No font or icon pack
 * is registered. Its optional ELK layout is not shipped: pnpm-workspace.yaml replaces `elkjs`
 * with the stub in apps/web/vendor/elkjs-stub, whose `layout()` rejects. The default layouts
 * never call it; a diagram that asks for ELK fails to render and stays code. (An external
 * `elkjs` left a bare specifier in a chunk, which the browser cannot resolve, so no flowchart or
 * ER diagram rendered. `scripts/check-no-bare-elkjs.mjs` guards the build against that.)
 *
 * The source is untrusted: it comes from documents and from the model. Mermaid lays out in a
 * temporary element of the live page, before DOMPurify sees its output, and some of its syntax
 * makes the browser load a URL right then: an image shape (`A@{ img: "…" }` does
 * `new Image().src = …`), a sequence actor's `properties` icon (an `<image>`), and CSS in
 * `style`/`classDef`/`linkStyle` lines or C4 `Update*Style` values (the diagram's `<style>`).
 * Hence:
 *   - `isUnsafeDiagramSource` refuses such a source before mermaid sees it, and the block stays
 *     code: shape data with an `img` key, a URL (`http:`, `https:`, `//`, `data:`) in shape data
 *     or in a `click`/`href`/`link`/`properties` line, and `url(`, `image-set`, `image(` or a
 *     backslash (a CSS escape) in a style line, a C4 style call, a directive or front matter;
 *   - mermaid runs with `securityLevel: 'strict'` (no click handlers, links, or HTML in labels)
 *     and `htmlLabels: false` (labels are SVG text, no `<foreignObject>`), and a diagram's own
 *     `%%{init}%%` or front matter cannot change those settings (`secure`);
 *   - its SVG passes DOMPurify with the SVG profile in this file's own DOMPurify instance:
 *     no `<a>`, `<foreignObject>`, `<image>`, event handlers or scripts, and no reference other
 *     than to an element of the diagram itself (`#id`). An attribute, and a `<style>` element,
 *     whose CSS could load something (`url()` to anything but `#id`, `image-set()`, `image()`,
 *     `cross-fade()`, `element()`, `src()`, `@import`, or any backslash escape) is dropped whole;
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
  // Mermaid 12 lays out with ELK by default, which this build does not ship (the stub rejects):
  // without this every flowchart, ER and state diagram would stay code. A diagram that asks for
  // ELK itself still stays code.
  layout: 'dagre',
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
const FOREIGN_URL = /url\(\s*(?!['"]?#)/i;
/**
 * CSS that can load a resource, or hide one: other image functions, `@import`, and any backslash
 * (an escape such as `u\72l(` spells `url(` past a pattern).
 */
const LOADING_CSS =
  /\\|image-set\s*\(|\bimage\s*\(|cross-fade\s*\(|\belement\s*\(|\bsrc\s*\(|@import/i;

/** True when a reference attribute points outside the diagram. */
function isForeignReference(value: string): boolean {
  return !value.trim().startsWith('#');
}

/** True when CSS (a `<style>`, a `style` or presentation attribute) could load something. */
export function isForeignCss(css: string): boolean {
  return FOREIGN_URL.test(css) || LOADING_CSS.test(css);
}

// Source checks, run before mermaid sees a diagram. Mermaid draws in the live page before its
// SVG is sanitized, so a diagram that would load a URL while it is laid out stays code.

/** Shape data (`A@{ … }`) with an `img` key: an image node, loaded with `new Image()`. */
const SHAPE_DATA_IMG = /@\{[\s\S]*?["']?\bimg["']?\s*:/i;
/** In shape data: the word `img` in any form, or a backslash (a YAML escape can spell a key). */
const SHAPE_DATA_SUSPECT = /\bimg\b|\\/i;
/** A URL that leaves the page: a scheme the browser fetches, or a (back)slash pair. */
const URL_TOKEN = /https?:|data:|[\\/]{2}/i;
/** A directive whose argument is a link or an icon source. */
const LINK_LINE = /^\s*(?:click|href|link|links|properties)\b/i;
/** A line whose value becomes CSS: style, class and link styles, C4 style calls, directives. */
const STYLE_LINE =
  /^\s*(?:style|classDef|linkStyle|cssClass)\b|%%\{|Update\w*Style\s*\(|\$(?:bg|border|font)Color/i;
const STYLE_FUNCTION = /url\s*\(|image-set|image\s*\(|cross-fade|element\s*\(|src\s*\(|\\/i;

/** The parts of `source` inside shape data (`@{ … }`), as mermaid's lexer reads them. */
function shapeData(source: string): string[] {
  const parts: string[] = [];
  let start = source.indexOf('@{');
  while (start >= 0) {
    let i = start + 2;
    let quoted = false;
    for (; i < source.length; i++) {
      const ch = source[i];
      if (ch === '"') {
        quoted = !quoted;
      } else if (ch === '}' && !quoted) {
        break;
      }
    }
    parts.push(source.slice(start + 2, i));
    start = source.indexOf('@{', i);
  }
  return parts;
}

/** The front matter of `source` (between its first two `---` lines), or ''. */
function frontMatter(source: string): string {
  const match = /^---[ \t]*\r?\n([\s\S]*?)\r?\n---[ \t]*(?:\r?\n|$)/.exec(source);
  return match ? match[1] : '';
}

/**
 * True when drawing `source` could make the browser load something: such a diagram is never
 * handed to mermaid and stays a code block. Deliberately broad; a refused diagram is still
 * readable as code.
 */
export function isUnsafeDiagramSource(source: string): boolean {
  if (SHAPE_DATA_IMG.test(source)) {
    return true;
  }
  if (shapeData(source).some((data) => URL_TOKEN.test(data) || SHAPE_DATA_SUSPECT.test(data))) {
    return true;
  }
  if (STYLE_FUNCTION.test(frontMatter(source))) {
    return true;
  }
  return source.split('\n').some((line) => {
    if (LINK_LINE.test(line) && (URL_TOKEN.test(line) || /\bicon\b/i.test(line))) {
      return true;
    }
    return STYLE_LINE.test(line) && STYLE_FUNCTION.test(line);
  });
}

/** A DOMPurify instance of its own: mermaid's internal one keeps its own hooks. */
function createSvgPurifier(factory: DOMPurify): DOMPurify {
  const purify = factory(window);
  purify.addHook('uponSanitizeAttribute', (_node, data) => {
    const name = data.attrName;
    if (name === 'href' || name === 'xlink:href' || name === 'src') {
      if (isForeignReference(data.attrValue)) {
        data.keepAttr = false;
      }
    } else if (isForeignCss(data.attrValue)) {
      // `style`, the presentation attributes that take a URL (fill, stroke, filter, mask,
      // clip-path, marker-*, cursor) and anything else: a value that could load is dropped.
      data.keepAttr = false;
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
  if (!(root instanceof SVGSVGElement)) {
    return null;
  }
  // A stylesheet that could load something is dropped whole: rewriting CSS by pattern misses
  // escapes and the other image functions.
  for (const style of Array.from(root.querySelectorAll('style'))) {
    if (isForeignCss(style.textContent ?? '')) {
      style.remove();
    }
  }
  return root;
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
    if (isUnsafeDiagramSource(source)) {
      // Mermaid would load a URL while it lays the diagram out: it stays code, nothing loads.
      return null;
    }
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

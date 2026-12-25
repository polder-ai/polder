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
 * Colors: a diagram takes the app's look, not mermaid's own. Mermaid's `base` theme gets
 * `themeVariables` from the current theme (ThemeService) and brand colors (BrandingService),
 * through the same palette math that paints tokens.css (palette.util.ts): the page and muted
 * surfaces and text, a soft tint of the accent for nodes and of the secondary color for notes.
 * Every value is a `#rrggbb` this file computes; nothing from settings or CSS reaches mermaid as
 * a string. A text/fill pair below WCAG 2.2 AA (4.5:1) falls back to plain greys. A diagram's
 * own `%%{init}%%` or front matter cannot change the theme (`secure`); its `classDef`, `style`
 * and `linkStyle` colors still win, as in mermaid. A theme switch or new brand
 * colors draw the diagrams on screen again, in place; a draw whose look is outdated by the time
 * its turn comes is skipped.
 *
 * Size (#513): mermaid runs on the main thread and cannot be interrupted, so a diagram that would
 * hold the page stays code: `isTooLargeDiagram` (mermaid-limits.ts) counts, `maxEdges` bounds the
 * edges, and a diagram's own settings are ignored (`secure`), since a few characters there can
 * stall the layout too. Only `gitGraph` stays open: `mainBranchName` changes what a diagram says.
 * mermaid-limits.spec.ts checks the list against mermaid itself.
 *
 * Links (#513): `withoutWebLinks` takes a statement that only links to a web page out before
 * mermaid sees the source; every other link with a URL is refused as above.
 *
 * Streaming: the answer re-renders every animation frame, which replaces the figure. A diagram
 * that has been drawn is kept (per look and source, last `CACHE_SIZE`) and put back
 * synchronously, so it does not flicker; a block is laid out once per look.
 */

import { Injectable, InjectionToken, computed, effect, inject, untracked } from '@angular/core';
import { TranslocoService } from '@jsverse/transloco';
import type { DOMPurify } from 'dompurify';
import type { MermaidConfig } from 'mermaid';

import { MERMAID_SOURCE_CLASS } from '../app.highlight';
import { BrandingService } from '../services/branding.service';
import {
  DEFAULT_PALETTE,
  WCAG_TEXT_MIN,
  WCAG_UI_MIN,
  checkTheme,
  contrastRatio,
  isHexColor,
  type PaletteTheme,
  type ThemeColors,
} from '../services/palette.util';
import { ThemeService } from '../services/theme.service';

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
 * Settings for untrusted diagrams; `diagramLook` adds the colors. `secure` lists the keys a
 * diagram's own `%%{init}%%` or front matter may not change: all of them but `gitGraph` (mermaid
 * drops a secure key at any depth, also `flowchart.theme`).
 */
export const MERMAID_CONFIG: MermaidConfig = {
  startOnLoad: false,
  securityLevel: 'strict',
  htmlLabels: false,
  flowchart: { htmlLabels: false },
  suppressErrorRendering: true,
  theme: 'base',
  // Mermaid 12 lays out with ELK by default, which this build does not ship (the stub rejects):
  // without this every flowchart, ER and state diagram would stay code. A diagram's own
  // `layout: elk` is ignored; one that starts with `flowchart-elk` still stays code.
  layout: 'dagre',
  maxEdges: 300,
  secure: [
    'secure',
    'theme',
    'themeVariables',
    'themeCSS',
    'look',
    'handDrawnSeed',
    'layout',
    'maxTextSize',
    'maxEdges',
    'elk',
    'grid',
    'layered',
    'darkMode',
    'htmlLabels',
    'fontFamily',
    'altFontFamily',
    'logLevel',
    'securityLevel',
    'startOnLoad',
    'arrowMarkerAbsolute',
    'legacyMathML',
    'forceLegacyMathML',
    'deterministicIds',
    'deterministicIDSeed',
    'flowchart',
    'swimlane',
    'agentflow',
    'sequence',
    'gantt',
    'journey',
    'timeline',
    'class',
    'state',
    'er',
    'pie',
    'quadrantChart',
    'xyChart',
    'requirement',
    'architecture',
    'mindmap',
    'ishikawa',
    'kanban',
    'c4',
    'sankey',
    'packet',
    'block',
    'eventmodeling',
    'treeView',
    'treemap',
    'radar',
    'usecase',
    'venn',
    'cynefin',
    'railroad',
    'dompurifyConfig',
    'wrap',
    'fontSize',
    'markdownAutoWrap',
    'suppressErrorRendering',
  ],
};

// Colors. Each one is `#rrggbb`, from the brand colors of the current theme (validated where
// BrandingService reads them, and again here) or derived from them by palette.util.ts.

/** Text on a fill, `#rrggbb`. */
export interface ColorPair {
  text: string;
  fill: string;
}

/** The colors of a diagram in one theme, `#rrggbb`. */
export interface DiagramColors {
  /** The canvas: edge labels, titles and messages are drawn on it. */
  page: ColorPair;
  /** Clusters, subgraphs and alternate rows: the muted surface. */
  surface: ColorPair;
  /** Nodes, actors, entities: a soft tint of the accent. */
  node: ColorPair;
  /** Notes and secondary shapes: a soft tint of the secondary color. */
  note: ColorPair;
  /** Edges and arrowheads. */
  line: string;
  /** Cluster and grid lines. */
  border: string;
  nodeBorder: string;
  noteBorder: string;
}

/** Plain greys: the fallback for a color that is invalid or does not read. Each pair is 4.5:1+. */
export const NEUTRAL_DIAGRAM_COLORS: Readonly<Record<PaletteTheme, Readonly<DiagramColors>>> = {
  light: {
    page: { text: '#1f1f1f', fill: '#ffffff' },
    surface: { text: '#1f1f1f', fill: '#f2f2f2' },
    node: { text: '#1f1f1f', fill: '#f2f2f2' },
    note: { text: '#1f1f1f', fill: '#f2f2f2' },
    line: '#5c5c5c',
    border: '#c7c7c7',
    nodeBorder: '#5c5c5c',
    noteBorder: '#5c5c5c',
  },
  dark: {
    page: { text: '#ededed', fill: '#1a1a1a' },
    surface: { text: '#ededed', fill: '#262626' },
    node: { text: '#ededed', fill: '#262626' },
    note: { text: '#ededed', fill: '#262626' },
    line: '#a3a3a3',
    border: '#474747',
    nodeBorder: '#a3a3a3',
    noteBorder: '#a3a3a3',
  },
};

/** How much of the accent (or secondary color) a node (or note) fill holds over the page. */
const TINT: Readonly<Record<PaletteTheme, number>> = { light: 0.14, dark: 0.2 };

/** `value` in lower case when it is `#rrggbb`, else `fallback`. */
function hexOr(value: unknown, fallback: string): string {
  return isHexColor(value) ? value.toLowerCase() : fallback;
}

/** `a` mixed into `b` by `share` (0 to 1) per sRGB channel; `b` when either is not `#rrggbb`. */
export function mixColors(a: string, b: string, share: number): string {
  if (!isHexColor(a) || !isHexColor(b)) {
    return b;
  }
  const channel = (hex: string, i: number): number => parseInt(hex.slice(1 + i * 2, 3 + i * 2), 16);
  const t = Math.min(1, Math.max(0, share));
  return `#${[0, 1, 2]
    .map((i) => Math.round(channel(a, i) * t + channel(b, i) * (1 - t)))
    .map((v) => v.toString(16).padStart(2, '0'))
    .join('')}`;
}

/**
 * `pair` when both colors are `#rrggbb` and the text clears WCAG 2.2 AA for text (4.5:1) on the
 * fill, else `fallback`.
 */
export function readablePair(pair: ColorPair, fallback: ColorPair): ColorPair {
  return isHexColor(pair.text) &&
    isHexColor(pair.fill) &&
    contrastRatio(pair.text, pair.fill) >= WCAG_TEXT_MIN
    ? pair
    : fallback;
}

/** `color` when it is `#rrggbb` and clears 3:1 on `fill` (a graphic, WCAG 1.4.11), else `fallback`. */
function visibleOn(color: string, fill: string, fallback: string): string {
  return isHexColor(color) && isHexColor(fill) && contrastRatio(color, fill) >= WCAG_UI_MIN
    ? color
    : fallback;
}

/**
 * The diagram colors of `theme` for its brand colors: the neutrals palette.util.ts derives from
 * the accent (as tokens.css paints them), and soft tints of the accent and secondary color. An
 * invalid brand color counts as the default one, as in BrandingService; an invalid or unreadable
 * result falls back to NEUTRAL_DIAGRAM_COLORS.
 */
export function diagramColors(theme: PaletteTheme, colors: ThemeColors): DiagramColors {
  const neutral = NEUTRAL_DIAGRAM_COLORS[theme];
  const accent = hexOr(colors.accent, DEFAULT_PALETTE[theme].accent);
  const secondary = hexOr(colors.secondary, DEFAULT_PALETTE[theme].secondary);
  const { neutrals } = checkTheme(theme, { accent, secondary });
  const page = readablePair({ text: neutrals.fg, fill: neutrals.bg }, neutral.page);
  return {
    page,
    surface: readablePair({ text: neutrals.fg, fill: neutrals.bgMuted }, neutral.surface),
    node: readablePair(
      { text: neutrals.fg, fill: mixColors(accent, neutrals.bg, TINT[theme]) },
      neutral.node,
    ),
    note: readablePair(
      { text: neutrals.fg, fill: mixColors(secondary, neutrals.bg, TINT[theme]) },
      neutral.note,
    ),
    line: visibleOn(neutrals.fgMuted, page.fill, neutral.line),
    border: hexOr(neutrals.border, neutral.border),
    nodeBorder: hexOr(accent, neutral.nodeBorder),
    noteBorder: hexOr(secondary, neutral.noteBorder),
  };
}

/**
 * Mermaid's `themeVariables` (theme `base`) for `c`: the variables mermaid would otherwise derive
 * with its own hues or fix at white and grey. Only `#rrggbb` values pass, plus `darkMode`.
 */
export function mermaidThemeVariables(
  theme: PaletteTheme,
  c: DiagramColors,
): Record<string, string | boolean> {
  const colors: Record<string, string> = {
    background: c.page.fill,
    textColor: c.page.text,
    titleColor: c.page.text,
    edgeLabelBackground: c.page.fill,
    signalTextColor: c.page.text,
    lineColor: c.line,
    defaultLinkColor: c.line,
    arrowheadColor: c.line,
    signalColor: c.line,
    pieStrokeColor: c.line,
    pieOuterStrokeColor: c.line,
    primaryColor: c.node.fill,
    mainBkg: c.node.fill,
    nodeBkg: c.node.fill,
    primaryTextColor: c.node.text,
    nodeTextColor: c.node.text,
    primaryBorderColor: c.nodeBorder,
    nodeBorder: c.nodeBorder,
    secondaryColor: c.note.fill,
    secondaryTextColor: c.note.text,
    secondaryBorderColor: c.noteBorder,
    noteBkgColor: c.note.fill,
    noteTextColor: c.note.text,
    noteBorderColor: c.noteBorder,
    tertiaryColor: c.surface.fill,
    tertiaryTextColor: c.surface.text,
    tertiaryBorderColor: c.border,
    clusterBkg: c.surface.fill,
    clusterBorder: c.border,
    // ER attribute rows and gantt bands: white and light grey in mermaid, whatever the theme.
    rowOdd: c.page.fill,
    rowEven: c.surface.fill,
    attributeBackgroundColorOdd: c.page.fill,
    attributeBackgroundColorEven: c.surface.fill,
    altSectionBkgColor: c.page.fill,
    excludeBkgColor: c.surface.fill,
    doneTaskBkgColor: c.surface.fill,
    doneTaskBorderColor: c.border,
    gridColor: c.border,
  };
  return {
    darkMode: theme === 'dark',
    ...Object.fromEntries(Object.entries(colors).filter(([, value]) => isHexColor(value))),
  };
}

/** What a diagram is drawn with: mermaid's settings and the canvas behind the drawing. */
export interface DiagramLook {
  /** Identifies the colors; part of the cache key. */
  key: string;
  config: MermaidConfig;
  /** The canvas color, `#rrggbb`: the `background` the diagram was drawn for. */
  background: string;
}

/** The look of `theme` with its brand colors `colors`. */
export function diagramLook(theme: PaletteTheme, colors: ThemeColors): DiagramLook {
  const c = diagramColors(theme, colors);
  const themeVariables = mermaidThemeVariables(theme, c);
  return {
    key: JSON.stringify(themeVariables),
    config: { ...MERMAID_CONFIG, themeVariables },
    background: c.page.fill,
  };
}

/** Sanitized diagrams per look and source; Map insertion order is the LRU order. */
const CACHE_SIZE = 32;

/** Styles inside the shadow root: the page's styles do not reach the diagram, nor its out. */
const CANVAS_STYLE =
  ':host { display: block; }' +
  ' svg { display: block; max-width: 100%; height: auto; margin: 0 auto; }' +
  // In a layer, so that it also wins from an `!important` in the diagram's own stylesheet.
  ' @media (prefers-reduced-motion: reduce) {' +
  ' @layer still { * { animation: none !important; transition: none !important; } } }';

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

/** The front matter of `source` (between its first two `---` lines), all of it in doubt, or ''. */
function frontMatter(source: string): string {
  const match = /^---[ \t]*\r?\n([\s\S]*?)\r?\n---[ \t]*(?:\r?\n|$)/.exec(source);
  return match ? match[1] : source.startsWith('---') ? source : '';
}

/** True when `yaml` could hold an alias (`*a` of an `&a`): a few nested ones grow without end. */
function mayHoldYamlAlias(yaml: string): boolean {
  return yaml.includes('&') && yaml.includes('*');
}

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

/**
 * True when drawing `source` could make the browser load something: such a diagram is never
 * handed to mermaid and stays a code block. Deliberately broad; a refused diagram is still
 * readable as code.
 */
export function isUnsafeDiagramSource(source: string): boolean {
  if (SHAPE_DATA_IMG.test(source)) {
    return true;
  }
  if (
    shapeData(source).some(
      (data) => URL_TOKEN.test(data) || SHAPE_DATA_SUSPECT.test(data) || mayHoldYamlAlias(data),
    )
  ) {
    return true;
  }
  const settings = frontMatter(source);
  if (STYLE_FUNCTION.test(settings) || mayHoldYamlAlias(settings)) {
    return true;
  }
  return source.split('\n').some((line) => {
    if (LINK_LINE.test(line) && (URL_TOKEN.test(line) || /\bicon\b/i.test(line))) {
      return true;
    }
    return STYLE_LINE.test(line) && STYLE_FUNCTION.test(line);
  });
}

/**
 * A `click` or `link` statement that only opens a web page, whole: the target is one quoted
 * `http(s)` URL (after `@` in a sequence diagram), then at most a tooltip and a window name.
 */
const WEB_LINK =
  /(^|;)[ \t]*(?:(?:click|link)[ \t]+[^\s"';@]+[ \t]+(?:href[ \t]+)?"https?:\/\/[^\s"\\]*"(?:[ \t]+"[^"\n\\]*")?(?:[ \t]+_(?:self|blank|parent|top))?|link[ \t]+[^\n"';:@]+:[^\n"';:@]*@[ \t]*https?:\/\/[^\s"';\\]*)[ \t]*(?=;|\r?$)/gim;

/**
 * `source` without the statements that only link a node to a web page. The chat never shows a
 * link in a diagram, and mermaid would position the `<a>` around the node, which the sanitizer
 * takes off: the node would land in the corner.
 */
export function withoutWebLinks(source: string): string {
  return source.replace(WEB_LINK, '$1');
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
  // Nor does an animation in a `style` attribute (a diagram's own `style` line) stay: with
  // `!important` it would win from the reduced-motion rule in CANVAS_STYLE.
  for (const element of Array.from(root.querySelectorAll<SVGElement>('[style]'))) {
    for (const property of Array.from(element.style)) {
      if (/^(?:-webkit-)?(?:animation|transition)/.test(property)) {
        element.style.removeProperty(property);
      }
    }
  }
  return root;
}

/** A sanitized diagram, and the canvas color it was drawn for. */
interface Drawn {
  svg: SVGSVGElement;
  background: string;
}

/** The library, or its part for this diagram type, did not load: a page reload may help. */
const NOT_LOADED = 'not-loaded';

/** A diagram; null when the block is not one mermaid can or may draw. */
type Result = Drawn | typeof NOT_LOADED | null;

/** The browsers' messages for a dynamic import that failed (Chromium, Firefox, Safari). */
const IMPORT_FAILED = /dynamically imported module|importing a module script failed/i;

/** What a draw needs, loaded with the first diagram. */
interface Libraries {
  mermaid: MermaidApi;
  purify: DOMPurify;
  isTooLarge: (source: string) => boolean;
}

interface Entry {
  /** The result; undefined while pending. */
  drawn?: Result;
  /** Resolves to `drawn`, or to undefined when the look changed before its turn (not cached). */
  pending: Promise<Result | undefined>;
}

@Injectable({ providedIn: 'root' })
export class MermaidDiagramsService {
  private readonly loader = inject(MERMAID_LOADER);
  private readonly i18n = inject(TranslocoService);
  private readonly themes = inject(ThemeService);
  private readonly branding = inject(BrandingService);

  /** The look of the current theme and brand colors; equal colors give an equal look. */
  private readonly look = computed(
    () => {
      const theme = this.themes.theme();
      const { primaryColor, secondaryColor } = this.branding.branding();
      return diagramLook(theme, { accent: primaryColor[theme], secondary: secondaryColor[theme] });
    },
    { equal: (a, b) => a.key === b.key },
  );

  private readonly cache = new Map<string, Entry>();
  /** Figures on the page: the source they show and the look they were drawn with. */
  private readonly shown = new Map<HTMLElement, { source: string; key: string }>();
  private libraries: Promise<Libraries> | null = null;
  /** The end of the last render; mermaid's settings are global, so renders run one at a time. */
  private queue: Promise<unknown> = Promise.resolve();
  /** The key of the look mermaid is initialized with. */
  private configured: string | null = null;
  private renderCount = 0;

  constructor() {
    // A theme switch or new brand colors: draw the diagrams on the page again.
    effect(() => {
      this.look();
      untracked(() => {
        for (const figure of Array.from(this.shown.keys())) {
          this.restyle(figure);
        }
      });
    });
  }

  /**
   * Draws every closed Mermaid block in `root`: at once when its diagram is ready, else once
   * the library has laid it out (if the block is still on the page then).
   */
  enhance(root: HTMLElement): void {
    // Every render runs this, also after navigating away: forget figures that left the page.
    this.prune();
    for (const pre of Array.from(
      root.querySelectorAll<HTMLElement>(`pre.${MERMAID_SOURCE_CLASS}`),
    )) {
      const source = (pre.textContent ?? '').trim();
      if (source) {
        this.place(pre, source);
      }
    }
  }

  /** Waits until every diagram started so far has rendered or failed (tests). */
  async settled(): Promise<void> {
    // Again for the draws those started: one skipped for an outdated look starts a current one.
    const awaited = new Set<Promise<unknown>>();
    for (;;) {
      const fresh = Array.from(this.cache.values(), (entry) => entry.pending).filter(
        (pending) => !awaited.has(pending),
      );
      if (fresh.length === 0) {
        return;
      }
      fresh.forEach((pending) => awaited.add(pending));
      await Promise.all(fresh);
    }
  }

  /** Mounts the diagram of `source` in the current look in the place of `pre`, now or once drawn. */
  private place(pre: HTMLElement, source: string): void {
    const look = this.look();
    const entry = this.entry(source, look);
    if (entry.drawn !== undefined) {
      this.mount(pre, source, look.key, entry.drawn);
      return;
    }
    void entry.pending.then((drawn) => {
      if (!pre.isConnected) {
        return;
      }
      if (drawn === undefined) {
        // The look changed before this draw's turn: draw in the current one.
        this.place(pre, source);
      } else {
        this.mount(pre, source, look.key, drawn);
      }
    });
  }

  /** Forgets the figures a re-render or a navigation took off the page. */
  private prune(): void {
    for (const figure of Array.from(this.shown.keys())) {
      if (!figure.isConnected) {
        this.shown.delete(figure);
      }
    }
  }

  private entry(source: string, look: DiagramLook): Entry {
    const key = `${look.key}\n${source}`;
    const hit = this.cache.get(key);
    if (hit) {
      this.cache.delete(key);
      this.cache.set(key, hit);
      return hit;
    }
    const entry: Entry = { pending: Promise.resolve(null) };
    entry.pending = this.draw(source, look).then((drawn) => {
      if (drawn === undefined) {
        // Skipped for an outdated look: nothing to keep.
        if (this.cache.get(key) === entry) {
          this.cache.delete(key);
        }
      } else {
        entry.drawn = drawn;
      }
      return drawn;
    });
    this.cache.set(key, entry);
    if (this.cache.size > CACHE_SIZE) {
      this.cache.delete(this.cache.keys().next().value as string);
    }
    return entry;
  }

  private load(): Promise<Libraries> {
    this.libraries ??= Promise.all([
      this.loader(),
      import('dompurify'),
      import('./mermaid-limits'),
    ]).then(
      ([mermaid, dompurify, limits]) => ({
        mermaid,
        purify: createSvgPurifier(dompurify.default),
        isTooLarge: limits.isTooLargeDiagram,
      }),
      (error: unknown) => {
        // Tried again for the next new diagram: a network failure may be over (some browsers keep
        // the failed chunk until a reload). The block that failed stays code, with a note.
        this.libraries = null;
        throw error;
      },
    );
    return this.libraries;
  }

  /** Runs `task` after every render queued before it, so no render sees another look's settings. */
  private serialize<T>(task: () => Promise<T>): Promise<T> {
    const run = this.queue.then(task);
    this.queue = run.catch(() => undefined);
    return run;
  }

  /**
   * The sanitized diagram of `source`; null when it does not parse or the library fails,
   * undefined when `look` is no longer current when its turn comes (nothing is drawn).
   */
  private async draw(source: string, look: DiagramLook): Promise<Result | undefined> {
    const text = withoutWebLinks(source);
    if (isUnsafeDiagramSource(text)) {
      // Mermaid would load a URL while it lays the diagram out: it stays code, nothing loads.
      return null;
    }
    const id = `pl-mermaid-${++this.renderCount}`;
    let libraries: Libraries;
    try {
      libraries = await this.load();
    } catch {
      return NOT_LOADED;
    }
    const { mermaid, purify, isTooLarge } = libraries;
    if (isTooLarge(text)) {
      // It would hold the page: it stays code.
      return null;
    }
    try {
      const rendered = await this.serialize(async () => {
        if (look.key !== this.look().key) {
          // Rapid theme or brand changes: only the current look is drawn.
          return undefined;
        }
        if (this.configured !== look.key) {
          this.configured = null;
          mermaid.initialize(look.config);
          this.configured = look.key;
        }
        return mermaid.render(id, text);
      });
      if (rendered === undefined) {
        return undefined;
      }
      const root = sanitizeDiagramSvg(purify, rendered.svg);
      return root ? { svg: root, background: look.background } : null;
    } catch (error) {
      // Mermaid imports the code of a diagram type when it meets the first one. Anything else:
      // not a diagram mermaid can draw. The block stays code; the source is not logged.
      return error instanceof TypeError && IMPORT_FAILED.test(error.message) ? NOT_LOADED : null;
    } finally {
      // Mermaid lays out in a temporary element of the page; never leave one behind.
      document.getElementById(`d${id}`)?.remove();
    }
  }

  /** Replaces `pre` with the diagram and the code behind a toggle; leaves it when `drawn` is null. */
  private mount(pre: HTMLElement, source: string, key: string, drawn: Result): void {
    if (!drawn) {
      return;
    }
    const doc = pre.ownerDocument;
    if (drawn === NOT_LOADED) {
      if (!pre.nextElementSibling?.classList.contains('pl-mermaid-note')) {
        const note = doc.createElement('p');
        note.className = 'pl-mermaid-note';
        note.textContent = this.i18n.translate('chat.diagram.notLoaded');
        pre.after(note);
      }
      return;
    }
    const figure = doc.createElement('figure');
    figure.className = 'pl-mermaid';

    const canvas = doc.createElement('div');
    canvas.className = 'pl-mermaid-canvas';
    canvas.setAttribute('role', 'img');
    canvas.setAttribute('aria-label', this.i18n.translate('chat.diagram.label'));
    canvas.attachShadow({ mode: 'open' });
    this.paint(canvas, drawn);

    const details = doc.createElement('details');
    details.className = 'pl-mermaid-code';
    const summary = doc.createElement('summary');
    summary.textContent = this.i18n.translate('chat.diagram.showCode');

    pre.replaceWith(figure);
    details.append(summary, pre);
    figure.append(canvas, details);

    // Streaming replaces the figure every frame: do not let the old ones pile up.
    this.prune();
    this.shown.set(figure, { source, key });
    // The look changed while this one was drawn.
    this.restyle(figure);
  }

  /** Puts `drawn` in `canvas`'s shadow root; the canvas takes the color it was drawn for. */
  private paint(canvas: HTMLElement, drawn: Drawn): void {
    const doc = canvas.ownerDocument;
    const style = doc.createElement('style');
    style.textContent = CANVAS_STYLE;
    canvas.shadowRoot?.replaceChildren(style, doc.importNode(drawn.svg, true));
    canvas.style.backgroundColor = drawn.background;
  }

  /**
   * Draws `figure`'s diagram again when the look changed since it was drawn, and swaps it in
   * once done; the old drawing stays until then. Not when the figure left the page, nor when
   * the look changed again meanwhile (that change restyles it itself; the outdated draw is
   * skipped, or its result left unused).
   */
  private restyle(figure: HTMLElement): void {
    const shown = this.shown.get(figure);
    if (!shown) {
      return;
    }
    if (!figure.isConnected) {
      this.shown.delete(figure);
      return;
    }
    const look = this.look();
    if (shown.key === look.key) {
      return;
    }
    void this.entry(shown.source, look).pending.then((drawn) => {
      const canvas = figure.querySelector<HTMLElement>('.pl-mermaid-canvas');
      if (
        drawn &&
        drawn !== NOT_LOADED &&
        canvas &&
        figure.isConnected &&
        look.key === this.look().key
      ) {
        this.paint(canvas, drawn);
        shown.key = look.key;
      }
    });
  }
}

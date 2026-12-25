/**
 * Mermaid diagrams in chat answers (#362): a closed ```mermaid block becomes a sanitized SVG,
 * drawn by a lazily loaded library (a stand-in here: real mermaid needs a layout engine jsdom
 * does not have). DOMPurify is the real one.
 */

import { signal } from '@angular/core';
import { TestBed } from '@angular/core/testing';
import type { MermaidConfig } from 'mermaid';
import { vi } from 'vitest';

import { MAX_DIAGRAM_CHARS, MERMAID_SOURCE_CLASS, renderChatMarkdown } from '../app.highlight';
import { BrandingService, DEFAULT_BRANDING, type Branding } from '../services/branding.service';
import { DEFAULT_PALETTE, checkTheme, contrastRatio, isHexColor } from '../services/palette.util';
import { ThemeService } from '../services/theme.service';
import { MarkdownComponent } from './markdown.component';
import {
  MERMAID_LOADER,
  MermaidDiagramsService,
  NEUTRAL_DIAGRAM_COLORS,
  diagramColors,
  diagramLook,
  isForeignCss,
  isUnsafeDiagramSource,
  mermaidThemeVariables,
  mixColors,
  readablePair,
  type MermaidApi,
} from './mermaid-diagrams.service';

const DIAGRAM = '```mermaid\nerDiagram\n    CUSTOMER ||--o{ ORDER : places\n```';
const ANSWER = `The schema [1]:\n\n${DIAGRAM}\n\nDone.`;

const SAFE_SVG =
  '<svg id="pl-mermaid-1" xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 50">' +
  '<style>#pl-mermaid-1 .entity { fill: #eee; }</style>' +
  '<defs><marker id="arrow"><path d="M0,0 L5,5"></path></marker></defs>' +
  '<g class="entity"><rect width="40" height="20"></rect><text x="2" y="12">CUSTOMER</text></g>' +
  '<path d="M40,10 L60,10" marker-end="url(#arrow)"></path>' +
  '</svg>';

const HOSTILE_SVG =
  '<svg id="pl-mermaid-1" xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" onload="alert(1)">' +
  '<style>@import url(https://example.com/font.css); #pl-mermaid-1 .a { fill: url(https://example.com/x.png); stroke: url(#grad); }</style>' +
  '<script>alert(2)</script>' +
  '<a href="javascript:alert(3)"><text>link</text></a>' +
  '<a xlink:href="https://example.com/"><text>away</text></a>' +
  '<g onclick="alert(4)" style="fill: url(https://example.com/y.png)"><text>ORDER</text></g>' +
  '<foreignObject><div xmlns="http://www.w3.org/1999/xhtml"><img src="https://example.com/z.png"></div></foreignObject>' +
  '<image href="https://example.com/i.png"></image>' +
  '<linearGradient id="grad"></linearGradient>' +
  '</svg>';

/** The brand colors the service sees (BrandingService stand-in: its signal, nothing loaded). */
const branding = signal<Branding>(DEFAULT_BRANDING);

/** A mermaid stand-in that draws `svg`, or fails to parse when `svg` is an Error. */
function fakeMermaid(svg: string | Error) {
  const api = {
    initialize: vi.fn(),
    render: vi.fn(async () => {
      if (svg instanceof Error) {
        throw svg;
      }
      return { svg };
    }),
  } satisfies MermaidApi;
  const loader = vi.fn(async () => api as MermaidApi);
  TestBed.configureTestingModule({
    providers: [
      { provide: MERMAID_LOADER, useValue: loader },
      { provide: BrandingService, useValue: { branding } },
    ],
  });
  return { api, loader };
}

/** Back to the light theme and the default brand: ThemeService persists the theme. */
function resetLook(): void {
  branding.set(DEFAULT_BRANDING);
  localStorage.removeItem('polder.theme');
  document.documentElement.removeAttribute('data-theme');
  document.documentElement.style.colorScheme = '';
}

beforeEach(resetLook);
afterEach(resetLook);

async function renderAnswer(data: string) {
  const fixture = TestBed.createComponent(MarkdownComponent);
  fixture.componentRef.setInput('data', data);
  fixture.detectChanges();
  await TestBed.inject(MermaidDiagramsService).settled();
  await fixture.whenStable();
  return { fixture, el: fixture.nativeElement as HTMLElement };
}

function diagramSvg(el: HTMLElement): SVGSVGElement | null {
  return el.querySelector('.pl-mermaid-canvas')?.shadowRoot?.querySelector('svg') ?? null;
}

/** The settings of the `n`th call to mermaid.initialize (0-based; -1 is the last). */
function initConfig(api: { initialize: { mock: { calls: unknown[][] } } }, n = -1): MermaidConfig {
  return api.initialize.mock.calls.at(n)![0] as MermaidConfig;
}

/** A tick for effects, then every draw it started. */
async function settle(): Promise<void> {
  TestBed.tick();
  await TestBed.inject(MermaidDiagramsService).settled();
  await new Promise((resolve) => setTimeout(resolve));
}

describe('Mermaid fences in the chat renderer', () => {
  it('marks a closed mermaid block, and only a closed one', () => {
    expect(renderChatMarkdown(DIAGRAM)).toContain(`<pre class="${MERMAID_SOURCE_CLASS}">`);
    expect(renderChatMarkdown('~~~ Mermaid\ngraph TD\n~~~')).toContain(MERMAID_SOURCE_CLASS);
    expect(renderChatMarkdown('```mermaid\nerDiagram\n    CUSTOMER')).not.toContain(
      MERMAID_SOURCE_CLASS,
    );
    expect(renderChatMarkdown('```ts\nconst a = 1;\n```')).not.toContain(MERMAID_SOURCE_CLASS);
  });

  it('does not count a tab-indented or deeply indented closing line as the closing fence', () => {
    // CommonMark: a closing fence has at most three spaces of indent, so these lines are
    // content and the block is still open, as the indexer (diagram_chunks.py) reads it.
    expect(renderChatMarkdown('```mermaid\ngraph TD\n\t```')).not.toContain(MERMAID_SOURCE_CLASS);
    expect(renderChatMarkdown('```mermaid\ngraph TD\n    ```')).not.toContain(MERMAID_SOURCE_CLASS);
    expect(renderChatMarkdown('```mermaid\ngraph TD\n   ```')).toContain(MERMAID_SOURCE_CLASS);
  });

  it('escapes the source and leaves a block over the size cap as code', () => {
    expect(renderChatMarkdown('```mermaid\nA["<b>x</b>"]\n```')).toContain(
      'A[&quot;&lt;b&gt;x&lt;/b&gt;&quot;]',
    );
    const huge = '```mermaid\ngraph TD\n' + 'A-->B\n'.repeat(MAX_DIAGRAM_CHARS / 5) + '```';
    expect(renderChatMarkdown(huge)).not.toContain(MERMAID_SOURCE_CLASS);
  });
});

describe('MermaidDiagramsService in <markdown>', () => {
  it('draws a closed block as an SVG through the lazy loader, with the code behind a toggle', async () => {
    const { api, loader } = fakeMermaid(SAFE_SVG);

    const { el } = await renderAnswer(ANSWER);

    expect(loader).toHaveBeenCalledTimes(1);
    expect(api.initialize).toHaveBeenCalledWith(
      expect.objectContaining({
        securityLevel: 'strict',
        htmlLabels: false,
        startOnLoad: false,
        layout: 'dagre',
        secure: expect.arrayContaining(['securityLevel', 'htmlLabels', 'flowchart', 'themeCSS']),
      }),
    );
    expect(api.render).toHaveBeenCalledWith(
      expect.stringMatching(/^pl-mermaid-\d+$/),
      'erDiagram\n    CUSTOMER ||--o{ ORDER : places',
    );
    const svg = diagramSvg(el);
    expect(svg).not.toBeNull();
    expect(svg!.querySelector('text')?.textContent).toBe('CUSTOMER');
    expect(svg!.querySelector('path[marker-end]')?.getAttribute('marker-end')).toBe('url(#arrow)');
    const canvas = el.querySelector('figure.pl-mermaid .pl-mermaid-canvas');
    expect(canvas?.getAttribute('role')).toBe('img');
    expect(canvas?.getAttribute('aria-label')).toBe('Diagram');
    expect(el.querySelector('figure.pl-mermaid details summary')?.textContent).toBe('Show code');
    expect(el.querySelector('figure.pl-mermaid details pre code')?.textContent).toContain(
      'erDiagram',
    );
    expect(el.querySelector('p')?.textContent).toContain('The schema');
  });

  it('loads nothing for an answer without a closed mermaid block', async () => {
    const { loader } = fakeMermaid(SAFE_SVG);

    const { el } = await renderAnswer('```mermaid\nerDiagram\n    CUSTOMER ||--o{');

    expect(loader).not.toHaveBeenCalled();
    expect(el.querySelector('figure')).toBeNull();
    expect(el.querySelector('pre code')?.textContent).toContain('erDiagram');
  });

  it('keeps a block that does not parse as code', async () => {
    const { api } = fakeMermaid(new Error('Parse error on line 2'));

    const { el } = await renderAnswer(ANSWER);

    expect(api.render).toHaveBeenCalledTimes(1);
    expect(el.querySelector('figure')).toBeNull();
    expect(el.querySelector(`pre.${MERMAID_SOURCE_CLASS} code`)?.textContent).toContain(
      'erDiagram',
    );
  });

  it('puts a drawn diagram back at once when the answer renders again', async () => {
    const { api } = fakeMermaid(SAFE_SVG);
    const { fixture, el } = await renderAnswer(ANSWER);

    fixture.componentInstance.render(`${ANSWER}\n\nMore text.`);

    expect(diagramSvg(el)).not.toBeNull();
    expect(api.render).toHaveBeenCalledTimes(1);
  });

  it('sanitizes the SVG: no scripts, handlers, links, foreign content or remote URLs', async () => {
    fakeMermaid(HOSTILE_SVG);

    const { el } = await renderAnswer(ANSWER);

    const svg = diagramSvg(el);
    expect(svg).not.toBeNull();
    const markup = svg!.outerHTML;
    expect(svg!.querySelector('script')).toBeNull();
    expect(svg!.querySelector('a')).toBeNull();
    expect(svg!.querySelector('foreignObject, foreignobject, image, img')).toBeNull();
    expect(svg!.hasAttribute('onload')).toBe(false);
    expect(markup).not.toMatch(/onclick|onload|javascript:|alert|example\.com|@import/i);
    // What is not dangerous stays: the text, and references inside the diagram. The stylesheet
    // that held a remote URL is gone whole.
    expect(svg!.textContent).toContain('ORDER');
    expect(svg!.querySelector('style')).toBeNull();
    expect(svg!.querySelector('linearGradient, lineargradient')).not.toBeNull();
    // Nothing reached the page outside the shadow root.
    expect(el.querySelector('svg')).toBeNull();
  });

  it('keeps a stylesheet without remote references, with its references to the diagram', async () => {
    fakeMermaid(SAFE_SVG.replace('fill: #eee;', 'fill: #eee; stroke: url(#arrow);'));

    const { el } = await renderAnswer(ANSWER);

    expect(diagramSvg(el)?.querySelector('style')?.textContent).toContain('url(#arrow)');
  });

  it('tells CSS that could load something from CSS that cannot', () => {
    for (const css of [
      '@import "https://example.com/a.css";',
      ".a{fill:url( 'https://example.com/b' )}",
      '.a{fill:URL(x.png)}',
      '.a{fill:u\\72l(https://example.com/a)}',
      '.a{fill:\\75rl(x)}',
      '.a{background:image-set("https://example.com/a.png" 1x)}',
      '.a{background:-webkit-image-set(url(#x) 1x)}',
      '.a{background:image("https://example.com/a.png")}',
      '.a{background:cross-fade(50% "https://example.com/a.png", red)}',
      '.a{background:element(#x)}',
      '.a{background:src("https://example.com/a.png")}',
    ]) {
      expect(isForeignCss(css), css).toBe(true);
    }
    for (const css of ['.a{fill:#eee;stroke:url(#m)}', ".a{marker-end:url('#arrow')}", '']) {
      expect(isForeignCss(css), css).toBe(false);
    }
  });
});

describe('CSS bypasses in the drawn SVG', () => {
  const svgWith = (inside: string) =>
    '<svg id="pl-mermaid-1" xmlns="http://www.w3.org/2000/svg" viewBox="0 0 10 10">' +
    inside +
    '<text>KEEP</text></svg>';

  it.each([
    ['an escaped url()', '.a{fill:u\\72l(https://example.com/a.png)}'],
    ['an escape anywhere', '.a{font-family:"\\66 oo"}'],
    ['image-set()', '.a{background:image-set("https://example.com/a.png" 1x)}'],
    ['image()', '.a{background:image("https://example.com/a.png")}'],
    ['cross-fade()', '.a{background:cross-fade(50% "https://example.com/a.png", red)}'],
    ['element()', '.a{background:element(#x)}'],
    ['src()', '.a{background:src("https://example.com/a.png")}'],
    ['a relative url()', '.a{fill:url(a.png)}'],
  ])('drops a <style> with %s', async (_name, css) => {
    fakeMermaid(svgWith(`<style>${css}</style>`));

    const { el } = await renderAnswer(ANSWER);

    const svg = diagramSvg(el);
    expect(svg?.textContent).toContain('KEEP');
    expect(svg!.querySelector('style')).toBeNull();
  });

  it.each([
    'fill',
    'stroke',
    'filter',
    'mask',
    'clip-path',
    'marker-start',
    'marker-mid',
    'marker-end',
    // `cursor` is not in DOMPurify's SVG profile: it is dropped whatever its value.
  ])('drops a %s attribute with a remote, escaped or image-set URL', async (attr) => {
    fakeMermaid(
      svgWith(
        `<rect id="r1" ${attr}="url(https://example.com/a.png)"></rect>` +
          `<rect id="r2" ${attr}="u\\72l(https://example.com/a.png)"></rect>` +
          `<rect id="r3" ${attr}="image-set('https://example.com/a.png' 1x)"></rect>` +
          `<rect id="r4" ${attr}="url(#keep)"></rect>`,
      ),
    );

    const { el } = await renderAnswer(ANSWER);

    const svg = diagramSvg(el)!;
    for (const id of ['r1', 'r2', 'r3']) {
      expect(svg.querySelector(`#${id}`)?.hasAttribute(attr), id).toBe(false);
    }
    expect(svg.querySelector('#r4')?.getAttribute(attr)).toBe('url(#keep)');
    expect(svg.outerHTML).not.toContain('example.com');
  });

  it('drops a style attribute with an escape or another image function', async () => {
    fakeMermaid(
      svgWith(
        '<rect id="r1" style="fill:u\\72l(https://example.com/a.png)"></rect>' +
          '<rect id="r2" style="fill:cross-fade(url(#a), red)"></rect>' +
          '<rect id="r3" style="fill:#eee"></rect>',
      ),
    );

    const { el } = await renderAnswer(ANSWER);

    const svg = diagramSvg(el)!;
    expect(svg.querySelector('#r1')?.hasAttribute('style')).toBe(false);
    expect(svg.querySelector('#r2')?.hasAttribute('style')).toBe(false);
    expect(svg.querySelector('#r3')?.getAttribute('style')).toBe('fill:#eee');
  });
});

describe('Diagram sources that would load something while mermaid lays them out', () => {
  it.each([
    ['an image shape', 'flowchart TD\n  A@{ img: "https://example.com/a.png", label: "x" }'],
    ['an image shape, quoted and spaced key', "flowchart TD\n  A@{ 'IMG' :  'a.png' }"],
    ['an image shape over lines', 'flowchart TD\n  A@{\n    shape: image\n    Img: x.png\n  }'],
    ['a YAML-escaped key', 'flowchart TD\n  A@{ "i\\x6dg": "a.png" }'],
    ['a URL in shape data', 'flowchart TD\n  A@{ icon: "//example.com/a" }'],
    ['a data: URL in shape data', 'flowchart TD\n  A@{ label: "data:image/png;base64,AAAA" }'],
    ['a click link', 'flowchart TD\n  A-->B\n  click A "https://example.com/"'],
    ['an href link', 'flowchart TD\n  A-->B\n  click A href "//example.com/"'],
    ['a class link', 'classDiagram\n  class A\n  link A "http://example.com/"'],
    ['an actor icon', 'sequenceDiagram\n  participant A\n  properties A: {"icon": "a.png"}'],
    ['a style url()', 'flowchart TD\n  A-->B\n  style A fill:url(https://example.com/a.png)'],
    ['a classDef escape', 'flowchart TD\n  A-->B\n  classDef c fill:u\\72l(x)'],
    ['a classDef image-set', 'flowchart TD\n  classDef c fill:image-set("a.png" 1x)'],
    ['a linkStyle image()', 'flowchart TD\n  A-->B\n  linkStyle 0 stroke:image(a.png)'],
    ['a C4 style', 'C4Context\n  Person(a, "A")\n  UpdateElementStyle(a, $bgColor="url(a.png)")'],
    [
      'a C4 border color',
      'C4Context\n  Person(a, "A")\n  UpdateRelStyle(a, b, $borderColor="\\72")',
    ],
    [
      'an escaped theme variable',
      '%%{init: {"themeVariables": {"primaryColor": "\\u0075rl(a)"}}}%%\nflowchart TD\n  A-->B',
    ],
    [
      'front matter with url()',
      '---\nconfig:\n  themeVariables:\n    primaryColor: url(a)\n---\nflowchart TD\n  A-->B',
    ],
  ])('refuses %s', (_name, source) => {
    expect(isUnsafeDiagramSource(source)).toBe(true);
  });

  it.each([
    ['an ER diagram', 'erDiagram\n    CUSTOMER ||--o{ ORDER : places'],
    ['shape data without an image', 'flowchart TD\n  A@{ shape: rect, label: "Start" }'],
    [
      'plain styles',
      'flowchart TD\n  A-->B\n  style A fill:#f9f,stroke:#333\n  classDef c fill:#eee',
    ],
    ['a callback-free click', 'flowchart TD\n  A-->B\n  click A callback'],
    ['a URL in a label', 'flowchart TD\n  A["see https://example.com/"]-->B'],
  ])('draws %s', (_name, source) => {
    expect(isUnsafeDiagramSource(source)).toBe(false);
  });

  it('never hands such a source to mermaid, and the block stays code', async () => {
    const { api, loader } = fakeMermaid(SAFE_SVG);

    const { el } = await renderAnswer(
      '```mermaid\nflowchart TD\n  A@{ img: "https://example.com/a.png" }\n```',
    );

    expect(api.render).not.toHaveBeenCalled();
    expect(loader).not.toHaveBeenCalled();
    expect(el.querySelector('figure')).toBeNull();
    expect(el.querySelector(`pre.${MERMAID_SOURCE_CLASS} code`)?.textContent).toContain('img');
  });
});

/** `#rrggbb` as the browser reports an inline color. */
function rgb(hex: string): string {
  const [r, g, b] = [1, 3, 5].map((i) => parseInt(hex.slice(i, i + 2), 16));
  return `rgb(${r}, ${g}, ${b})`;
}

describe('Diagram colors follow the app theme and brand colors', () => {
  it('initializes mermaid with the base theme and only #rrggbb colors, and locks the theme', async () => {
    const { api } = fakeMermaid(SAFE_SVG);

    const { el } = await renderAnswer(ANSWER);

    const config = initConfig(api);
    const light = diagramLook('light', DEFAULT_PALETTE.light);
    expect(config.theme).toBe('base');
    expect(config.securityLevel).toBe('strict');
    expect(config.secure).toEqual(expect.arrayContaining(['theme', 'themeVariables', 'darkMode']));
    expect(config.themeVariables).toEqual(light.config.themeVariables);
    expect(config.themeVariables.darkMode).toBe(false);
    for (const [name, value] of Object.entries(config.themeVariables as object)) {
      if (name !== 'darkMode') {
        expect(isHexColor(value), name).toBe(true);
      }
    }
    // The canvas is the page, not a white card.
    const canvas = el.querySelector<HTMLElement>('.pl-mermaid-canvas')!;
    expect(canvas.style.backgroundColor).toBe(rgb(light.background));
  });

  it('draws the diagrams on the page again, in place, when the theme switches', async () => {
    const { api } = fakeMermaid(SAFE_SVG);
    const { el } = await renderAnswer(ANSWER);
    const figure = el.querySelector('figure.pl-mermaid');
    const canvas = el.querySelector<HTMLElement>('.pl-mermaid-canvas')!;
    const lightSvg = diagramSvg(el);

    TestBed.inject(ThemeService).set('dark');
    await settle();

    const dark = diagramLook('dark', DEFAULT_PALETTE.dark);
    expect(api.render).toHaveBeenCalledTimes(2);
    expect(initConfig(api).themeVariables).toEqual(dark.config.themeVariables);
    expect(initConfig(api).themeVariables.darkMode).toBe(true);
    expect(el.querySelector('figure.pl-mermaid')).toBe(figure);
    expect(diagramSvg(el)).not.toBeNull();
    expect(diagramSvg(el)).not.toBe(lightSvg);
    expect(canvas.style.backgroundColor).toBe(rgb(dark.background));

    // Back to light: that drawing is still cached under its own look, nothing is laid out.
    TestBed.inject(ThemeService).set('light');
    await settle();

    expect(api.render).toHaveBeenCalledTimes(2);
    expect(canvas.style.backgroundColor).toBe(
      rgb(diagramLook('light', DEFAULT_PALETTE.light).background),
    );
  });

  it('draws again with new brand colors', async () => {
    const { api } = fakeMermaid(SAFE_SVG);
    await renderAnswer(ANSWER);

    branding.set({ ...DEFAULT_BRANDING, primaryColor: { light: '#1f5fa8', dark: '#9cc3f0' } });
    await settle();

    const blue = diagramColors('light', {
      accent: '#1f5fa8',
      secondary: DEFAULT_PALETTE.light.secondary,
    });
    expect(api.render).toHaveBeenCalledTimes(2);
    expect(initConfig(api).themeVariables.nodeBorder).toBe('#1f5fa8');
    expect(initConfig(api).themeVariables.primaryColor).toBe(blue.node.fill);
    expect(initConfig(api).themeVariables.background).toBe(blue.page.fill);
  });

  it('draws each figure once for the last of several rapid theme and brand changes', async () => {
    const { api } = fakeMermaid(SAFE_SVG);
    const answer = ['A', 'B', 'C']
      .map((name) => `\`\`\`mermaid\nflowchart TD\n  ${name}-->Z\n\`\`\``)
      .join('\n\n');
    const { el } = await renderAnswer(answer);
    expect(api.render).toHaveBeenCalledTimes(3);

    // Each change is a new look, and each starts a redraw of the three figures.
    const theme = TestBed.inject(ThemeService);
    const accents = ['#1f5fa8', '#8a3ffc', '#b3261e', '#0b7285', '#5c940d'];
    accents.forEach((accent, i) => {
      branding.set({ ...DEFAULT_BRANDING, primaryColor: { light: accent, dark: accent } });
      theme.set(i % 2 === 0 ? 'dark' : 'light');
      TestBed.tick();
    });
    await settle();

    // Only the last look is laid out; the outdated draws never reach mermaid.
    const last = diagramLook('dark', {
      accent: '#5c940d',
      secondary: DEFAULT_PALETTE.dark.secondary,
    });
    expect(api.render).toHaveBeenCalledTimes(6);
    expect(initConfig(api).themeVariables).toEqual(last.config.themeVariables);
    for (const canvas of Array.from(el.querySelectorAll<HTMLElement>('.pl-mermaid-canvas'))) {
      expect(canvas.style.backgroundColor).toBe(rgb(last.background));
    }

    // Nothing was kept for a skipped look: going back to one draws it.
    branding.set({ ...DEFAULT_BRANDING, primaryColor: { light: '#1f5fa8', dark: '#1f5fa8' } });
    await settle();

    const first = diagramLook('dark', {
      accent: '#1f5fa8',
      secondary: DEFAULT_PALETTE.dark.secondary,
    });
    expect(api.render).toHaveBeenCalledTimes(9);
    for (const canvas of Array.from(el.querySelectorAll<HTMLElement>('.pl-mermaid-canvas'))) {
      expect(canvas.style.backgroundColor).toBe(rgb(first.background));
    }
  });

  it('draws a block whose draw was skipped for an outdated look in the current one', async () => {
    const { api } = fakeMermaid(SAFE_SVG);
    const fixture = TestBed.createComponent(MarkdownComponent);
    fixture.componentRef.setInput('data', ANSWER);
    fixture.detectChanges();
    // Before the draw's turn comes.
    TestBed.inject(ThemeService).set('dark');
    await settle();

    const dark = diagramLook('dark', DEFAULT_PALETTE.dark);
    const el = fixture.nativeElement as HTMLElement;
    expect(api.render).toHaveBeenCalledTimes(1);
    expect(diagramSvg(el)).not.toBeNull();
    expect(el.querySelector<HTMLElement>('.pl-mermaid-canvas')!.style.backgroundColor).toBe(
      rgb(dark.background),
    );
  });

  it('forgets figures that left the page when the next answer renders', async () => {
    fakeMermaid(SAFE_SVG);
    const { fixture } = await renderAnswer(ANSWER);
    const service = TestBed.inject(MermaidDiagramsService);
    // White-box: the figures the service would draw again on a theme switch.
    const shown = (service as unknown as { shown: Map<HTMLElement, unknown> }).shown;
    expect(shown.size).toBe(1);

    // Navigating away removes the answer; the next page renders one without a diagram.
    (fixture.nativeElement as HTMLElement).remove();
    await renderAnswer('No diagram here.');

    expect(shown.size).toBe(0);
  });

  it('never starts a render under other settings while one runs', async () => {
    const log: string[] = [];
    let release!: () => void;
    const gate = new Promise<void>((resolve) => (release = resolve));
    const api = {
      initialize: vi.fn((config: MermaidConfig) => {
        log.push(`init ${config.themeVariables.darkMode ? 'dark' : 'light'}`);
      }),
      render: vi.fn(async (_id: string, text: string) => {
        const name = text.includes('CUSTOMER') ? 'A' : 'B';
        log.push(`start ${name}`);
        if (name === 'A') {
          await gate;
        }
        log.push(`end ${name}`);
        return { svg: SAFE_SVG };
      }),
    } satisfies MermaidApi;
    TestBed.configureTestingModule({
      providers: [
        { provide: MERMAID_LOADER, useValue: async () => api },
        { provide: BrandingService, useValue: { branding } },
      ],
    });

    const first = TestBed.createComponent(MarkdownComponent);
    first.componentRef.setInput('data', ANSWER);
    first.detectChanges();
    await vi.waitFor(() => expect(log).toContain('start A'));
    TestBed.inject(ThemeService).set('dark');
    TestBed.tick();
    const second = TestBed.createComponent(MarkdownComponent);
    second.componentRef.setInput('data', '```mermaid\nflowchart TD\n  X-->Y\n```');
    second.detectChanges();
    await new Promise((resolve) => setTimeout(resolve));

    expect(log).toEqual(['init light', 'start A']);

    release();
    await settle();

    expect(log.slice(0, 6)).toEqual([
      'init light',
      'start A',
      'end A',
      'init dark',
      'start B',
      'end B',
    ]);
  });

  it.each(['light', 'dark'] as const)(
    'takes the %s surfaces and text, with a soft accent tint for nodes',
    (theme) => {
      const c = diagramColors(theme, DEFAULT_PALETTE[theme]);
      const neutrals = checkTheme(theme, DEFAULT_PALETTE[theme]).neutrals;

      expect(c.page).toEqual({ text: neutrals.fg, fill: neutrals.bg });
      expect(c.surface).toEqual({ text: neutrals.fg, fill: neutrals.bgMuted });
      expect(c.nodeBorder).toBe(DEFAULT_PALETTE[theme].accent);
      expect(c.node.fill).not.toBe(c.page.fill);
      // A tint, not an accent block: close to the page, far from the accent.
      expect(contrastRatio(c.node.fill, c.page.fill)).toBeLessThan(2);
      expect(contrastRatio(c.node.fill, DEFAULT_PALETTE[theme].accent)).toBeGreaterThan(3);
    },
  );

  it('keeps node, note, cluster and edge label text at 4.5:1 for any brand color', () => {
    for (const theme of ['light', 'dark'] as const) {
      for (const accent of ['#000000', '#ffffff', '#ff0000', '#00ffff', '#ffff00', '#1f5fa8']) {
        const c = diagramColors(theme, { accent, secondary: accent });
        for (const pair of [c.page, c.surface, c.node, c.note]) {
          expect(contrastRatio(pair.text, pair.fill), `${theme} ${accent}`).toBeGreaterThanOrEqual(
            4.5,
          );
        }
        expect(contrastRatio(c.line, c.page.fill)).toBeGreaterThanOrEqual(3);
      }
    }
  });

  it('passes only #rrggbb to mermaid, and an invalid brand color counts as the default', () => {
    for (const invalid of [
      'url(https://example.com/a.png)',
      'red',
      '#fff',
      '#12345g',
      '#2a7354;}svg{fill:red',
      '',
    ]) {
      const c = diagramColors('light', { accent: invalid, secondary: invalid });
      expect(c, invalid).toEqual(diagramColors('light', DEFAULT_PALETTE.light));
      for (const [name, value] of Object.entries(mermaidThemeVariables('light', c))) {
        expect(name === 'darkMode' ? typeof value === 'boolean' : isHexColor(value), name).toBe(
          true,
        );
      }
    }
  });

  it('falls back to a neutral pair when a pair is unreadable or not #rrggbb', () => {
    const fallback = NEUTRAL_DIAGRAM_COLORS.light.node;
    const ok = { text: '#1e3d31', fill: '#dde8e1' };

    expect(readablePair(ok, fallback)).toBe(ok);
    expect(readablePair({ text: '#777777', fill: '#888888' }, fallback)).toBe(fallback);
    expect(readablePair({ text: '#767676', fill: '#ffffff' }, fallback)).not.toBe(fallback);
    expect(readablePair({ text: '#777777', fill: '#ffffff' }, fallback)).toBe(fallback);
    expect(readablePair({ text: 'url(x)', fill: '#ffffff' }, fallback)).toBe(fallback);
    expect(readablePair({ text: '#000000', fill: 'white' }, fallback)).toBe(fallback);
  });

  it('has neutral fallbacks that read in both themes', () => {
    for (const theme of ['light', 'dark'] as const) {
      const c = NEUTRAL_DIAGRAM_COLORS[theme];
      for (const pair of [c.page, c.surface, c.node, c.note]) {
        expect(contrastRatio(pair.text, pair.fill)).toBeGreaterThanOrEqual(4.5);
      }
      expect(contrastRatio(c.line, c.page.fill)).toBeGreaterThanOrEqual(3);
    }
  });

  it('mixes two colors per sRGB channel', () => {
    expect(mixColors('#000000', '#ffffff', 0.5)).toBe('#808080');
    expect(mixColors('#ff0000', '#0000ff', 0)).toBe('#0000ff');
    expect(mixColors('#ff0000', '#0000ff', 1)).toBe('#ff0000');
    expect(mixColors('url(x)', '#0000ff', 0.5)).toBe('#0000ff');
  });
});

describe('Links to web pages (#513)', () => {
  it.each([
    ['a click', 'flowchart TD\n  A-->B\n  click B "https://wiki.example.org/orders" _blank'],
    [
      'an href with a tooltip',
      'flowchart TD\n  A-->B\n  click B href "http://wiki.example.org/" "Open";',
    ],
    ['a click after a statement', 'flowchart TD\n  A-->B; click B "https://wiki.example.org/"'],
    ['a class link', 'classDiagram\n  class B\n  link B "https://wiki.example.org/" "Open" _blank'],
    ['an actor link', 'sequenceDiagram\n  A->>B: hi\n  link B: Wiki @ https://wiki.example.org/'],
  ])('draws %s, and mermaid never sees the link', async (_name, source) => {
    const { api } = fakeMermaid(SAFE_SVG);

    const { el } = await renderAnswer(`\`\`\`mermaid\n${source}\n\`\`\``);

    expect(diagramSvg(el)).not.toBeNull();
    const [, text] = api.render.mock.calls[0] as unknown as [string, string];
    expect(text).not.toMatch(/wiki\.example\.org|click|link/);
    // "Show code" shows the text as the model wrote it.
    expect(el.querySelector('details pre code')?.textContent?.trim()).toBe(source);
  });

  it.each([
    ['a protocol-relative URL', 'click A "//example.com/"'],
    ['a data: URL', 'click A "data:text/html,x"'],
    ['a callback with a URL', 'click A call open("https://example.com/")'],
    ['more after the link', 'click A "https://example.com/" "x" "data:text/html,x"'],
    ['an escape in the URL', 'click A "https://example.com/\\u0061"'],
    ['a links list', 'links A: {"Wiki": "https://example.com/"}'],
    ['an icon', 'properties A: {"icon": "https://example.com/a.png"}'],
  ])('still leaves %s as code', async (_name, line) => {
    const { api } = fakeMermaid(SAFE_SVG);

    const { el } = await renderAnswer(`\`\`\`mermaid\nflowchart TD\n  A-->B\n  ${line}\n\`\`\``);

    expect(api.render).not.toHaveBeenCalled();
    expect(el.querySelector('figure')).toBeNull();
  });
});

describe('Diagrams that would hold the page (#513)', () => {
  it.each([
    ['too many spaces', 'block-beta\nspace:100000'],
    [
      'nested YAML aliases in front matter',
      '---\ntitle:\n  a: &a [1, 1]\n  b: [*a, *a]\n---\nflowchart TD\nA-->B',
    ],
    ['nested YAML aliases in shape data', 'flowchart TD\nA@{ x: &a [1, 1], label: [*a, *a] }'],
  ])('never hands %s to mermaid', async (_name, source) => {
    const { api } = fakeMermaid(SAFE_SVG);

    const { el } = await renderAnswer(`\`\`\`mermaid\n${source}\n\`\`\``);

    expect(api.render).not.toHaveBeenCalled();
    expect(el.querySelector(`pre.${MERMAID_SOURCE_CLASS}`)).not.toBeNull();
  });
});

describe('A library that does not load (#513)', () => {
  const failed = () =>
    new TypeError('Failed to fetch dynamically imported module: http://localhost/chunk.js');

  it('says that reloading helps, keeps the code, and tries again for the next diagram', async () => {
    const { loader } = fakeMermaid(SAFE_SVG);
    loader.mockRejectedValueOnce(failed());

    const { fixture, el } = await renderAnswer(ANSWER);

    expect(el.querySelector(`pre.${MERMAID_SOURCE_CLASS}`)).not.toBeNull();
    expect(el.querySelector('figure')).toBeNull();
    expect(el.querySelector('pre + p.pl-mermaid-note')?.textContent).toContain('Reload the page');
    fixture.componentInstance.render(ANSWER);
    expect(el.querySelectorAll('.pl-mermaid-note')).toHaveLength(1);
    expect(loader).toHaveBeenCalledTimes(1);

    const next = await renderAnswer('```mermaid\nflowchart TD\n  A-->B\n```');
    expect(diagramSvg(next.el)).not.toBeNull();
  });

  it('says so too when the part for one diagram type does not load', async () => {
    fakeMermaid(failed());

    const { el } = await renderAnswer(ANSWER);

    expect(el.querySelector('.pl-mermaid-note')).not.toBeNull();
  });

  it('says nothing about loading when the block does not parse', async () => {
    fakeMermaid(new Error('Parse error on line 2'));

    const { el } = await renderAnswer(ANSWER);

    expect(el.querySelector('.pl-mermaid-note')).toBeNull();
  });
});

describe('Reduced motion (#513)', () => {
  it('stops the animations of a diagram, above its own !important', async () => {
    fakeMermaid(
      SAFE_SVG.replace(
        '<g class="entity">',
        '<g class="entity" style="fill: #eee; animation: dash 1s linear infinite !important">',
      ),
    );

    const { el } = await renderAnswer(ANSWER);

    const root = el.querySelector('.pl-mermaid-canvas')!.shadowRoot!;
    expect(root.querySelector('style')?.textContent).toMatch(
      /prefers-reduced-motion: reduce\) \{ @layer still \{ \* \{ animation: none !important/,
    );
    const style = root.querySelector('g.entity')?.getAttribute('style');
    expect(style).toContain('fill');
    expect(style).not.toContain('animation');
  });
});

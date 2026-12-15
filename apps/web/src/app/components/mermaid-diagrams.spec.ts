/**
 * Mermaid diagrams in chat answers (#362): a closed ```mermaid block becomes a sanitized SVG,
 * drawn by a lazily loaded library (a stand-in here: real mermaid needs a layout engine jsdom
 * does not have). DOMPurify is the real one.
 */

import { TestBed } from '@angular/core/testing';
import { vi } from 'vitest';

import { MAX_DIAGRAM_CHARS, MERMAID_SOURCE_CLASS, renderChatMarkdown } from '../app.highlight';
import { MarkdownComponent } from './markdown.component';
import {
  MERMAID_LOADER,
  MermaidDiagramsService,
  isForeignCss,
  isUnsafeDiagramSource,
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
  TestBed.configureTestingModule({ providers: [{ provide: MERMAID_LOADER, useValue: loader }] });
  return { api, loader };
}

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

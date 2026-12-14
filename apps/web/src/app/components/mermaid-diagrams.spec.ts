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
  stripForeignCss,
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
    // What is not dangerous stays: the text, and references inside the diagram.
    expect(svg!.textContent).toContain('ORDER');
    expect(svg!.querySelector('style')?.textContent).toContain('url(#grad)');
    expect(svg!.querySelector('linearGradient, lineargradient')).not.toBeNull();
    // Nothing reached the page outside the shadow root.
    expect(el.querySelector('svg')).toBeNull();
  });

  it('strips remote URLs and imports from CSS but keeps references to the diagram', () => {
    expect(
      stripForeignCss(
        "@import 'https://example.com/a.css'; .a{fill:url( 'https://example.com/b' );stroke:url(#m)}",
      ),
    ).toBe(' .a{fill:none;stroke:url(#m)}');
  });
});

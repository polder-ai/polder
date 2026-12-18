/**
 * Markdown rendering edge cases.
 *
 * Each fixture documents a real-world failure mode that has bitten the chat
 * surface. We assert that rendering completes without throwing and that key
 * structural elements (table, code, nested lists, links) are present in
 * the DOM. Visual styling is asserted only loosely (presence of classes
 * applied via global CSS).
 *
 * Rendering uses the production markdown setup (`renderChatMarkdown()`, the
 * default renderer of MarkdownComponent), so code blocks pass through
 * highlight.js and Angular's DomSanitizer exactly as on the chat page.
 */

import { TestBed } from '@angular/core/testing';

import { MAX_HIGHLIGHT_CHARS, isClosedFence, renderChatMarkdown } from '../app.highlight';
import type { ChatMessage } from '../models/chat-message.model';
import { type CitationRef, MessageComponent } from './message.component';

interface Fixture {
  name: string;
  content: string;
  /** Substring that must appear somewhere in the rendered DOM. */
  expects: string[];
  /** Selectors the rendered DOM must contain. */
  selectors?: string[];
}

const FIXTURES: Fixture[] = [
  {
    name: 'long code-block scrolls horizontally without overflow',
    content: '```ts\nconst x = "' + 'a'.repeat(400) + '";\n```',
    expects: ['const x ='],
    selectors: ['pre', 'pre code'],
  },
  {
    name: 'GFM table renders as <table>',
    content: '| key | value |\n| --- | --- |\n| foo | bar |\n| baz | qux |',
    expects: ['foo', 'bar', 'baz'],
    selectors: ['table'],
  },
  {
    name: 'nested ordered/unordered lists render correctly',
    content: '1. step one\n2. step two\n   - nested A\n   - nested B\n3. step three',
    expects: ['step one', 'nested A', 'step three'],
    selectors: ['ol', 'ul'],
  },
  {
    name: 'inline code mixed with markdown link does not break parsing',
    // A same-origin link: an answer keeps an http(s) link only when it is one
    // of the turn's sources (answer-markup.spec.ts).
    content: 'Use the `--flag` option, see [docs](/docs/page).',
    expects: ['--flag', 'docs'],
    selectors: ['code', 'a[href="/docs/page"]'],
  },
  {
    name: 'long unbroken word wraps without overflowing parent',
    content: 'A' + 'a'.repeat(120),
    expects: ['Aaa'],
  },
  {
    name: 'malformed unclosed code-fence still renders surrounding text',
    content: 'Before fence.\n```ts\nconst y = 1;',
    expects: ['Before fence'],
  },
  {
    name: 'mixed citation markers stay clickable inside markdown',
    content: 'According to [1], also [2].',
    // Markers render as <a class="pl-citation-marker" href="#cite-…"> chips —
    // anchors (unlike the old raw <button>s) survive MarkdownComponent's
    // DomSanitizer pass, so the chip must exist as a real element.
    expects: ['1', '2', 'According to'],
    selectors: ['a.pl-citation-marker[href="#cite-idx-1"]'],
  },
  {
    name: 'snippet-id citation markers render as numbered chips',
    content: 'PHY is unkeyed [fs-2-19], see also [jira-AINF-385-0].',
    // Id markers are swapped for chip numbers 1 and 2 before markdown parses;
    // the snippet id travels in the href fragment.
    expects: ['PHY is unkeyed'],
    selectors: [
      'a.pl-citation-marker[href="#cite-id-fs-2-19"]',
      'a.pl-citation-marker[href="#cite-id-jira-AINF-385-0"]',
    ],
  },
  {
    name: 'blockquote + inline code combination renders both',
    content: '> Note: prefer `await fetch(...)` over `XMLHttpRequest`.',
    expects: ['await fetch'],
    selectors: ['blockquote', 'code'],
  },
];

async function render(content: string) {
  const fix = TestBed.createComponent(MessageComponent);
  const msg: ChatMessage = {
    id: 'fx',
    role: 'assistant',
    content,
    createdAt: 0,
  };
  fix.componentRef.setInput('message', msg);
  // MarkdownComponent renders synchronously during change detection.
  fix.detectChanges();
  return fix;
}

/** Text of every highlight.js token span with `cls` inside the block. */
function tokens(code: Element, cls: string): string[] {
  return Array.from(code.querySelectorAll(`span.${cls}`)).map((s) => s.textContent ?? '');
}

describe('Markdown rendering — fixtures', () => {
  beforeEach(async () => {
    await TestBed.configureTestingModule({
      imports: [MessageComponent],
    }).compileComponents();
  });

  for (const fx of FIXTURES) {
    it(fx.name, async () => {
      const fix = await render(fx.content);
      const text = (fix.nativeElement as HTMLElement).textContent ?? '';
      const html = (fix.nativeElement as HTMLElement).innerHTML;
      for (const exp of fx.expects) {
        if (!text.includes(exp) && !html.includes(exp)) {
          expect.fail(`expected to find "${exp}" in rendered output`);
        }
      }
      for (const sel of fx.selectors ?? []) {
        expect(fix.nativeElement.querySelector(sel), `selector ${sel}`).not.toBeNull();
      }
    });
  }
});

describe('Markdown rendering — code highlighting', () => {
  beforeEach(async () => {
    await TestBed.configureTestingModule({
      imports: [MessageComponent],
    }).compileComponents();
  });

  it('highlights a ts block and the token spans survive the sanitizer', async () => {
    const fix = await render('```ts\nconst answer: number = 42; // done\n```');
    const code = (fix.nativeElement as HTMLElement).querySelector('pre code.hljs.language-ts');
    expect(code).not.toBeNull();
    expect(tokens(code!, 'hljs-keyword')).toContain('const');
    expect(tokens(code!, 'hljs-number')).toContain('42');
    expect(tokens(code!, 'hljs-comment')).toContain('// done');
    // Highlighted exactly once: a second pass would escape the first pass's markup.
    expect(code!.textContent).toBe('const answer: number = 42; // done\n');
  });

  it('highlights a python block', async () => {
    const fix = await render('```python\ndef greet(name):\n    return "hi " + name\n```');
    const code = (fix.nativeElement as HTMLElement).querySelector('pre code.hljs.language-python');
    expect(code).not.toBeNull();
    expect(tokens(code!, 'hljs-keyword')).toEqual(['def', 'return']);
    expect(tokens(code!, 'hljs-string')).toContain('"hi "');
    expect(tokens(code!, 'hljs-title')).toContain('greet');
  });

  it('renders an unknown language as plain escaped code', async () => {
    const source = '<script>alert(1)</script> <b>bold</b>';
    const fix = await render('```brainfuck\n' + source + '\n```');
    const code = (fix.nativeElement as HTMLElement).querySelector('pre code');
    expect(code).not.toBeNull();
    expect(code!.querySelector('span')).toBeNull();
    expect(code!.querySelector('script, b')).toBeNull();
    expect(code!.textContent).toBe(source + '\n');
  });

  it('renders a block without language as plain code', async () => {
    const fix = await render('```\nconst plain = true;\n```');
    const code = (fix.nativeElement as HTMLElement).querySelector('pre code');
    expect(code).not.toBeNull();
    expect(code!.querySelector('span')).toBeNull();
    expect(code!.textContent).toBe('const plain = true;\n');
  });

  it('leaves blocks above the size cap plain', async () => {
    const line = 'const x = 1;\n';
    const big = line.repeat(Math.ceil(MAX_HIGHLIGHT_CHARS / line.length) + 1);
    const fix = await render('```ts\n' + big + '```');
    const code = (fix.nativeElement as HTMLElement).querySelector('pre code');
    expect(code).not.toBeNull();
    expect(code!.querySelector('span')).toBeNull();
  });

  it('leaves a fence that is still streaming plain until it closes', async () => {
    const open = await render('Stap 1:\n\n```ts\nconst a = 1;');
    const openCode = (open.nativeElement as HTMLElement).querySelector('pre code');
    expect(openCode).not.toBeNull();
    expect(openCode!.querySelector('span')).toBeNull();

    const closed = await render('Stap 1:\n\n```ts\nconst a = 1;\n```');
    const closedCode = (closed.nativeElement as HTMLElement).querySelector('pre code');
    expect(tokens(closedCode!, 'hljs-keyword')).toEqual(['const']);
  });

  it('recognises closed fences the way marked closes them', () => {
    expect(isClosedFence('```ts\nx\n```')).toBe(true);
    expect(isClosedFence('```ts\nx\n```  \n\n')).toBe(true);
    expect(isClosedFence('~~~\nx\n~~~~')).toBe(true);
    expect(isClosedFence('```ts\nx')).toBe(false);
    expect(isClosedFence('```ts')).toBe(false);
    expect(isClosedFence('````ts\nx\n```')).toBe(false);
    expect(isClosedFence('    indented code')).toBe(false);
    expect(isClosedFence('```ts\nx\n   ```')).toBe(true);
    expect(isClosedFence('```ts\nx\n    ```')).toBe(false);
    expect(isClosedFence('```ts\nx\n\t```')).toBe(false);
  });

  it('keeps citation chips clickable next to a highlighted block', async () => {
    const fix = await render('Zie [fs-2-19].\n\n```ts\nlet n = 1;\n```');
    const emitted: CitationRef[] = [];
    fix.componentInstance.citationClick.subscribe((ref) => emitted.push(ref));
    const el = fix.nativeElement as HTMLElement;
    expect(el.querySelector('pre code span.hljs-keyword')).not.toBeNull();
    const chip = el.querySelector<HTMLAnchorElement>(
      'a.pl-citation-marker[href="#cite-id-fs-2-19"]',
    );
    expect(chip).not.toBeNull();
    chip!.click();
    expect(emitted).toEqual([{ id: 'fs-2-19' }]);
  });
});

describe('Markdown rendering — chat renderer', () => {
  it('highlights code without any provider', () => {
    // MarkdownComponent's default renderer: the chat route needs no providers.
    const html = renderChatMarkdown('```ts\nconst a = 1;\n```');
    expect(html).toContain('<span class="hljs-keyword">const</span>');
  });
});

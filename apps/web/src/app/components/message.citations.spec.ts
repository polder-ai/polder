/**
 * Citation markers versus code in assistant answers.
 *
 * `[N]` and snippet-id markers become chips only in prose. Inside fenced or
 * indented code blocks (including the unclosed fence still streaming) and
 * inline code spans they are indexes like `arr[0]` and must stay literal text;
 * marked decides which is which (citation-markers.util.ts). The regression
 * cases further down come from a differential fuzz against marked.
 *
 * Deliberately portable (describe/it/expect only; no jasmine.*, fakeAsync or
 * withContext).
 */

import { TestBed } from '@angular/core/testing';
import { Marked } from 'marked';

import { provideChatMarkdown } from '../app.highlight';
import type { ChatMessage } from '../models/chat-message.model';
import { MessageComponent } from './message.component';

function answer(content: string, extra: Partial<ChatMessage> = {}): ChatMessage {
  return { id: 'msg-cite', role: 'assistant', createdAt: 0, content, ...extra };
}

/** Pre-processed markdown that `<markdown>` receives for `content`. */
function rendered(content: string, extra: Partial<ChatMessage> = {}): string {
  const fixture = TestBed.createComponent(MessageComponent);
  fixture.componentRef.setInput('message', answer(content, extra));
  return fixture.componentInstance.renderedContent();
}

function chipCount(html: string): number {
  return html.split('class="pl-citation-marker"').length - 1;
}

/**
 * Renders through ngx-markdown with the chat page's highlighting setup. The
 * markdown is parsed and sanitized asynchronously, so settle a few rounds
 * (including a macrotask) before querying.
 */
async function renderDom(content: string, extra: Partial<ChatMessage> = {}): Promise<HTMLElement> {
  const fixture = TestBed.createComponent(MessageComponent);
  fixture.componentRef.setInput('message', answer(content, extra));
  for (let round = 0; round < 3; round += 1) {
    fixture.detectChanges();
    await fixture.whenStable();
    await new Promise<void>((resolve) => setTimeout(resolve));
  }
  return fixture.nativeElement as HTMLElement;
}

describe('MessageComponent citations outside code', () => {
  beforeEach(async () => {
    await TestBed.configureTestingModule({
      imports: [MessageComponent],
      providers: [provideChatMarkdown()],
    }).compileComponents();
  });

  it('turns citations in prose into chips', () => {
    const html = rendered('See [1] and [fs-2-19].');
    expect(html).toContain('href="#cite-idx-1"');
    expect(html).toContain('href="#cite-id-fs-2-19"');
    expect(chipCount(html)).toBe(2);
  });

  it('keeps an index in inline code literal', () => {
    const content = 'Use `arr[0]` to read the first element.';
    expect(rendered(content)).toBe(content);
  });

  it('keeps an index in a fenced ts block literal', () => {
    const content = 'Example:\n\n```ts\nconst x = list[1];\n```';
    expect(rendered(content)).toBe(content);
  });

  it('swaps prose citations and leaves code alone in a mixed answer', () => {
    const html = rendered(
      'According to [1], `items[2]` works like this:\n\n```ts\nconst y = rows[3];\n```\n\n' +
        'See also [fs-2-19] and [4].',
    );
    expect(html).toContain('`items[2]`');
    expect(html).toContain('const y = rows[3];');
    expect(html).toContain('href="#cite-idx-1"');
    expect(html).toContain('href="#cite-idx-4"');
    expect(html).toContain('href="#cite-id-fs-2-19"');
    expect(html).not.toContain('#cite-idx-2');
    expect(html).not.toContain('#cite-idx-3');
    expect(chipCount(html)).toBe(3);
  });

  it('treats everything after an unclosed fence as code while streaming', () => {
    const open = rendered('Step [1]:\n\n```ts\nconst a = arr[2];\nconst b = arr[3', {
      streaming: true,
    });
    expect(open).toContain('href="#cite-idx-1"');
    expect(open).toContain('const a = arr[2];');
    expect(chipCount(open)).toBe(1);

    // Once the fence closes, prose after it gets chips again.
    const closed = rendered('Step [1]:\n\n```ts\nconst a = arr[2];\n```\n\nDone [3].', {
      streaming: true,
    });
    expect(closed).toContain('const a = arr[2];');
    expect(closed).toContain('href="#cite-idx-3"');
    expect(chipCount(closed)).toBe(2);
  });

  it('handles tilde fences, which only a tilde fence closes', () => {
    const html = rendered(
      '~~~python\nx = data[0]\n~~~\n\n~~~md\n```ts\nconst a = list[5];\n```\n~~~\n\nSee [1].',
    );
    expect(html).toContain('x = data[0]');
    expect(html).toContain('const a = list[5];');
    expect(html).toContain('href="#cite-idx-1"');
    expect(chipCount(html)).toBe(1);
  });

  it('finds fences nested in list items and quotes', () => {
    const html = rendered(
      '1. Run [1]:\n\n   ```bash\n   echo "${arr[2]}"\n   ```\n\n' +
        '2. Done [3].\n\n> ```ts\n> const q = quoted[4];\n> ```',
    );
    expect(html).toContain('echo "${arr[2]}"');
    expect(html).toContain('const q = quoted[4];');
    expect(html).toContain('href="#cite-idx-1"');
    expect(html).toContain('href="#cite-idx-3"');
    expect(chipCount(html)).toBe(2);
  });

  it('closes a code span only on a backtick run of the same length', () => {
    const html = rendered('Write `` a[1]` `` or ``` b[2] `` c[3] ``` and see [4].');
    expect(html).toContain('`` a[1]` ``');
    expect(html).toContain('``` b[2] `` c[3] ```');
    expect(html).toContain('href="#cite-idx-4"');
    expect(chipCount(html)).toBe(1);
  });

  it('treats an unmatched or escaped backtick as text, so later citations still count', () => {
    // A code span never spans a paragraph break or a new list item.
    const lone = rendered(
      'The sign ` opens nothing [1].\n\nNew paragraph` [2].\n\n- Item ` [3]\n- Item` [4]',
    );
    expect(chipCount(lone)).toBe(4);

    const escaped = rendered('A literal \\` [5] \\` stays text.');
    expect(escaped).toContain('href="#cite-idx-5"');
  });

  it('turns a citation right after a code span into a chip', () => {
    const html = rendered('See `x`[1] and `arr[0]`[2].');
    expect(html).toContain('`arr[0]`');
    expect(html).toContain('href="#cite-idx-1"');
    expect(html).toContain('href="#cite-idx-2"');
    expect(html).not.toContain('#cite-idx-0');
    expect(chipCount(html)).toBe(2);
  });

  it('keeps today’s behaviour for numbers outside the known sources', () => {
    const snippet = {
      id: 'fs-2-19',
      source: 'filesystem' as const,
      title: 'bap.pdf',
      url: 'file:///X:/plan.pdf',
      score: 0.6,
      text: '…',
      metadata: {},
    };
    const html = rendered('See [7], [0] and [fs-9-9] next to [fs-2-19]; `[7]` stays code.', {
      streaming: false,
      snippets: [snippet],
    });
    // Legacy numeric markers are not checked against the sources…
    expect(html).toContain('href="#cite-idx-7"');
    expect(html).toContain('href="#cite-idx-0"');
    // …a snippet id without a snippet stays text once the sources arrived…
    expect(html).toContain('[fs-9-9]');
    expect(html).toContain('href="#cite-id-fs-2-19"');
    // …and code is still left alone.
    expect(html).toContain('`[7]`');
    expect(chipCount(html)).toBe(3);
  });

  it('numbers snippet ids by their first appearance in prose, ignoring code', () => {
    const fixture = TestBed.createComponent(MessageComponent);
    fixture.componentRef.setInput(
      'message',
      answer('Key `[fs-1-1]` in code, then [fs-2-19] and [fs-1-1].'),
    );
    const numbering = fixture.componentInstance.citationNumbers();
    expect(numbering.get('fs-2-19')).toBe(1);
    expect(numbering.get('fs-1-1')).toBe(2);
    expect(fixture.componentInstance.renderedContent()).toContain('`[fs-1-1]`');
  });

  it('renders no chip inside a highlighted block, and chips in prose', async () => {
    const el = await renderDom(
      'See [fs-2-19] and [2].\n\n```ts\nconst first = list[1];\nconst id = map["[fs-2-19]"];\n```\n\n' +
        'Inline: `arr[0]`.',
      { streaming: false },
    );
    const block = el.querySelector('pre code.hljs.language-ts');
    expect(block).not.toBeNull();
    expect(block!.querySelector('span.hljs-keyword')).not.toBeNull();
    expect(block!.textContent).toBe('const first = list[1];\nconst id = map["[fs-2-19]"];\n');
    expect(el.querySelectorAll('code a.pl-citation-marker').length).toBe(0);

    const inline = Array.from(el.querySelectorAll('code')).find((c) => !c.closest('pre'));
    expect(inline?.textContent).toBe('arr[0]');

    expect(el.querySelector('p a.pl-citation-marker[href="#cite-id-fs-2-19"]')).not.toBeNull();
    expect(el.querySelector('p a.pl-citation-marker[href="#cite-idx-2"]')).not.toBeNull();
    expect(el.querySelectorAll('a.pl-citation-marker').length).toBe(2);
  });

  it('keeps an interrupted answer’s unclosed block free of chips', async () => {
    const el = await renderDom('Step [1]:\n\n```ts\nconst a = arr[2];', { interrupted: true });
    const block = el.querySelector('pre code');
    expect(block).not.toBeNull();
    expect(block!.textContent).toContain('const a = arr[2];');
    expect(el.querySelectorAll('code a.pl-citation-marker').length).toBe(0);
    expect(el.querySelector('a.pl-citation-marker[href="#cite-idx-1"]')).not.toBeNull();
  });

  // Fuzz regressions: the hand-written splitter these replace put a chip in
  // rendered code (visible as escaped `<a class=…>` text) or left prose
  // markers without a chip in each of the following.

  it('keeps a marker literal in a fence that opens where a list item or quote ends', () => {
    // The ```` in the item or quote closes with its container; the
    // unindented ```` line below it opens a new block that runs to the end.
    for (const content of ['1. ````js\n````\nq[1]', '> ````python\n````\nq[jira-99]']) {
      expect(rendered(content)).toBe(content);
    }
  });

  it('does not close a fence on a quoted fence line', () => {
    const content = '```\n> ```\n> q[leg-4]';
    expect(rendered(content)).toBe(content);
  });

  it('lets a code span run on over a line that cannot start a list', () => {
    // "2." cannot interrupt a paragraph, so the span closes on the next line.
    const html = rendered('`arr[jira-99] data\n2. `a[12]`');
    expect(html).toContain('`arr[jira-99] data\n2. `');
    expect(html).toContain('href="#cite-idx-12"');
    expect(chipCount(html)).toBe(1);
  });

  it('turns a marker after the unclosed fence of a list item or quote into a chip', () => {
    expect(chipCount(rendered('- ```python\nsee [12]'))).toBe(1);
    expect(rendered('> ```\n[jira-AINF-385-0]')).toContain('href="#cite-id-jira-AINF-385-0"');
  });

  it('keeps an index in an indented code block literal', () => {
    const html = rendered('Example:\n\n    const x = arr[1];\n\nSee [2].');
    expect(html).toContain('    const x = arr[1];');
    expect(html).toContain('href="#cite-idx-2"');
    expect(chipCount(html)).toBe(1);
  });

  it('leaves escaped markers, URLs, raw code HTML and image text literal', () => {
    const html = rendered(
      'Literal \\[1], https://example.com/a[2]b, <code>[3]</code> and ![schema [4]](s.png); ' +
        'source [5].',
    );
    expect(html).toContain('Literal \\[1], https://example.com/a[2]b, <code>[3]</code>');
    expect(html).toContain('![schema [4]](s.png)');
    expect(html).toContain('href="#cite-idx-5"');
    expect(chipCount(html)).toBe(1);
  });

  it('renders the fuzzed failures without chip HTML in or as code', async () => {
    const el = await renderDom(
      '`arr[jira-99] data\n2. `a[12]`\n\n> ```\n[jira-AINF-385-0]\n\n    indented[6]\n\n' +
        '1. ````js\n````\nq[1]',
      { streaming: false },
    );
    expect(el.textContent).not.toContain('pl-citation-marker');
    expect(el.querySelectorAll('code a.pl-citation-marker').length).toBe(0);
    expect(el.querySelector('p a.pl-citation-marker[href="#cite-idx-12"]')).not.toBeNull();
    expect(
      el.querySelector('p a.pl-citation-marker[href="#cite-id-jira-AINF-385-0"]'),
    ).not.toBeNull();
    expect(el.querySelectorAll('a.pl-citation-marker').length).toBe(2);
    const blocks = Array.from(el.querySelectorAll('pre code'), (code) => code.textContent);
    expect(blocks).toContain('indented[6]\n');
    expect(blocks).toContain('q[1]\n');
  });

  it('keeps chips out of code at every step while an answer streams in', () => {
    const text = [
      'The procedure [conf-1] is in the handbook.',
      '',
      '1. Run the script [fs-2-19]:',
      '',
      '   ```bash',
      '   ./run.sh --id "${ids[2]}" [3]',
      '   ```',
      '',
      '2. Check `status[4]` and then [jira-AINF-385-0].',
      '',
      '> ```',
      '> quoted[5]',
      '> ```',
      '',
      '    indented[6]',
      '',
      'See also [conf-1] and `arr[7]',
      'continues` [8].',
    ].join('\n');
    // The chat page's marked options; a separate instance leaves the global one alone.
    const marked = new Marked({ gfm: true, breaks: true });
    const host = document.createElement('div');
    const fixture = TestBed.createComponent(MessageComponent);
    const failures: number[] = [];
    for (let end = 1; end <= text.length; end += 1) {
      fixture.componentRef.setInput('message', answer(text.slice(0, end), { streaming: true }));
      host.innerHTML = marked.parse(fixture.componentInstance.renderedContent()) as string;
      if (host.textContent!.includes('pl-citation-marker') || host.querySelector('code a')) {
        failures.push(end);
      }
    }
    expect(failures).toEqual([]);
    expect([...fixture.componentInstance.citationNumbers()]).toEqual([
      ['conf-1', 1],
      ['fs-2-19', 2],
      ['jira-AINF-385-0', 3],
    ]);
    expect(chipCount(fixture.componentInstance.renderedContent())).toBe(5);
  });
});

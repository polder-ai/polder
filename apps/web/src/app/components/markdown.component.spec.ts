/**
 * MarkdownComponent: renders a chat answer's Markdown and sanitizes the HTML before it reaches
 * the DOM.
 *
 * Deliberately portable (describe/it/expect only; no jasmine.*, fakeAsync or withContext).
 */

import { inject } from '@angular/core';
import { TestBed } from '@angular/core/testing';
import { DomSanitizer } from '@angular/platform-browser';

import type { ChatMessage } from '../models/chat-message.model';
import { proseCitationMarkers } from './citation-markers.util';
import { MARKDOWN_RENDERER, MarkdownComponent } from './markdown.component';
import { MessageComponent } from './message.component';

/** Renders `data` in a fresh `<markdown>`; returns its element and the `ready` payloads. */
function renderMarkdown(data: string) {
  const fixture = TestBed.createComponent(MarkdownComponent);
  const payloads: HTMLElement[] = [];
  fixture.componentInstance.ready.subscribe((root) => payloads.push(root));
  fixture.componentRef.setInput('data', data);
  fixture.detectChanges();
  return {
    fixture,
    el: fixture.nativeElement as HTMLElement,
    ready: () => payloads.length,
    payloads,
  };
}

/** HTML a renderer could produce from a hostile answer, plus the markup the app relies on. */
const HOSTILE_HTML =
  '<p>Hi<script>alert(1)</script>' +
  '<img src="/api/media/x.png" onerror="alert(1)">' +
  '<a href="javascript:alert(1)">click</a>' +
  '<a class="pl-citation-marker" href="#cite-id-fs-2-19" role="button" aria-label="Source 1" title="Source 1">1</a></p>' +
  '<pre><code class="hljs language-ts"><span class="hljs-keyword">const</span> a = 1;</code></pre>';

describe('MarkdownComponent', () => {
  it('renders GFM with single newlines as line breaks, synchronously', () => {
    const { el, ready } = renderMarkdown('a\nb\n\n| h1 | h2 |\n| --- | --- |\n| c1 | c2 |');
    expect(el.querySelector('p')?.innerHTML).toBe('a<br>b');
    expect(el.querySelectorAll('table th').length).toBe(2);
    expect(el.querySelector('table td')?.textContent).toBe('c1');
    expect(ready()).toBe(1);
  });

  it('hands the element it rendered into to `ready`', () => {
    const { el, payloads } = renderMarkdown('text');
    expect(payloads.length).toBe(1);
    expect(payloads[0]).toBe(el);
  });

  it('sanitizes HTML that an overridden renderer marked as trusted', () => {
    TestBed.configureTestingModule({
      providers: [
        {
          provide: MARKDOWN_RENDERER,
          useFactory: () => {
            const trusted = inject(DomSanitizer).bypassSecurityTrustHtml(
              '<img src=x onerror=alert(1)><script>alert(2)</script>',
            );
            return () => trusted as unknown as string;
          },
        },
      ],
    });
    const { el } = renderMarkdown('ignored');
    expect(el.querySelector('img')).not.toBeNull();
    expect(el.innerHTML).not.toContain('onerror');
    expect(el.querySelector('script')).toBeNull();
    expect(el.innerHTML).not.toContain('alert(2)');
  });

  describe('with hostile HTML from the renderer', () => {
    let el: HTMLElement;

    beforeEach(() => {
      TestBed.configureTestingModule({
        providers: [{ provide: MARKDOWN_RENDERER, useValue: () => HOSTILE_HTML }],
      });
      el = renderMarkdown('ignored').el;
    });

    it('removes scripts and event handlers', () => {
      expect(el.querySelector('script')).toBeNull();
      expect(el.innerHTML).not.toContain('alert(1)</script>');
      expect(el.querySelector('img')?.hasAttribute('onerror')).not.toBe(true);
      expect(el.innerHTML).not.toContain('onerror');
    });

    it('neutralizes javascript: links', () => {
      const link = Array.from(el.querySelectorAll('a')).find((a) => a.textContent === 'click');
      expect(link).toBeDefined();
      expect(link!.getAttribute('href')).toBe('unsafe:javascript:alert(1)');
    });

    it('keeps highlight.js token spans and citation chips intact', () => {
      expect(el.querySelector('pre code.hljs.language-ts span.hljs-keyword')?.textContent).toBe(
        'const',
      );
      const chip = el.querySelector<HTMLAnchorElement>('a.pl-citation-marker');
      expect(chip).not.toBeNull();
      expect(chip!.getAttribute('href')).toBe('#cite-id-fs-2-19');
      expect(chip!.getAttribute('role')).toBe('button');
      expect(chip!.getAttribute('aria-label')).toBe('Source 1');
      expect(chip!.getAttribute('title')).toBe('Source 1');
      expect(chip!.textContent).toBe('1');
    });
  });

  it('restores DOM changed outside it when render() is forced with the same text', () => {
    const { fixture, el, ready } = renderMarkdown('See [the docs](https://example.com/docs).');
    const link = el.querySelector('a');
    expect(link?.getAttribute('href')).toBe('https://example.com/docs');
    link!.replaceWith('the docs');
    expect(el.querySelector('a')).toBeNull();

    fixture.componentInstance.render('See [the docs](https://example.com/docs).');

    expect(el.querySelector('a')?.getAttribute('href')).toBe('https://example.com/docs');
    expect(ready()).toBe(2);
  });

  it('does not render again when change detection runs with unchanged data', () => {
    const { fixture, ready } = renderMarkdown('text');
    fixture.detectChanges();
    expect(ready()).toBe(1);
  });
});

describe('MarkdownComponent in an answer', () => {
  beforeEach(async () => {
    await TestBed.configureTestingModule({ imports: [MessageComponent] }).compileComponents();
  });

  function answerDom(content: string): HTMLElement {
    const fixture = TestBed.createComponent(MessageComponent);
    const message: ChatMessage = { id: 'md', role: 'assistant', content, createdAt: 0 };
    fixture.componentRef.setInput('message', message);
    fixture.detectChanges();
    return (fixture.nativeElement as HTMLElement).querySelector('markdown') as HTMLElement;
  }

  it('trims the indentation of an indented first line, like the citation lexer', () => {
    const content = '    See [fs-2-19] and [1].\n    Next line.';
    const el = answerDom(content);
    expect(el.querySelector('pre')).toBeNull();
    expect(el.querySelector('p')?.textContent).toContain('Next line.');
    expect(el.querySelectorAll('a.pl-citation-marker').length).toBe(
      proseCitationMarkers(content).length,
    );
    expect(proseCitationMarkers(content).length).toBe(2);
  });

  it('keeps code that is still indented after trimming, without chips', () => {
    const content = '  Intro [1].\n\n      code [2]';
    const el = answerDom(content);
    expect(el.querySelector('pre code')?.textContent).toContain('code [2]');
    expect(el.querySelectorAll('a.pl-citation-marker').length).toBe(
      proseCitationMarkers(content).length,
    );
    expect(proseCitationMarkers(content).length).toBe(1);
  });
});

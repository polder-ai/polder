/**
 * Markdown rendering with code-block syntax highlighting for chat answers.
 *
 * `provideChatMarkdown()` is registered on the lazily loaded chat route
 * (`pages/chat/chat.routes.ts`), not in `app.config.ts`, so highlight.js,
 * marked and ngx-markdown ship with the chat chunk instead of the initial
 * bundle.
 *
 * Highlighting runs inside marked through the `marked-highlight` extension,
 * wired via ngx-markdown's `MARKED_EXTENSIONS` token. Only the languages
 * registered below (and their aliases: ts, py, sh, yml, …) are highlighted;
 * everything else — unknown or missing language, a block larger than
 * `MAX_HIGHLIGHT_CHARS`, or a fence that is not closed yet — renders as
 * plain escaped code. There is no auto-detection: answers re-render every
 * animation frame while streaming, and `highlightAuto` would run every
 * registered grammar over the block.
 *
 * Streaming cost: a block is highlighted once, when its closing fence
 * arrives, and served from a small cache on every later re-render. What
 * remains per re-render is Angular's sanitizer walking the token spans,
 * about 0.7 ms per KB of highlighted code in Chrome.
 *
 * The output still passes Angular's DomSanitizer (ngx-markdown's default
 * SecurityContext.HTML); `<span class="hljs-…">` survives its whitelist.
 * Token colours live in `styles/global.css`.
 *
 * The answer is untrusted model output: `answerMarkupExtension`
 * (components/answer-markup.util.ts) renders its raw HTML as text, keeps the
 * app's own citation chips, and renders links with a scheme other than
 * http(s), or off this origin, as text.
 */

import type { Provider } from '@angular/core';
import hljs from 'highlight.js/lib/core';
import bash from 'highlight.js/lib/languages/bash';
import json from 'highlight.js/lib/languages/json';
import python from 'highlight.js/lib/languages/python';
import typescript from 'highlight.js/lib/languages/typescript';
import yaml from 'highlight.js/lib/languages/yaml';
import type { MarkedExtension, Token } from 'marked';
import { markedHighlight } from 'marked-highlight';
import { MARKED_EXTENSIONS, MARKED_OPTIONS, provideMarkdown } from 'ngx-markdown';

import { answerMarkupExtension } from './components/answer-markup.util';

hljs.registerLanguage('bash', bash);
hljs.registerLanguage('json', json);
hljs.registerLanguage('python', python);
hljs.registerLanguage('typescript', typescript);
hljs.registerLanguage('yaml', yaml);

/**
 * Blocks above this size stay plain: every re-render of a streaming answer
 * sanitizes all highlighted spans again, so this bounds that work to a few
 * milliseconds per block.
 */
export const MAX_HIGHLIGHT_CHARS = 10_000;

/**
 * Highlighted HTML per language + code, so closed blocks cost a lookup
 * instead of a re-highlight on every streaming re-render. Map insertion
 * order doubles as the LRU order.
 */
const cache = new Map<string, string>();
const CACHE_SIZE = 32;

/**
 * Highlight `code` as `lang`. Returns the input unchanged — which
 * marked-highlight then escapes as plain text — when the language is not
 * registered, the block is too large, or highlight.js fails.
 */
export function highlightCode(code: string, lang: string): string {
  if (!lang || code.length > MAX_HIGHLIGHT_CHARS || !hljs.getLanguage(lang)) {
    return code;
  }
  const key = `${lang}\n${code}`;
  const hit = cache.get(key);
  if (hit !== undefined) {
    cache.delete(key);
    cache.set(key, hit);
    return hit;
  }
  let html: string;
  try {
    // ignoreIllegals keeps a half-streamed block highlighted instead of
    // flipping to plain text while the partial code is not yet valid.
    html = hljs.highlight(code, { language: lang, ignoreIllegals: true }).value;
  } catch {
    return code;
  }
  cache.set(key, html);
  if (cache.size > CACHE_SIZE) {
    cache.delete(cache.keys().next().value as string);
  }
  return html;
}

const highlightExtension = markedHighlight({
  // `hljs` gives the block its base colour; `language-*` stays as a hook.
  langPrefix: 'hljs language-',
  highlight: highlightCode,
});

/**
 * True when a fenced code block's closing fence is present. marked renders an
 * unclosed fence up to the end of the input, which is how the block being
 * written looks while an answer streams; it is highlighted once it closes.
 */
export function isClosedFence(raw: string): boolean {
  const open = /^ {0,3}(`{3,}|~{3,})/.exec(raw)?.[1];
  const body = raw.trimEnd();
  const newline = body.lastIndexOf('\n');
  if (!open || newline < 0) {
    return false;
  }
  const last = body.slice(newline + 1).trim();
  return last.length >= open.length && last === open[0].repeat(last.length);
}

/**
 * marked-highlight, restricted to closed fences. ngx-markdown registers
 * extensions on the global `marked` instance once per MarkdownService; a
 * second registration (every TestBed creates a new service) would highlight
 * the already highlighted HTML again, so code tokens an earlier pass
 * converted (`escaped`) are skipped too.
 */
export const codeHighlightExtension: MarkedExtension = {
  ...highlightExtension,
  walkTokens(token: Token) {
    if (token.type !== 'code' || token['escaped'] === true || !isClosedFence(token.raw)) {
      return;
    }
    return highlightExtension.walkTokens?.(token);
  },
};

/**
 * ngx-markdown for the chat page: GFM, single newlines as `<br>`, code
 * highlighting, and no markup or foreign links from the answer itself.
 */
export function provideChatMarkdown(): Provider[] {
  return provideMarkdown({
    markedOptions: {
      provide: MARKED_OPTIONS,
      useValue: {
        gfm: true,
        breaks: true,
      },
    },
    markedExtensions: [
      { provide: MARKED_EXTENSIONS, useValue: codeHighlightExtension, multi: true },
      { provide: MARKED_EXTENSIONS, useValue: answerMarkupExtension, multi: true },
    ],
  });
}

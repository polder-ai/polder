/**
 * Markdown rendering with code-block syntax highlighting for chat answers.
 *
 * `renderChatMarkdown()` is the default renderer of `<markdown>`
 * (components/markdown.component.ts), which only the lazily loaded chat route
 * (`pages/chat/chat.routes.ts`) uses, so highlight.js and marked ship with the
 * chat chunk instead of the initial bundle.
 *
 * Highlighting runs inside marked through the `marked-highlight` extension,
 * registered on this file's own `Marked` instance. Only the languages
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
 * MarkdownComponent passes the output through Angular's DomSanitizer
 * (SecurityContext.HTML); `<span class="hljs-…">` survives its whitelist.
 * Token colours live in `styles/global.css`.
 *
 * A closed ```` ```mermaid ```` fence renders as a code block with the class
 * `MERMAID_SOURCE_CLASS` (`mermaidFenceExtension`); MarkdownComponent then
 * draws it as a diagram (components/mermaid-diagrams.service.ts). An open
 * fence, still streaming, stays a plain code block.
 *
 * The answer is untrusted model output: `answerMarkupExtension`
 * (components/answer-markup.util.ts) renders its raw HTML as text, keeps the
 * app's own citation chips, and renders links with a scheme other than
 * http(s), or off this origin, as text.
 */

import hljs from 'highlight.js/lib/core';
import bash from 'highlight.js/lib/languages/bash';
import json from 'highlight.js/lib/languages/json';
import python from 'highlight.js/lib/languages/python';
import typescript from 'highlight.js/lib/languages/typescript';
import yaml from 'highlight.js/lib/languages/yaml';
import { Marked, type MarkedExtension, type Token, type Tokens } from 'marked';
import { markedHighlight } from 'marked-highlight';

import { answerMarkupExtension } from './components/answer-markup.util';
import { trimIndentation } from './components/citation-markers.util';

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
  // CommonMark: a closing fence has at most three spaces of indent (a tab or four spaces make
  // the line content), as in the indexer's diagram_chunks.py; only trailing blanks may follow.
  const last = /^ {0,3}(\S+)[ \t]*$/.exec(body.slice(newline + 1))?.[1] ?? '';
  return last.length >= open.length && last === open[0].repeat(last.length);
}

/**
 * marked-highlight, restricted to closed fences. Code tokens an earlier pass
 * already converted (`escaped`) are skipped: should the extension ever be
 * registered twice on one `Marked` instance, the second pass would otherwise
 * highlight the highlighted HTML again.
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

/** Class of the `<pre>` that holds a closed Mermaid block, the hook for MarkdownComponent. */
export const MERMAID_SOURCE_CLASS = 'pl-mermaid-source';

/**
 * Mermaid blocks above this size stay code: parsing and laying out a diagram
 * that large would hold the page for too long.
 */
export const MAX_DIAGRAM_CHARS = 20_000;

const HTML_ESCAPES: Readonly<Record<string, string>> = {
  '&': '&amp;',
  '<': '&lt;',
  '>': '&gt;',
  '"': '&quot;',
  "'": '&#39;',
};

/**
 * A closed ```` ```mermaid ```` fence (any case, `~~~` too) renders as
 * `<pre class="pl-mermaid-source"><code class="hljs language-mermaid">`, its
 * source escaped as text. Every other code block falls through to
 * marked-highlight's renderer. The class survives Angular's sanitizer.
 */
export const mermaidFenceExtension: MarkedExtension = {
  renderer: {
    code(token: Tokens.Code): string | false {
      const lang = /\S*/.exec(token.lang ?? '')?.[0].toLowerCase();
      if (
        lang !== 'mermaid' ||
        token.escaped === true ||
        token.text.length > MAX_DIAGRAM_CHARS ||
        !isClosedFence(token.raw)
      ) {
        return false;
      }
      const source = token.text.replace(/\n$/, '').replace(/[&<>"']/g, (c) => HTML_ESCAPES[c]);
      return `<pre class="${MERMAID_SOURCE_CLASS}"><code class="hljs language-mermaid">${source}\n</code></pre>`;
    },
  },
};

/**
 * The chat page's marked: GFM, single newlines as `<br>`, code highlighting,
 * Mermaid blocks marked for drawing, and no markup or foreign links from the
 * answer itself. Its own instance, so nothing else that uses marked can change
 * how answers render.
 */
const chatMarked = new Marked(
  { gfm: true, breaks: true },
  codeHighlightExtension,
  answerMarkupExtension,
  mermaidFenceExtension,
);

/**
 * Renders a chat answer to HTML. The result is NOT safe to insert as is:
 * MarkdownComponent runs it through Angular's built-in sanitizer
 * (SecurityContext.HTML), which must never be bypassed for it.
 */
export function renderChatMarkdown(markdown: string): string {
  return chatMarked.parse(trimIndentation(markdown), { async: false });
}

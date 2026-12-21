/**
 * Citation markers in assistant answers, and which of them marked renders as
 * running text.
 *
 * MessageComponent swaps every citation marker the reader sees as prose for a
 * clickable chip before MarkdownComponent renders the answer. A marker that
 * marked renders as code — in a fenced or indented code block (also the
 * unclosed one still streaming), an inline code span or raw `<code>` HTML — or
 * inside other raw HTML, a link destination, a bare URL or an image's alt text
 * must stay literal: there the chip's HTML would show up as escaped text, and
 * `arr[1]` in code is an index, not a citation. So does an escaped `\[1]`.
 *
 * marked itself decides which is which. The answer is lexed by a private
 * `Marked` instance — the one the chat renders with (renderChatMarkdown in
 * app.highlight.ts) is left alone — with one extra inline tokenizer for
 * citation markers. Both read the answer after trimIndentation. marked only runs
 * inline tokenizers on inline text, so a marker in code never becomes a
 * citation token. To tell the occurrences apart, the lexer reads a copy of the
 * answer in which marker number k is written as `[` + k in private-use digits
 * + `]`. The copy parses like the answer — only the characters between the
 * brackets differ — with one rule on top, as before: a marker is a citation,
 * never a link label (`[1](url)` is a chip followed by "(url)"), because the
 * citation tokenizer runs before marked's own inline rules.
 *
 * Swapping a prose marker for its chip leaves the parse of everything around
 * it alone: the chip is inline HTML without brackets, backticks, pipes,
 * backslashes, emphasis characters or line breaks.
 */

import { isSnippetId } from '@polder-ai/shared-types';
import { Lexer, Marked, type Token, type TokenizerExtension, type Tokens } from 'marked';

/** A citation marker in an answer. */
export interface CitationMarker {
  /** Offset of the opening `[`. */
  start: number;
  /** Offset just past the closing `]`. */
  end: number;
  /** Snippet id of a snippet-id marker: `[filesystem-2-19]` → `filesystem-2-19`. */
  id?: string;
  /** Number of a legacy numeric marker: `[3]` → 3. */
  index?: number;
}

/**
 * A bracketed token that may be a citation marker. It is one when the token
 * has the shape of a snippet id (`isSnippetId` from shared-types, the same
 * rule as the fusion service: any agent prefix, a numeric tail, e.g.
 * `[filesystem-2-19]`, `[jira-3-0]`), so bracketed prose like "[fs-verify]"
 * stays literal text and a new agent needs no change here; or when it is a
 * legacy numeric `[N]` marker from older persisted answers.
 */
const MARKER = /\[([^[\]\s]{1,200})\]/g;
const LEGACY_INDEX = /^\d+$/;

/**
 * Syntax without which no marker can end up outside running text: a code
 * fence or span (a backtick, `~~~`), indented code (a tab or four spaces), raw
 * HTML or an autolink (`<`), an escape (`\`), a link destination or reference
 * definition (`](`, `]:`), an image (`![`) or a bare URL (`www.`, `://`). An
 * answer with none of it — plain prose — skips the lexer, and so does the
 * inline text of a plain-prose paragraph.
 */
const MAY_HIDE_MARKERS = /[`<\\\t]|~~~| {4}|\]\(|\]:|!\[|:\/\/|www\./i;

/**
 * Private-use digits for marker numbers in the lexer's copy (U+E000–U+F8FE).
 * Private-use characters of the answer itself become U+F8FF there — also a
 * private-use character, so they parse the same, but never a digit.
 */
const DIGIT_ZERO = 0xe000;
const DIGIT_BASE = 0xf8ff - DIGIT_ZERO;
const OWN_PRIVATE_USE = /[\ue000-\uf8ff]/g;
const OWN_PRIVATE_USE_STAND_IN = '\uf8ff';
const PROBE_MARKER = /^\[([\ue000-\uf8fe]+)\]/;
const PROBE_MARKERS = /\[([\ue000-\uf8fe]+)\]/g;

/** Citation token of the probe lexer: `marker` is the marker's number k. */
const CITATION_TOKEN = 'rgCitation';

function citationToken(raw: string, digits: string): Tokens.Generic {
  let marker = 0;
  for (let i = 0; i < digits.length; i += 1) {
    marker = marker * DIGIT_BASE + digits.charCodeAt(i) - DIGIT_ZERO;
  }
  return { type: CITATION_TOKEN, raw, marker };
}

const citationTokenizer: TokenizerExtension = {
  name: CITATION_TOKEN,
  level: 'inline',
  // No `start`: marked's inline text rule already stops in front of every `[`.
  tokenizer(src) {
    const match = PROBE_MARKER.exec(src);
    // Between raw <code>, <pre>, <kbd> or <script> tags marked keeps text raw.
    return match && !this.lexer.state.inRawBlock ? citationToken(match[0], match[1]) : undefined;
  },
};

/** The chat page's marked options (see renderChatMarkdown), plus the probe. */
const probe = new Marked({ gfm: true, breaks: true, extensions: [citationTokenizer] });

/** An inline run's tokens and the lexer state after it. */
interface InlineRun {
  tokens: Token[];
  inLink: boolean;
  inRawBlock: boolean;
  linkEmitted: boolean;
}

/**
 * Inline tokens of recently lexed blocks, keyed by the lexer state an inline
 * run starts in plus the block's text. While an answer streams only the block
 * being written changes, so every settled block costs a lookup instead of an
 * inline lex — the bulk of marked's work. Map order doubles as LRU order.
 */
const inlineRuns = new Map<string, InlineRun>();
const INLINE_RUNS_MAX = 512;

/**
 * marked's lexer, sparing the inline pass where it can for the top-level
 * inline runs — one per paragraph, heading or table cell, queued by the block
 * pass. A plain-prose run (see MAY_HIDE_MARKERS) gets its citation tokens
 * directly: marked would tokenize every marker in it, and without a tag in it
 * the lexer state stays as it is. Other runs of settled blocks are served from
 * `inlineRuns`. Lexed as usual: nested runs, runs that start with tokens (a
 * task checkbox), every run of a document with link reference definitions
 * (inline lexing reads those too), and — without caching it — the last run,
 * the block still being written.
 */
class ProbeLexer extends Lexer {
  private nested = 0;

  override inlineTokens(src: string, tokens: Token[] = []): Token[] {
    if (this.nested > 0 || tokens.length > 0 || Object.keys(this.tokens.links).length > 0) {
      return this.lexRun(src, tokens);
    }
    const state = this.state;
    if (!MAY_HIDE_MARKERS.test(src)) {
      if (!state.inRawBlock) {
        for (const match of src.matchAll(PROBE_MARKERS)) {
          tokens.push(citationToken(match[0], match[1]));
        }
      }
      return tokens;
    }
    if (this.inlineQueue[this.inlineQueue.length - 1]?.tokens === tokens) {
      return this.lexRun(src, tokens);
    }
    const key = `${+state.inLink}${+state.inRawBlock}${+state.linkEmitted}${src}`;
    const cached = inlineRuns.get(key);
    if (cached) {
      inlineRuns.delete(key);
      inlineRuns.set(key, cached);
      for (const token of cached.tokens) {
        tokens.push(token);
      }
      state.inLink = cached.inLink;
      state.inRawBlock = cached.inRawBlock;
      state.linkEmitted = cached.linkEmitted;
      return tokens;
    }
    this.lexRun(src, tokens);
    inlineRuns.set(key, {
      tokens: tokens.slice(),
      inLink: state.inLink,
      inRawBlock: state.inRawBlock,
      linkEmitted: state.linkEmitted,
    });
    if (inlineRuns.size > INLINE_RUNS_MAX) {
      inlineRuns.delete(inlineRuns.keys().next().value as string);
    }
    return tokens;
  }

  private lexRun(src: string, tokens: Token[]): Token[] {
    this.nested += 1;
    try {
      return super.inlineTokens(src, tokens);
    } finally {
      this.nested -= 1;
    }
  }
}

/**
 * Adds the number of every citation token in `tokens` to `prose`. Walks the
 * final token tree only: marked lexes some text more than once and drops the
 * extra tokens (a blockquote's lazy continuation, a link inside link text).
 */
function collectProse(tokens: readonly Token[], prose: Set<number>): void {
  for (const token of tokens) {
    switch (token.type) {
      case CITATION_TOKEN:
        prose.add((token as Tokens.Generic)['marker'] as number);
        break;
      case 'image':
        // Its text becomes the alt attribute, not running text.
        break;
      case 'list':
        collectProse((token as Tokens.List).items, prose);
        break;
      case 'table': {
        const table = token as Tokens.Table;
        for (const cell of table.header) {
          collectProse(cell.tokens, prose);
        }
        for (const row of table.rows) {
          for (const cell of row) {
            collectProse(cell.tokens, prose);
          }
        }
        break;
      }
      default:
        if ('tokens' in token && token.tokens) {
          collectProse(token.tokens, prose);
        }
    }
  }
}

/**
 * Runs before marked, in renderChatMarkdown and in this file's lexer alike, so
 * both read the same text: every line loses up to as much indentation as the
 * first non-empty line has. An answer whose first line is not indented —
 * nearly every one — is returned as is.
 */
export function trimIndentation(markdown: string): string {
  if (/^\S/.test(markdown)) {
    return markdown;
  }
  let indentStart: number | undefined;
  return markdown
    .split('\n')
    .map((line) => {
      let lineIndentStart = indentStart;
      if (line.length > 0) {
        const indent = line.search(/\S|$/);
        lineIndentStart =
          lineIndentStart === undefined ? indent : Math.min(indent, lineIndentStart);
      }
      if (indentStart === undefined) {
        indentStart = lineIndentStart;
      }
      return lineIndentStart ? line.substring(lineIndentStart) : line;
    })
    .join('\n');
}

/** Marker number k in private-use digits, most significant first. */
function probeDigits(k: number): string {
  let digits = '';
  let rest = k;
  do {
    digits = String.fromCharCode(DIGIT_ZERO + (rest % DIGIT_BASE)) + digits;
    rest = Math.floor(rest / DIGIT_BASE);
  } while (rest > 0);
  return digits;
}

/**
 * Numbers k of the markers that marked reads as running text, lexing the copy
 * of `markdown` described at the top of this file.
 */
function proseMarkerNumbers(markdown: string, markers: readonly CitationMarker[]): Set<number> {
  const ownPrivateUse = markdown.search(OWN_PRIVATE_USE) >= 0;
  const keep = (text: string): string =>
    ownPrivateUse ? text.replace(OWN_PRIVATE_USE, OWN_PRIVATE_USE_STAND_IN) : text;
  let copy = '';
  let last = 0;
  markers.forEach((marker, k) => {
    copy += `${keep(markdown.slice(last, marker.start))}[${probeDigits(k)}]`;
    last = marker.end;
  });
  copy += keep(markdown.slice(last));

  const prose = new Set<number>();
  try {
    collectProse(new ProbeLexer(probe.defaults).lex(trimIndentation(copy)), prose);
  } catch {
    // marked gave up on this text: leave every marker literal rather than
    // risk a chip inside code.
    prose.clear();
  }
  return prose;
}

/**
 * The citation markers in `markdown` that marked renders as running text, in
 * order of appearance.
 */
export function proseCitationMarkers(markdown: string): CitationMarker[] {
  const markers: CitationMarker[] = [];
  for (const match of markdown.matchAll(MARKER)) {
    const token = match[1];
    const legacy = LEGACY_INDEX.test(token);
    if (!legacy && !isSnippetId(token)) {
      continue;
    }
    markers.push({
      start: match.index,
      end: match.index + match[0].length,
      ...(legacy ? { index: Number(token) } : { id: token }),
    });
  }
  if (markers.length === 0 || !MAY_HIDE_MARKERS.test(markdown)) {
    return markers;
  }
  const prose = proseMarkerNumbers(markdown, markers);
  return markers.filter((_marker, k) => prose.has(k));
}

/**
 * Compact chip number per distinct snippet id, by order of first appearance
 * among `markers`. Later text leaves earlier numbers alone unless it turns an
 * earlier marker into code (a closing backtick), so the numbers stay put while
 * an answer streams. `allowed` — the ids of the delivered snippets, or null
 * before they arrive — leaves ids without a snippet unnumbered: they stay
 * literal text instead of becoming dead chips.
 */
export function numberCitations(
  markers: readonly CitationMarker[],
  allowed: ReadonlySet<string> | null,
): Map<string, number> {
  const numbers = new Map<string, number>();
  for (const { id } of markers) {
    if (id !== undefined && !numbers.has(id) && (allowed === null || allowed.has(id))) {
      numbers.set(id, numbers.size + 1);
    }
  }
  return numbers;
}

/**
 * `markdown` with each of `markers` swapped for a clickable chip: a snippet id
 * by its number in `numbers` (without one it stays literal), a legacy `[N]`
 * marker as N — those are not checked against the sources. `label(n)` is the
 * chip's accessible name and tooltip ("Source 3"), in the active language.
 *
 * IMPORTANT — sanitizer contract: MarkdownComponent runs the rendered HTML
 * through Angular's DomSanitizer (SecurityContext.HTML), which strips `<button>` and
 * all `data-*` attributes. Anchors with `class`, a fragment `href`, `role` and
 * `aria-*` survive the whitelist, so the marker reference is encoded IN the
 * href fragment, where MessageComponent's delegated click handler reads it:
 *   `#cite-id-<snippetId>` for id markers ([filesystem-2-19], [jira-3-0])
 *   `#cite-idx-<N>`        for legacy numeric [N] markers
 */
export function swapCitationMarkers(
  markdown: string,
  markers: readonly CitationMarker[],
  numbers: ReadonlyMap<string, number>,
  label: (n: number) => string,
): string {
  let swapped = '';
  let last = 0;
  for (const marker of markers) {
    const n = marker.id === undefined ? marker.index : numbers.get(marker.id);
    if (n === undefined) {
      continue;
    }
    const ref = marker.id === undefined ? `idx-${n}` : `id-${marker.id}`;
    const text = escapeAttribute(label(n));
    swapped +=
      markdown.slice(last, marker.start) +
      `<a class="pl-citation-marker" href="#cite-${ref}" role="button" aria-label="${text}" title="${text}">${n}</a>`;
    last = marker.end;
  }
  return last === 0 ? markdown : swapped + markdown.slice(last);
}

/** Makes `value` safe inside a double-quoted HTML attribute. */
function escapeAttribute(value: string): string {
  return value
    .replaceAll('&', '&amp;')
    .replaceAll('"', '&quot;')
    .replaceAll('<', '&lt;')
    .replaceAll('>', '&gt;');
}

/**
 * Which Mermaid sources are small enough to draw (#513).
 *
 * Mermaid lays a diagram out on the main thread and cannot be interrupted, so a block that would
 * hold the page has to be recognized before mermaid sees it. These are counts over the text, not
 * a parser: they read a little too much rather than too little, and a refused block is still
 * readable as code. Loaded with mermaid, in a chunk of its own. `MAX_DIAGRAM_CHARS`
 * (app.highlight.ts) and `maxEdges` (MERMAID_CONFIG) bound the rest. The numbers were measured with mermaid 12.4.1 in headless Chromium; the largest
 * diagram each lets through takes about one to two seconds. Measure again on a mermaid upgrade.
 */

/** Limits of one diagram type; what is not set comes from `DEFAULT_LIMITS`. */
interface DiagramLimits {
  /** Statements: lines, `;` and `&`. */
  statements: number;
  /** Characters on one line, and in one label or note (which may span lines). */
  text: number;
  /** Characters of the whole source. */
  chars?: number;
  /** Relations (`--`, `..`), for the types whose layout time follows them. */
  relations?: number;
  /** Different words outside quotes, for the grammars that read several statements on a line. */
  names?: number;
}

const DEFAULT_LIMITS: DiagramLimits = { statements: 300, text: 2000 };

/** The types that need other limits, by mermaid's own test of a source's first word. */
const TYPE_LIMITS: readonly (readonly [RegExp, Partial<DiagramLimits>])[] = [
  [/^(?:graph|flowchart|swimlane-beta|agentflow)/, { statements: 400 }],
  [/^(?:sequenceDiagram|gantt|gitGraph|C4)/, { statements: 600 }],
  [/^classDiagram/, { statements: 400, relations: 150 }],
  [/^erDiagram/, { statements: 500, relations: 200, names: 800 }],
  [/^stateDiagram/, { relations: 300, names: 800 }],
  // These wrap text word by word, in a time that grows with the square of its length.
  [/^(?:timeline|requirement)/, { text: 500, chars: 8000 }],
  // Finds a place for the circles by trial: the time explodes with their number.
  [/^venn-beta/, { statements: 30 }],
];

/** Blocks in a `block` diagram, counting the cells of `space:n`; and its nested `block`s. */
const MAX_BLOCKS = 200;
const MAX_NESTED_BLOCKS = 10;
/** Days of all tasks of a gantt with `excludes`: mermaid walks through them one by one. */
const MAX_EXCLUDED_DAYS = 30_000;
const DAYS_PER_UNIT: Readonly<Record<string, number>> = {
  ms: 1 / 86_400_000,
  s: 1 / 86_400,
  m: 1 / 1440,
  h: 1 / 24,
  d: 1,
  w: 7,
  M: 31,
  y: 366,
};

/** Text that may span lines: in quotes, in square or round brackets, or a note in a state diagram. */
const LABEL = /"[^"]*"|\[[^\]]*\]|\([^)]*\)|\bnote\b[\s\S]*?\bend note\b/gi;

/** `source` from its first word on: without front matter, directives and comment lines. */
function diagramBody(source: string): string {
  return source
    .replace(/^---[ \t]*\r?\n[\s\S]*?\r?\n---[ \t]*(?:\r?\n|$)/, '')
    .replace(/%%\{[\s\S]*?\}%%/g, '')
    .replace(/^\s*%%(?!\{).*$/gm, '')
    .trim();
}

function count(text: string, pattern: RegExp): number {
  return text.match(pattern)?.length ?? 0;
}

/** True when laying out `source` could hold the page for more than a second or two. */
export function isTooLargeDiagram(source: string): boolean {
  const body = diagramBody(source);
  if (!/^[a-z]/i.test(body) || body.includes('%%{')) {
    // Front matter or a directive this file reads otherwise than mermaid: the type is a guess.
    return true;
  }
  const limits: DiagramLimits = {
    ...DEFAULT_LIMITS,
    ...TYPE_LIMITS.find(([type]) => type.test(body))?.[1],
  };
  const unquoted = body.replace(/"[^"]*"/g, '""');
  if (
    count(body, /\n/g) + count(unquoted, /[;&]/g) >= limits.statements ||
    body.length > (limits.chars ?? Infinity) ||
    body.split('\n').some((line) => line.length > limits.text) ||
    (body.match(LABEL) ?? []).some((label) => label.length > limits.text) ||
    count(unquoted, /--+|\.\.+/g) > (limits.relations ?? Infinity) ||
    new Set(unquoted.match(/[\w-]+/g)).size > (limits.names ?? Infinity)
  ) {
    return true;
  }
  if (/^block/.test(body)) {
    return isTooLargeBlockDiagram(unquoted);
  }
  return /^gantt/.test(body) && isTooLongGantt(body);
}

/** `block`: one line can hold many blocks, `space:n` makes n of them, nesting doubles the time. */
function isTooLargeBlockDiagram(body: string): boolean {
  const spaces = (body.match(/:\s*\d+/g) ?? []).reduce((sum, n) => sum + Number(n.slice(1)), 0);
  return (
    count(body, /\S+/g) + spaces > MAX_BLOCKS || count(body, /\bblock\b/g) - 1 > MAX_NESTED_BLOCKS
  );
}

/** `gantt` with `excludes`: every day of every task is checked against the excluded days. */
function isTooLongGantt(body: string): boolean {
  if (!/^\s*excludes\b/im.test(body)) {
    return false;
  }
  let days = 0;
  for (const [, n, unit] of body.matchAll(/(\d+(?:\.\d+)?)\s*(ms|[smhdwMy])\b/g)) {
    days += Number(n) * DAYS_PER_UNIT[unit];
  }
  return days > MAX_EXCLUDED_DAYS || /\buntil\b/.test(body);
}

/**
 * Which Mermaid sources are small enough to draw (#513).
 *
 * Mermaid lays a diagram out on the main thread and cannot be interrupted, so a block that would
 * hold the page has to be recognized before mermaid sees it. These are counts over the text, not
 * a parser: they read a little too much rather than too little, and a refused block is still
 * readable as code. `MAX_DIAGRAM_CHARS` (app.highlight.ts) and `maxEdges` (MERMAID_CONFIG) bound
 * the rest. The numbers were measured with mermaid 12.4.1 in headless Chromium; the largest
 * diagram each lets through takes about one to three seconds. Measure again on a mermaid upgrade.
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
  /** Classes: `class` declarations, and names before a `:` (`Order : +int id`). */
  classes?: number;
}

const DEFAULT_LIMITS: DiagramLimits = { statements: 300, text: 2000 };

/** The types that need other limits, by mermaid's own test of a source's first word. */
const TYPE_LIMITS: readonly (readonly [RegExp, Partial<DiagramLimits>])[] = [
  [/^(?:graph|flowchart|swimlane-beta|agentflow)/, { statements: 400 }],
  [/^(?:sequenceDiagram|gantt|gitGraph|C4)/, { statements: 600 }],
  [/^classDiagram/, { statements: 650, text: 1000, relations: 150, classes: 250 }],
  [/^erDiagram/, { statements: 850, relations: 200, names: 1000 }],
  [/^stateDiagram/, { relations: 300, names: 800 }],
  // These wrap text word by word, in a time that grows with the square of its length.
  [/^(?:timeline|requirement)/, { text: 500, chars: 8000 }],
  // Nested groups: the time grows with the cube of their number.
  [/^architecture/, { statements: 100 }],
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

function count(text: string, pattern: RegExp): number {
  return text.match(pattern)?.length ?? 0;
}

/**
 * True when laying out `body` could hold the page for more than a few seconds. `body` starts with
 * the diagram type: without front matter, directives and comments (mermaid-source.ts).
 */
export function isTooLargeDiagram(body: string): boolean {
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
    new Set(unquoted.match(/[\w-]+/g)).size > (limits.names ?? Infinity) ||
    (limits.classes !== undefined && countClasses(unquoted) > limits.classes)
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

function countClasses(body: string): number {
  const named = new Set(body.match(/(?:^|;)[^\S\n]*[^\s:;]+[^\S\n]*:(?!:)/gm)).size;
  return count(body, /\bclass\b/g) + named;
}

/** Gantt lines that mermaid takes as text to their end (a `}` could end a description first). */
const GANTT_TEXT_LINE =
  /^[^\S\n]*(?:(?:(?:title|section)\s|acc(?:Title|Descr)\s*:)[^}\n]*|todayMarker\s[^;}\n]*|(?:date|axis)Format\s[^#;}\n]*)$/gim;

/**
 * `gantt` with `excludes`: every day of every task is checked against the excluded days, unless
 * the task ends on a `YYYY-MM-DD` date. An end date in another format counts for all the years in
 * the diagram; a date without a year of four digits could be any.
 */
function isTooLongGantt(body: string): boolean {
  if (!/\bexcludes\b/i.test(body)) {
    return false;
  }
  if (/\b(?:call|href)\s/i.test(body)) {
    // Its argument may span lines, and end where a line looks like text.
    return true;
  }
  let days = 0;
  let dated = 0;
  const dates: string[] = [];
  for (const [, data] of body.replace(GANTT_TEXT_LINE, '').matchAll(/:([^#\n;]+)/g)) {
    const fields = data.split(',').map((field) => field.trim());
    const end = fields.at(-1) ?? '';
    const start = fields.at(-2) ?? '';
    const [, amount, unit] = /^(\d+(?:\.\d+)?)(ms|[smhdwMy])$/.exec(end) ?? [];
    if (/^until\s/.test(end)) {
      return true;
    }
    if (unit) {
      days += Number(amount) * DAYS_PER_UNIT[unit];
    } else if (!isIsoDate(end)) {
      dated++;
      dates.push(end);
    }
    if (/\d/.test(start) && !/^after\s/.test(start)) {
      dates.push(start);
    }
  }
  if (dated > 0) {
    if (dates.some((date) => !/\d{4}/.test(date) || /\d{5}/.test(date))) {
      return true;
    }
    const years = dates.flatMap((date) => date.match(/\d{3,}/g) ?? []).map(Number);
    // A task after an unknown one starts today.
    const first = Math.min(new Date().getFullYear(), ...years);
    days += dated * (Math.max(...years) - first + 1) * DAYS_PER_UNIT['y'];
  }
  return days > MAX_EXCLUDED_DAYS;
}

function isIsoDate(text: string): boolean {
  return /^\d{4}-\d\d-\d\d$/.test(text) && !!new Date(`${text}T00:00Z`).toJSON()?.startsWith(text);
}

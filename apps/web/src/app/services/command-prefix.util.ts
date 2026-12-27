/**
 * The typed prefixes of the chat box (#480, ADR 0030): `@name` picks a source, `/name` starts an
 * action. Pure functions; CommandBarComponent decides what happens with the result.
 *
 *   - A prefix counts only at the start of the text (after white space), and several can follow
 *     each other: `@jira @confluence what did we decide?`.
 *   - A name works in every language of the app at once, in any case. Punctuation may end it, also
 *     without a space (`@jira: ...`, `@jira,what`, `@jira?`); a dot needs one (`@jira.example`).
 *   - Invisible characters, such as a zero-width space that came along with a copy, do not count.
 *   - A name that no command has is text, and so is everything after it: `@bob`, `/etc/hosts`,
 *     and `@jira's` stay in the question. One that is nearly a name (`@jir`) is reported by
 *     `nearMiss`, because sending it as text would search every source.
 */

import type { CommandInfo, CommandKind } from '@polder-ai/shared-types';

import { type AppLang, AVAILABLE_LANGS } from '../i18n/i18n.config';

/** A whole prefix token at the start of a text: the white space before it, `@` or `/`, the name. */
const TOKEN =
  /^([\s\p{Cf}]*)([@/])([\p{L}\p{N}\p{Cf}][\p{L}\p{M}\p{N}\p{Cf}-]*)(?:[,:;?!]+|\.*(?=\s|$))/u;
/** What may be typed after `@` or `/` while the menu is open: a name in progress. */
const PARTIAL_NAME = /^[\p{L}\p{M}\p{N}\p{Cf}-]*$/u;
/** White space and invisible characters at the start of a text. */
const BLANK_START = /^[\s\p{Cf}]*/u;

export const PREFIX_OF: Readonly<Record<CommandKind, '@' | '/'>> = { source: '@', action: '/' };

/** The command as a user types it in `lang`, with its prefix: `@documenten`. */
export function typedName(command: CommandInfo, lang: AppLang): string {
  return `${PREFIX_OF[command.kind]}${command.names[lang]}`;
}

/** Every name and alias of a command, in every language, each once. */
export function allNames(command: CommandInfo): string[] {
  return [
    ...new Set(
      AVAILABLE_LANGS.flatMap((lang) => [command.names[lang], ...(command.aliases[lang] ?? [])]),
    ),
  ];
}

function normalized(name: string): string {
  return name
    .replace(/\p{Cf}/gu, '')
    .normalize('NFC')
    .toLowerCase();
}

function find(
  commands: readonly CommandInfo[],
  prefix: string,
  name: string,
): CommandInfo | undefined {
  const typed = normalized(name);
  return commands.find((c) => PREFIX_OF[c.kind] === prefix && allNames(c).includes(typed));
}

/** The text starts with something that can be a command, so the list of commands is needed. */
export function startsWithPrefix(text: string): boolean {
  return TOKEN.test(text);
}

export interface ParsedText {
  /** The commands at the start of the text, in the order typed. */
  commands: CommandInfo[];
  /** The text without them. */
  rest: string;
}

export function parsePrefixes(text: string, known: readonly CommandInfo[]): ParsedText {
  const commands: CommandInfo[] = [];
  let rest = text;
  for (;;) {
    const token = TOKEN.exec(rest);
    const command = token && find(known, token[2]!, token[3]!);
    if (!command) {
      return { commands, rest: (commands.length ? rest.replace(BLANK_START, '') : rest).trim() };
    }
    commands.push(command);
    rest = rest.slice(token[0].length);
  }
}

/** A typed name that no command has, and the command it probably means. */
export interface NearMiss {
  /** As typed, with its prefix: `@jir`. */
  typed: string;
  command: CommandInfo;
}

/**
 * The unknown name `text` starts with, when it is the start of a command's name or a typing error
 * away from it; else null. `@bob` is no near miss.
 */
export function nearMiss(text: string, known: readonly CommandInfo[]): NearMiss | null {
  const token = TOKEN.exec(text);
  const name = token ? normalized(token[3]!) : '';
  if (!token || name.length < 2 || find(known, token[2]!, name)) {
    return null;
  }
  const command = known.find(
    (c) => PREFIX_OF[c.kind] === token[2] && allNames(c).some((n) => isNear(name, n)),
  );
  return command ? { typed: token[2]! + name, command } : null;
}

function isNear(typed: string, name: string): boolean {
  return (
    name.startsWith(typed) ||
    (typed.length > 2 && distance(typed, name) <= (name.length < 8 ? 1 : 2))
  );
}

/** Edits (a letter more, less, other, or two swapped) between two names. */
function distance(a: string, b: string): number {
  if (Math.abs(a.length - b.length) > 2) {
    return 3;
  }
  let before: number[] = [];
  let row = Array.from({ length: b.length + 1 }, (_, j) => j);
  for (let i = 1; i <= a.length; i++) {
    const next = [i];
    for (let j = 1; j <= b.length; j++) {
      const same = a[i - 1] === b[j - 1] ? 0 : 1;
      let least = Math.min(row[j]! + 1, next[j - 1]! + 1, row[j - 1]! + same);
      if (i > 1 && j > 1 && a[i - 1] === b[j - 2] && a[i - 2] === b[j - 1]) {
        least = Math.min(least, before[j - 2]! + 1);
      }
      next.push(least);
    }
    before = row;
    row = next;
  }
  return row[b.length]!;
}

/** A prefix that is being typed at the caret. */
export interface OpenPrefix {
  kind: CommandKind;
  /** The part of the name before the caret. */
  query: string;
  /** Where the token starts and ends in the text, to take it out once a command is chosen. */
  start: number;
  end: number;
}

/**
 * The prefix the caret is in, or null: the menu is then closed. It must be at the start of the
 * text, with only known commands before it. The caret stands at the end of the name, or right
 * after an `@` or `/` that was typed in front of an existing question.
 */
export function openPrefix(
  text: string,
  caret: number,
  known: readonly CommandInfo[],
): OpenPrefix | null {
  let at = 0;
  for (;;) {
    const token = TOKEN.exec(text.slice(at));
    if (!token || caret <= at + token[0].length || !find(known, token[2]!, token[3]!)) {
      break;
    }
    at += token[0].length;
  }
  const start = at + (BLANK_START.exec(text.slice(at))?.[0].length ?? 0);
  const prefix = text[start];
  if ((prefix !== '@' && prefix !== '/') || caret <= start) {
    return null;
  }
  const query = text.slice(start + 1, caret);
  const next = text[caret];
  if (
    !PARTIAL_NAME.test(query) ||
    (query !== '' && next !== undefined && !/[\s\p{Cf}]/u.test(next))
  ) {
    return null;
  }
  return { kind: prefix === '@' ? 'source' : 'action', query, start, end: caret };
}

/** The commands of `kind` with a name that starts with `query`; an exact name comes first. */
export function matchCommands(
  known: readonly CommandInfo[],
  kind: CommandKind,
  query: string,
): CommandInfo[] {
  const typed = normalized(query);
  const matches = known.filter(
    (c) => c.kind === kind && allNames(c).some((name) => name.startsWith(typed)),
  );
  const exact = matches.filter((c) => allNames(c).includes(typed));
  return [...exact, ...matches.filter((c) => !exact.includes(c))];
}

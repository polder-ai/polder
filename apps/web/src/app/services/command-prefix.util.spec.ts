/** The typed prefixes of the chat box: what counts as a command, and what stays text. */

import type { CommandInfo, CommandKind } from '@polder-ai/shared-types';

import {
  matchCommands,
  nearMiss,
  openPrefix,
  parsePrefixes,
  startsWithPrefix,
} from './command-prefix.util';

function command(
  id: string,
  kind: CommandKind,
  en: string,
  nl: string,
  aliases: string[] = [],
): CommandInfo {
  return {
    id,
    kind,
    names: { en, nl },
    aliases: { en: aliases, nl: [] },
    description: { en: id, nl: id },
    example: { en: id, nl: id },
    available: true,
  };
}

const COMMANDS = [
  command('jira', 'source', 'jira', 'jira'),
  command('filesystem', 'source', 'documents', 'documenten', ['files', 'bestanden']),
  command('conversation', 'source', 'chat-files', 'chatbestanden'),
  command('calculate', 'action', 'calculate', 'bereken'),
];

function parsed(text: string): [string[], string] {
  const { commands, rest } = parsePrefixes(text, COMMANDS);
  return [commands.map((c) => c.id), rest];
}

describe('parsePrefixes', () => {
  it.each<[string, string[], string]>([
    ['@jira what is open?', ['jira'], 'what is open?'],
    ['  @JIRA  @Documenten what?', ['jira', 'filesystem'], 'what?'],
    ['@jira, @files: what?', ['jira', 'filesystem'], 'what?'],
    ['@chat-files\nwhat?', ['conversation'], 'what?'],
    ['/bereken the total', ['calculate'], 'the total'],
    ['@jira', ['jira'], ''],
    ['@jira @bob said what?', ['jira'], '@bob said what?'],
    ['@jira,what', ['jira'], 'what'],
    ['@jira,@files:what', ['jira', 'filesystem'], 'what'],
    ['@jira? what', ['jira'], 'what'],
    ['@jira?', ['jira'], ''],
    ['@jira... what', ['jira'], 'what'],
    ['\u200b@jira\u200b what', ['jira'], 'what'],
    ['@\u200bji\u200bra \u200b', ['jira'], ''],
  ])('takes the commands off %j', (text, ids, rest) => {
    expect(parsed(text)).toEqual([ids, rest]);
  });

  it.each([
    'what does @jira say?',
    '@bob what?',
    "@jira's issues",
    '@jira.example.com',
    '@jir what?',
    '/etc/hosts what is it?',
    '/calculate/total',
    '/jira what?',
    '@calculate the total',
    '@ jira',
    'mail jan@example.com',
  ])('leaves %j as text', (text) => {
    expect(parsed(text)).toEqual([[], text]);
  });

  it('needs the list of commands only for a text that can start with one', () => {
    expect(startsWithPrefix(' @bob hi')).toBe(true);
    expect(startsWithPrefix("@jira's issues")).toBe(true);
    expect(startsWithPrefix('/etc/hosts')).toBe(false);
    expect(startsWithPrefix('hi @jira')).toBe(false);
  });
});

describe('nearMiss', () => {
  it.each([
    ['@jir what?', '@jir', 'jira'],
    ['@JIAR,what?', '@jiar', 'jira'],
    ['@jirra', '@jirra', 'jira'],
    ['@document what?', '@document', 'filesystem'],
    ['@documnten what?', '@documnten', 'filesystem'],
    ['/calcualte the total', '/calcualte', 'calculate'],
    ['/jira what?', '/jira', 'jira'],
    ['/Bestanden: what?', '/bestanden', 'filesystem'],
    ['@calculate the total', '@calculate', 'calculate'],
    ["@jira's issues", "@jira's", 'jira'],
    ['@JIRA\u2019s, what?', '@jira\u2019s', 'jira'],
    ["@documents' dates", "@documents'", 'filesystem'],
    ["/jira's issues", "/jira's", 'jira'],
    ["@jir's issues", "@jir's", 'jira'],
  ])('finds the command in %j', (text, typed, id) => {
    const near = nearMiss(text, COMMANDS);
    expect([near?.typed, near?.command.id]).toEqual([typed, id]);
  });

  it.each([
    '@bob what?',
    '@jan what?',
    '@j what?',
    '@documentation what?',
    '@jira what?',
    '/jir what?',
    '/etc/hosts',
    "@bob's",
    "@jira'something else",
    "what is @jira's",
    'hi @jir',
  ])('finds nothing in %j', (text) => {
    expect(nearMiss(text, COMMANDS)).toBeNull();
  });
});

describe('openPrefix', () => {
  const at = (marked: string) => {
    const caret = marked.indexOf('|');
    return openPrefix(marked.replaceAll('|', ''), caret, COMMANDS);
  };

  it.each([
    ['@|', { kind: 'source', query: '', start: 0, end: 1 }],
    ['/cal|', { kind: 'action', query: 'cal', start: 0, end: 4 }],
    ['@jira @doc|', { kind: 'source', query: 'doc', start: 6, end: 10 }],
    ['@|what is open?', { kind: 'source', query: '', start: 0, end: 1 }],
    ['@ji| what is open?', { kind: 'source', query: 'ji', start: 0, end: 3 }],
  ])('is open in %j', (marked, expected) => {
    expect(at(marked)).toEqual(expected);
  });

  it.each(['|@', '@jira |', '@bob @|', 'what @|', '/etc/|', '@ji|ra', '|', '@jira what|'])(
    'is closed in %j',
    (marked) => {
      expect(at(marked)).toBeNull();
    },
  );
});

describe('matchCommands', () => {
  const ids = (kind: CommandKind, query: string) =>
    matchCommands(COMMANDS, kind, query).map((c) => c.id);

  it('finds a name in every language and an alias, of the right kind only', () => {
    expect(ids('source', '')).toEqual(['jira', 'filesystem', 'conversation']);
    expect(ids('source', 'DOCUMENTEN')).toEqual(['filesystem']);
    expect(ids('source', 'fi')).toEqual(['filesystem']);
    expect(ids('action', 'b')).toEqual(['calculate']);
    expect(ids('source', 'calc')).toEqual([]);
  });

  it('puts an exact name first', () => {
    const more = [command('jira-old', 'source', 'jira-old', 'jira-old'), ...COMMANDS];
    expect(matchCommands(more, 'source', 'jira').map((c) => c.id)).toEqual(['jira', 'jira-old']);
  });
});

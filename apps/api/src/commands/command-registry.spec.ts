/**
 * The command registry (#480, ADR 0030): complete texts in every language, no name that two
 * commands of one prefix share, and the names of agents that are not built in, collisions with
 * the built-in names included.
 */

import { APP_LANGUAGES, type AgentInfo } from '@polder-ai/shared-types';

import { BUILTIN_AGENT_IDS } from '../config/agent-manifests';

import {
  ACTION_COMMANDS,
  type CommandDefinition,
  commandNames,
  sourceCommands,
} from './command-registry';

const BUILTIN: AgentInfo[] = BUILTIN_AGENT_IDS.map((id) => ({ id, displayName: id }));

/** Names that two commands claim; within one command a name may repeat across languages. */
function shared(commands: readonly CommandDefinition[]): string[] {
  const all = commands.flatMap((c) => [...new Set(commandNames(c))]);
  return all.filter((name, i) => all.indexOf(name) !== i);
}

function find(commands: readonly CommandDefinition[], id: string): CommandDefinition {
  const found = commands.find((c) => c.id === id);
  if (!found) throw new Error(`no command ${id}`);
  return found;
}

describe('the built-in commands', () => {
  const sources = sourceCommands(BUILTIN).commands;

  it('have the names the plan fixes, in both languages', () => {
    const names = Object.fromEntries(
      [...sources, ...ACTION_COMMANDS].map((c) => [
        c.id,
        APP_LANGUAGES.map((l) => [c.names[l], ...c.aliases[l]].join(' ')),
      ]),
    );
    expect(APP_LANGUAGES).toEqual(['en', 'nl']);
    expect(names).toEqual({
      confluence: ['confluence', 'confluence'],
      jira: ['jira', 'jira'],
      filesystem: ['documents files filesystem', 'documenten bestanden'],
      conversation: ['chat-files', 'chatbestanden'],
      calculate: ['calculate', 'bereken berekenen'],
      incognito: ['incognito', 'incognito'],
      'retry-failed': ['retry-failed', 'opnieuw-proberen'],
      help: ['help info', 'hulp info'],
    });
  });

  it('share no name within a prefix, in any language', () => {
    expect(shared(sources)).toEqual([]);
    expect(shared(ACTION_COMMANDS)).toEqual([]);
  });

  it('explain themselves in every language, with an example that starts with the name', () => {
    for (const command of [...sources, ...ACTION_COMMANDS]) {
      const prefix = command.kind === 'source' ? '@' : '/';
      for (const language of APP_LANGUAGES) {
        expect(command.description[language]).toMatch(/\S.*\.$/);
        expect(command.example[language].split(' ')[0]).toBe(`${prefix}${command.names[language]}`);
      }
    }
  });
});

describe('sourceCommands: agents that are not built in', () => {
  it('are typed by their id, and by their display name as one word', () => {
    const { commands, renamed } = sourceCommands([
      ...BUILTIN,
      { id: 'wiki', displayName: 'Team Wiki (2026)' },
    ]);
    expect(renamed).toEqual([]);
    expect(commands.map((c) => c.id)).toEqual([...BUILTIN_AGENT_IDS, 'wiki', 'conversation']);
    expect(find(commands, 'wiki')).toEqual({
      id: 'wiki',
      kind: 'source',
      names: { en: 'wiki', nl: 'wiki' },
      aliases: { en: ['team-wiki-2026'], nl: ['team-wiki-2026'] },
      description: {
        en: 'Search only Team Wiki (2026).',
        nl: 'Zoek alleen in Team Wiki (2026).',
      },
      example: {
        en: '@wiki What is new this month?',
        nl: '@wiki Wat is er nieuw deze maand?',
      },
    });
  });

  it.each(['documents', 'files', 'documenten', 'bestanden', 'chat-files', 'chatbestanden'])(
    'an agent with the id %s becomes agent-<id>, and keeps its id as the pick',
    (id) => {
      // Also while the built-in agent itself is not enabled.
      const { commands, renamed } = sourceCommands([{ id, displayName: 'Other' }]);
      expect(renamed).toEqual([{ id, name: `agent-${id}` }]);
      expect(find(commands, id).names).toEqual({ en: `agent-${id}`, nl: `agent-${id}` });
      expect(shared(commands)).toEqual([]);
    },
  );

  it('gives no two agents one name, whatever their ids and display names', () => {
    const { commands, renamed } = sourceCommands([
      ...BUILTIN,
      { id: 'agent-files', displayName: 'Documents' },
      { id: 'files', displayName: 'Wiki' },
      { id: 'wiki', displayName: 'Agent files' },
      { id: 'wiki-b', displayName: '***' },
    ]);
    expect(renamed).toEqual([{ id: 'files', name: 'agent-agent-files' }]);
    expect(shared(commands)).toEqual([]);
    // Every display name was taken or empty, so none of them became an alias.
    for (const id of ['agent-files', 'files', 'wiki', 'wiki-b']) {
      expect(find(commands, id).aliases).toEqual({ en: [], nl: [] });
    }
  });
});

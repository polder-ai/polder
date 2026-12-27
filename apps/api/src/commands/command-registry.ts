/**
 * The commands of the chat box (#480, ADR 0030): `@` picks a source, `/` starts an action. The
 * names, aliases, descriptions and examples in every language of the web app; whether a user can
 * use one now is CommandsService.
 *
 *   - The names of the built-in commands are fixed here. A name works in every language at once,
 *     so within one prefix no two commands may share a name or an alias, whatever the language.
 *   - Any other agent is typed by its id. Its display name works too, as one lowercase word with
 *     hyphens, unless that is taken.
 *   - A built-in source wins a collision, also while its agent is not enabled: an agent whose id
 *     is one of its names is typed as `agent-<id>` (`renamed`). Only the name changes; the pick
 *     (CommandInfo.id) stays the agent's id.
 */

import {
  type AgentInfo,
  APP_LANGUAGES,
  type AppLanguage,
  type CommandInfo,
  type LocalizedText,
} from '@polder-ai/shared-types';

import { CONVERSATION_PICK } from './source-picks';

/** A command without its availability, which differs per user. */
export type CommandDefinition = Omit<CommandInfo, 'available' | 'reason'>;

/** The ids of the actions, in menu order. */
export const ACTION_IDS = ['calculate', 'incognito', 'retry-failed', 'help'] as const;
export type ActionId = (typeof ACTION_IDS)[number];

type Texts = Omit<CommandDefinition, 'id' | 'kind'>;

/** The built-in sources: the built-in agents by id, and the files of the chat. */
const BUILTIN_SOURCES: Readonly<Record<string, Texts>> = {
  filesystem: {
    names: { en: 'documents', nl: 'documenten' },
    aliases: { en: ['files', 'filesystem'], nl: ['bestanden'] },
    description: {
      en: 'Search only the shared documents.',
      nl: 'Zoek alleen in de gedeelde documenten.',
    },
    example: {
      en: '@documents What does the travel policy say about hotels?',
      nl: '@documenten Wat staat er in het reisbeleid over hotels?',
    },
  },
  confluence: {
    names: { en: 'confluence', nl: 'confluence' },
    aliases: { en: [], nl: [] },
    description: {
      en: 'Search only the Confluence pages.',
      nl: "Zoek alleen in de Confluence-pagina's.",
    },
    example: {
      en: '@confluence How do I request a new laptop?',
      nl: '@confluence Hoe vraag ik een nieuwe laptop aan?',
    },
  },
  jira: {
    names: { en: 'jira', nl: 'jira' },
    aliases: { en: [], nl: [] },
    description: {
      en: 'Search only the Jira issues.',
      nl: 'Zoek alleen in de Jira-issues.',
    },
    example: {
      en: '@jira What did we decide on the release date?',
      nl: '@jira Wat hebben we besloten over de releasedatum?',
    },
  },
  [CONVERSATION_PICK]: {
    names: { en: 'chat-files', nl: 'chatbestanden' },
    aliases: { en: [], nl: [] },
    description: {
      en: 'Search only the files you added to this chat.',
      nl: 'Zoek alleen in de bestanden die je aan dit gesprek hebt toegevoegd.',
    },
    example: {
      en: '@chat-files What are the main points of the report?',
      nl: '@chatbestanden Wat zijn de hoofdpunten van het rapport?',
    },
  },
};

const ACTIONS: Readonly<Record<ActionId, Texts>> = {
  calculate: {
    names: { en: 'calculate', nl: 'bereken' },
    aliases: { en: [], nl: ['berekenen'] },
    description: {
      en: 'Calculate an average, a total, or the lowest or highest value over the documents of the chosen project.',
      nl: 'Bereken een gemiddelde, een totaal, of de laagste of hoogste waarde over de documenten van het gekozen project.',
    },
    example: {
      en: '/calculate the average price of article X',
      nl: '/bereken de gemiddelde prijs van artikel X',
    },
  },
  incognito: {
    names: { en: 'incognito', nl: 'incognito' },
    aliases: { en: [], nl: [] },
    description: {
      en: 'Start an incognito chat, which Polder does not save.',
      nl: 'Start een incognitogesprek, dat Polder niet bewaart.',
    },
    example: { en: '/incognito', nl: '/incognito' },
  },
  'retry-failed': {
    names: { en: 'retry-failed', nl: 'opnieuw-proberen' },
    aliases: { en: [], nl: [] },
    description: {
      en: 'Index the shared documents again, including the files that failed before. For administrators.',
      nl: 'Indexeer de gedeelde documenten opnieuw, ook de bestanden die eerder mislukten. Voor beheerders.',
    },
    example: { en: '/retry-failed', nl: '/opnieuw-proberen' },
  },
  help: {
    names: { en: 'help', nl: 'hulp' },
    aliases: { en: ['info'], nl: ['info'] },
    description: {
      en: 'Show every command with an explanation and an example.',
      nl: 'Toon alle opdrachten met uitleg en een voorbeeld.',
    },
    example: { en: '/help', nl: '/hulp' },
  },
};

/** The actions, in menu order. */
export const ACTION_COMMANDS: readonly (CommandDefinition & { id: ActionId })[] = ACTION_IDS.map(
  (id) => ({ id, kind: 'action', ...ACTIONS[id] }),
);

/** Every name and alias of a command, in every language. */
export function commandNames(command: Pick<CommandDefinition, 'names' | 'aliases'>): string[] {
  return APP_LANGUAGES.flatMap((language) => [
    command.names[language],
    ...command.aliases[language],
  ]);
}

/** One value for every language. */
function everywhere<T>(value: () => T): Record<AppLanguage, T> {
  return Object.fromEntries(APP_LANGUAGES.map((language) => [language, value()])) as Record<
    AppLanguage,
    T
  >;
}

/** A display name as one typed word: `Team wiki` becomes `team-wiki`. */
function typedName(displayName: string): string {
  return displayName
    .normalize('NFC')
    .toLowerCase()
    .replace(/[^\p{L}\p{M}\p{N}]+/gu, '-')
    .replace(/^-|-$/g, '');
}

function agentCommand(agent: AgentInfo, name: string, alias: string | null): CommandDefinition {
  const example: LocalizedText = {
    en: `@${name} What is new this month?`,
    nl: `@${name} Wat is er nieuw deze maand?`,
  };
  return {
    id: agent.id,
    kind: 'source',
    names: everywhere(() => name),
    aliases: everywhere(() => (alias === null ? [] : [alias])),
    description: {
      en: `Search only ${agent.displayName}.`,
      nl: `Zoek alleen in ${agent.displayName}.`,
    },
    example,
  };
}

export interface SourceCommands {
  /** The enabled agents in the order given, then the files of the chat. */
  commands: CommandDefinition[];
  /** The agents that are typed as `agent-<id>`, because a built-in source has their id as a name. */
  renamed: { id: string; name: string }[];
}

/** The `@` commands of the enabled `agents` (AccessPolicyService.agentInfo). */
export function sourceCommands(agents: readonly AgentInfo[]): SourceCommands {
  const taken = new Set(Object.values(BUILTIN_SOURCES).flatMap(commandNames));
  const others = agents.filter((agent) => !Object.hasOwn(BUILTIN_SOURCES, agent.id));

  // The ids first, so that neither a new name nor a display name takes the id of another agent.
  const names = new Map<string, string>();
  for (const { id } of others) {
    if (!taken.has(id)) names.set(id, id);
  }
  for (const id of names.keys()) taken.add(id);
  const renamed: SourceCommands['renamed'] = [];
  for (const { id } of others) {
    if (names.has(id)) continue;
    let name = `agent-${id}`;
    while (taken.has(name)) name = `agent-${name}`;
    taken.add(name);
    names.set(id, name);
    renamed.push({ id, name });
  }

  const commands = agents.map((agent): CommandDefinition => {
    if (Object.hasOwn(BUILTIN_SOURCES, agent.id)) {
      return { id: agent.id, kind: 'source', ...BUILTIN_SOURCES[agent.id] };
    }
    const alias = typedName(agent.displayName);
    const free = alias !== '' && !taken.has(alias);
    if (free) taken.add(alias);
    return agentCommand(agent, names.get(agent.id) ?? agent.id, free ? alias : null);
  });
  commands.push({
    id: CONVERSATION_PICK,
    kind: 'source',
    ...BUILTIN_SOURCES[CONVERSATION_PICK],
  });
  return { commands, renamed };
}

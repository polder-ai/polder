/**
 * agentWithCapability / agentsWithCapability: the enabled agent of a feature by its declared
 * capability, never by id; none or several give null (fail closed) and one warning line.
 */

import type { AgentCapability, AgentSource } from '@polder-ai/shared-types';

import { agentsWithCapability, agentWithCapability } from './agent-registry';
import type { AgentConfig, PolderConfig } from './configuration';

function agent(id: AgentSource, port: number, capabilities: AgentCapability[]): AgentConfig {
  return {
    id,
    displayName: id,
    contract: '1.0',
    capabilities: ['search', ...capabilities],
    authTokenEnv: null,
    endpoint: `http://127.0.0.1:${port}`,
    timeoutMs: 1000,
    topK: 5,
  };
}

const AGENTS: PolderConfig['agents'] = {
  confluence: agent('confluence', 8888, ['media']),
  jira: agent('jira', 9999, ['media']),
  filesystem: agent('filesystem', 7777, ['media', 'index-status', 'projects']),
};

describe('agentsWithCapability()', () => {
  it('lists every enabled agent that declares the capability, in order', () => {
    expect(agentsWithCapability(AGENTS, 'media').map((a) => a.id)).toEqual([
      'confluence',
      'jira',
      'filesystem',
    ]);
    expect(agentsWithCapability(AGENTS, 'projects').map((a) => a.id)).toEqual(['filesystem']);
  });

  it('is empty without agents or without a match', () => {
    expect(agentsWithCapability({}, 'media')).toEqual([]);
    expect(agentsWithCapability(undefined, 'media')).toEqual([]);
    expect(agentsWithCapability(AGENTS, 'ephemeral')).toEqual([]);
  });
});

describe('agentWithCapability()', () => {
  it('returns the one agent that declares the capability, without a warning', () => {
    const warn = jest.fn();
    expect(agentWithCapability(AGENTS, 'index-status', warn)).toBe(AGENTS['filesystem']);
    expect(warn).not.toHaveBeenCalled();
  });

  it('picks by capability, not by id', () => {
    const agents: PolderConfig['agents'] = {
      jira: agent('jira', 9999, ['projects']),
      filesystem: agent('filesystem', 7777, ['media']),
    };
    expect(agentWithCapability(agents, 'projects')?.endpoint).toBe('http://127.0.0.1:9999');
  });

  it('returns null and names the cause when no agent declares it', () => {
    const warn = jest.fn();
    expect(agentWithCapability({ jira: AGENTS['jira'] }, 'projects', warn)).toBeNull();
    expect(warn).toHaveBeenCalledTimes(1);
    expect(String(warn.mock.calls[0]?.[0])).toContain('no enabled agent declares the projects');
  });

  it('returns null (fail closed) and names the agents when several declare it', () => {
    const warn = jest.fn();
    const agents: PolderConfig['agents'] = {
      jira: agent('jira', 9999, ['projects']),
      filesystem: AGENTS['filesystem'],
    };
    expect(agentWithCapability(agents, 'projects', warn)).toBeNull();
    expect(warn).toHaveBeenCalledTimes(1);
    const message = String(warn.mock.calls[0]?.[0]);
    expect(message).toContain(
      '2 enabled agents declare the projects capability (jira, filesystem)',
    );
    expect(message).not.toContain('127.0.0.1');
  });

  it('works without a warn callback', () => {
    expect(agentWithCapability({}, 'projects')).toBeNull();
    expect(agentWithCapability(AGENTS, 'media')).toBeNull();
  });
});

/**
 * projectsAuthFactory: the filesystem agent's projects credential from
 * POLDER_FILESYSTEM_PROJECTS_TOKEN, the variable taken out of the environment in every case (no
 * child process inherits it), and one warning about a missing or bad value that never shows it.
 *
 * projectsAgentFactory: the agent with the `projects` capability (ADR 0025), null when none or
 * several declare it, with one warning naming the cause while projects are on.
 */

import { inspect } from 'node:util';

import { Logger } from '@nestjs/common';
import type { AgentCapability, AgentSource } from '@polder-ai/shared-types';

import type { AgentConfig, PolderConfig } from '../config/configuration';

import { PROJECTS_TOKEN_ENV, projectsAgentFactory, projectsAuthFactory } from './projects.module';

const FAKE_TOKEN = 'fake-projects-token-for-tests';

describe('projectsAuthFactory', () => {
  let warn: jest.SpyInstance;

  beforeEach(() => {
    warn = jest.spyOn(Logger.prototype, 'warn').mockImplementation(() => undefined);
  });
  afterEach(() => warn.mockRestore());

  it('reads POLDER_FILESYSTEM_PROJECTS_TOKEN', () => {
    expect(PROJECTS_TOKEN_ENV).toBe('POLDER_FILESYSTEM_PROJECTS_TOKEN');
  });

  it('builds the bearer header and removes the variable', () => {
    const vars: NodeJS.ProcessEnv = { [PROJECTS_TOKEN_ENV]: FAKE_TOKEN, OTHER: 'kept' };
    const auth = projectsAuthFactory(vars);
    expect(auth?.header()).toBe(`Bearer ${FAKE_TOKEN}`);
    expect(vars).toEqual({ OTHER: 'kept' });
    expect(warn).not.toHaveBeenCalled();
  });

  it('never shows the token when the credential is inspected or serialized', () => {
    const auth = projectsAuthFactory({ [PROJECTS_TOKEN_ENV]: FAKE_TOKEN });
    expect(inspect(auth, { depth: 10, showHidden: true })).not.toContain(FAKE_TOKEN);
    expect(JSON.stringify(auth)).not.toContain(FAKE_TOKEN);
  });

  it.each([
    ['too short', 'short'],
    ['white space', 'fake token with spaces in it'],
    ['a header break', `${FAKE_TOKEN}\r\nX-Injected: 1`],
    ['too long', 'a'.repeat(513)],
  ])('rejects a malformed value (%s), warns once without it, and removes it', (_why, value) => {
    const vars: NodeJS.ProcessEnv = { [PROJECTS_TOKEN_ENV]: value };
    expect(projectsAuthFactory(vars)).toBeNull();
    expect(vars).toEqual({});
    expect(warn).toHaveBeenCalledTimes(1);
    expect(String(warn.mock.calls[0]?.[0])).toContain(PROJECTS_TOKEN_ENV);
    expect(String(warn.mock.calls[0]?.[0])).not.toContain(value);
  });

  it('warns once when the variable is not set, and not at all while projects are off', () => {
    expect(projectsAuthFactory({})).toBeNull();
    expect(warn).toHaveBeenCalledTimes(1);
    const vars: NodeJS.ProcessEnv = { [PROJECTS_TOKEN_ENV]: 'short' };
    expect(projectsAuthFactory(vars, false)).toBeNull();
    expect(vars).toEqual({});
    expect(warn).toHaveBeenCalledTimes(1);
  });
});

function agent(
  id: AgentSource,
  port: number,
  capabilities: AgentCapability[],
  authTokenEnv: string | null = capabilities.includes('projects') ? PROJECTS_TOKEN_ENV : null,
): AgentConfig {
  return {
    id,
    displayName: id,
    contract: '1.0',
    capabilities: ['search', ...capabilities],
    authTokenEnv,
    endpoint: `http://127.0.0.1:${port}`,
    timeoutMs: 1000,
    topK: 5,
  };
}

describe('projectsAgentFactory', () => {
  let warn: jest.SpyInstance;

  beforeEach(() => {
    warn = jest.spyOn(Logger.prototype, 'warn').mockImplementation(() => undefined);
  });
  afterEach(() => warn.mockRestore());

  it('picks the agent that declares projects, whatever its id', () => {
    const agents: PolderConfig['agents'] = {
      jira: agent('jira', 9999, ['projects', 'uploads', 'ephemeral']),
      filesystem: agent('filesystem', 7777, ['media']),
    };
    expect(projectsAgentFactory(agents)).toBe(agents['jira']);
    expect(warn).not.toHaveBeenCalled();
  });

  it('is null with one warning when no enabled agent declares projects', () => {
    expect(projectsAgentFactory({ jira: agent('jira', 9999, ['media']) })).toBeNull();
    expect(warn).toHaveBeenCalledTimes(1);
    expect(String(warn.mock.calls[0]?.[0])).toContain('no enabled agent declares the projects');
  });

  it('fails closed with one warning naming the agents when several declare projects', () => {
    const agents: PolderConfig['agents'] = {
      jira: agent('jira', 9999, ['projects']),
      filesystem: agent('filesystem', 7777, ['projects']),
    };
    expect(projectsAgentFactory(agents)).toBeNull();
    expect(warn).toHaveBeenCalledTimes(1);
    expect(String(warn.mock.calls[0]?.[0])).toContain('(jira, filesystem)');
  });

  it('is null with one warning when the manifest names another token variable', () => {
    const other = agent('jira', 9999, ['projects'], 'POLDER_WIKI_TOKEN');
    expect(projectsAgentFactory({ jira: other })).toBeNull();
    expect(warn).toHaveBeenCalledTimes(1);
    const message = String(warn.mock.calls[0]?.[0]);
    expect(message).toContain('POLDER_WIKI_TOKEN');
    expect(message).toContain(PROJECTS_TOKEN_ENV);
  });

  it('is null with one warning when the manifest names no token variable', () => {
    expect(projectsAgentFactory({ jira: agent('jira', 9999, ['projects'], null) })).toBeNull();
    expect(warn).toHaveBeenCalledTimes(1);
    expect(String(warn.mock.calls[0]?.[0])).toContain('no token variable');
  });

  it('does not warn about the token variable while projects are turned off', () => {
    const other = agent('jira', 9999, ['projects'], 'POLDER_WIKI_TOKEN');
    expect(projectsAgentFactory({ jira: other }, false)).toBeNull();
    expect(warn).not.toHaveBeenCalled();
  });

  it('does not warn while projects are turned off', () => {
    expect(projectsAgentFactory({}, false)).toBeNull();
    expect(warn).not.toHaveBeenCalled();
  });
});

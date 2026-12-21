/**
 * accessSettingsFrom (config → the access module's view).
 */

import { validateAccess } from '../config/configuration';
import type { PolderConfig } from '../config/configuration';

import { accessSettingsFrom } from './access.settings';

const agent = (id: string, displayName = id) => ({
  id,
  displayName,
  contract: '1.0',
  capabilities: ['search'],
  authTokenEnv: null,
  endpoint: 'http://127.0.0.1:1',
  timeoutMs: 1,
  topK: 1,
});

function slice(over: Partial<PolderConfig> = {}) {
  return {
    access: validateAccess({ enabled: true }),
    identity: {
      cookieName: 'uid',
      cookieMaxAgeMs: 1,
      requireHttps: false,
      keycloak: {
        enabled: true,
        requiredGroup: 'Polder_Users',
        adminGroup: 'Polder_Admins',
      } as PolderConfig['identity']['keycloak'],
    },
    agents: {
      confluence: agent('confluence', 'Confluence wiki'),
      jira: agent('jira', 'Jira issues'),
      filesystem: agent('filesystem', 'File shares'),
    },
    ...over,
  } as unknown as Parameters<typeof accessSettingsFrom>[0];
}

describe('accessSettingsFrom', () => {
  it('collects the access block, the groups and the agents', () => {
    expect(accessSettingsFrom(slice())).toEqual({
      access: expect.objectContaining({ enabled: true }),
      keycloakEnabled: true,
      requiredGroup: 'Polder_Users',
      adminGroup: 'Polder_Admins',
      agents: ['confluence', 'jira', 'filesystem'],
      agentInfo: [
        { id: 'confluence', displayName: 'Confluence wiki' },
        { id: 'jira', displayName: 'Jira issues' },
        { id: 'filesystem', displayName: 'File shares' },
      ],
    });
  });

  it('lists only enabled agents, the built-in ones first, then the others by id', () => {
    const settings = accessSettingsFrom(
      slice({
        agents: {
          wiki: agent('wiki', 'Team wiki'),
          filesystem: agent('filesystem'),
          archive: agent('archive', 'Archive'),
          confluence: agent('confluence'),
        } as PolderConfig['agents'],
      }),
    );
    expect(settings.agents).toEqual(['confluence', 'filesystem', 'archive', 'wiki']);
    expect(settings.agentInfo.map((a) => a.displayName)).toEqual([
      'confluence',
      'filesystem',
      'Archive',
      'Team wiki',
    ]);
  });

  it('Keycloak off: no groups; an unset adminGroup is null', () => {
    const off = accessSettingsFrom(
      slice({ identity: { cookieName: 'uid', cookieMaxAgeMs: 1, requireHttps: false } }),
    );
    expect(off).toMatchObject({ keycloakEnabled: false, requiredGroup: null, adminGroup: null });
  });
});

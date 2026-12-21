/**
 * The role write rules (contract UpsertAccessRoleRequest), one
 * rule per row, plus the notices after a save.
 */

import type { AccessExportRole, UpsertAccessRoleRequest } from '@polder-ai/shared-types';

import { AccessAdminException } from './access.errors';
import { checkRoleWrite, roleNotices } from './access-role.rules';
import type { AccessRoleInput, RoleRulesContext } from './access-role.rules';
import { customRole } from './access.test-utils';

function ctx(over: Partial<RoleRulesContext> = {}): RoleRulesContext {
  return {
    kind: 'custom',
    stored: null,
    others: [
      { kind: 'admin', groupName: null, label: 'Administrator' },
      { kind: 'default', groupName: null, label: 'Standard' },
      { kind: 'custom', groupName: 'Team_Accounting', label: 'Accounting' },
    ],
    agents: ['confluence', 'jira', 'filesystem'],
    roleGroupPrefixes: ['Polder_', 'Team_'],
    requiredGroup: 'Polder_Users',
    adminGroup: 'Polder_Admins',
    ...over,
  };
}

function refused(input: Partial<UpsertAccessRoleRequest>, c: RoleRulesContext = ctx()) {
  try {
    checkRoleWrite(customRole(input) as AccessRoleInput, c);
  } catch (err) {
    expect(err).toBeInstanceOf(AccessAdminException);
    return (err as AccessAdminException).body;
  }
  throw new Error('expected the write to be refused');
}

describe('checkRoleWrite', () => {
  it('accepts a valid custom role and trims the texts', () => {
    const out = checkRoleWrite(
      customRole({
        groupName: ' Team_Finance ',
        label: ' Finance ',
        description: ' x ',
        features: { localChat: true, documents: true },
      }),
      ctx(),
    );
    expect(out).toEqual({
      groupName: 'Team_Finance',
      label: 'Finance',
      description: 'x',
      enabled: true,
      sources: ['filesystem'],
      features: { localChat: true, documents: true },
    });
  });

  describe('grants of agents that are not enabled (any more)', () => {
    const stored: AccessExportRole = {
      kind: 'custom',
      groupName: 'Team_Finance',
      label: 'Finance',
      description: '',
      enabled: true,
      sources: ['filesystem', 'wiki'],
      features: { localChat: true, documents: false },
    };

    it('keeps one the stored role already holds, so an unrelated edit still saves', () => {
      const out = checkRoleWrite(
        customRole({ label: 'Finance team', sources: ['filesystem', 'wiki'] }),
        ctx({ stored }),
      );
      expect(out.sources).toEqual(['filesystem', 'wiki']);
    });

    it('cannot add one', () => {
      expect(refused({ sources: ['filesystem', 'archive'] }, ctx({ stored }))).toMatchObject({
        code: 'invalid',
        field: 'sources[1]',
      });
      expect(refused({ sources: ['filesystem', 'wiki'] })).toMatchObject({ field: 'sources[1]' });
    });

    it('does not count it as a source for local chat', () => {
      expect(
        refused(
          { sources: ['wiki'], features: { localChat: true, documents: false } },
          ctx({ stored }),
        ),
      ).toMatchObject({ code: 'invalid', field: 'sources' });
    });

    it('accepts an enabled agent that is not built in (ADR 0025 step 4b)', () => {
      const out = checkRoleWrite(
        customRole({ sources: ['wiki'] }),
        ctx({ agents: ['confluence', 'jira', 'filesystem', 'wiki'] }),
      );
      expect(out.sources).toEqual(['wiki']);
    });
  });

  it('keeps only the known keys', () => {
    const out = checkRoleWrite(
      { ...customRole(), features: { localChat: true, documents: false, extra: true } } as never,
      ctx(),
    );
    expect(out.features).toEqual({ localChat: true, documents: false });
    expect(Object.keys(out).sort()).toEqual(
      ['description', 'enabled', 'features', 'groupName', 'label', 'sources'].sort(),
    );
  });

  it.each<[string, Partial<UpsertAccessRoleRequest>, string, string]>([
    ['group missing', { groupName: null }, 'invalid', 'groupName'],
    ['group blank', { groupName: '   ' }, 'invalid', 'groupName'],
    ['group too long', { groupName: `Team_${'x'.repeat(63)}` }, 'invalid', 'groupName'],
    ['group bad characters', { groupName: 'Team_Finance/Leads' }, 'invalid', 'groupName'],
    ['group without a prefix', { groupName: 'Finance_Team' }, 'invalid', 'groupName'],
    ['group = requiredGroup', { groupName: 'polder_users' }, 'invalid', 'groupName'],
    ['group = adminGroup', { groupName: 'Polder_Admins' }, 'invalid', 'groupName'],
    ['group taken (case-insensitive)', { groupName: 'team_accounting' }, 'duplicate', 'groupName'],
    ['label blank', { label: '  ' }, 'invalid', 'label'],
    ['label too long', { label: 'x'.repeat(61) }, 'invalid', 'label'],
    ['label taken (case-insensitive)', { label: 'STANDARD' }, 'duplicate', 'label'],
    ['description too long', { description: 'x'.repeat(501) }, 'invalid', 'description'],
    ['enabled not boolean', { enabled: 'yes' as unknown as boolean }, 'invalid', 'enabled'],
    ["'all' on a custom role", { sources: 'all' }, 'invalid', 'sources'],
    ['unknown source', { sources: ['filesystem', 'sharepoint' as never] }, 'invalid', 'sources[1]'],
    ['duplicate source', { sources: ['jira', 'jira'] }, 'invalid', 'sources[1]'],
    ['localChat without sources', { sources: [] }, 'invalid', 'sources'],
    ['features missing', { features: null as never }, 'invalid', 'features'],
    [
      'a feature missing',
      { features: { localChat: true } as never },
      'invalid',
      'features.documents',
    ],
    [
      'a feature not boolean',
      { features: { localChat: 'on', documents: false } as never },
      'invalid',
      'features.localChat',
    ],
  ])('%s → %s %s', (_name, input, code, field) => {
    expect(refused(input)).toMatchObject({ code, field });
  });

  it('a role without localChat needs no source', () => {
    const out = checkRoleWrite(
      customRole({ sources: [], features: { localChat: false, documents: true } }),
      ctx(),
    );
    expect(out.sources).toEqual([]);
  });

  it('prefixes fields for an import', () => {
    expect(refused({ label: '' }, ctx({ fieldPrefix: 'roles[4].' }))).toMatchObject({
      field: 'roles[4].label',
    });
  });

  describe('system roles', () => {
    const admin: AccessExportRole = {
      kind: 'admin',
      groupName: null,
      label: 'Administrator',
      description: '',
      enabled: true,
      sources: 'all',
      features: { localChat: true, documents: true },
    };
    const adminCtx = ctx({ kind: 'admin', stored: admin });

    it('admin: writing it back unchanged is accepted', () => {
      expect(checkRoleWrite(admin, adminCtx)).toEqual({
        groupName: null,
        label: 'Administrator',
        description: '',
        enabled: true,
        sources: 'all',
        features: { localChat: true, documents: true },
      });
    });

    it.each<[string, Partial<AccessExportRole>, string]>([
      ['label', { label: 'Baas' }, 'label'],
      ['description', { description: 'x' }, 'description'],
      ['binding', { groupName: 'Team_X' }, 'groupName'],
      ['enabled', { enabled: false }, 'enabled'],
      ['sources', { sources: ['jira'] }, 'sources'],
      ['features', { features: { ...admin.features, documents: false } }, 'features'],
    ])('admin: changing the %s is immutable', (_n, change, field) => {
      expect(() => checkRoleWrite({ ...admin, ...change }, adminCtx)).toThrow(AccessAdminException);
      try {
        checkRoleWrite({ ...admin, ...change }, adminCtx);
      } catch (err) {
        expect((err as AccessAdminException).body).toMatchObject({ code: 'immutable', field });
      }
    });

    it('admin without a stored row: checked against the seed shape', () => {
      expect(() => checkRoleWrite(admin, ctx({ kind: 'admin' }))).not.toThrow();
      expect(() => checkRoleWrite({ ...admin, label: 'Baas' }, ctx({ kind: 'admin' }))).toThrow(
        AccessAdminException,
      );
    });

    it('default: binding and enabled are fixed, the rest is editable', () => {
      const defCtx = ctx({ kind: 'default' });
      const body = customRole({ groupName: null, label: 'Everyone' });
      expect(checkRoleWrite(body, defCtx)).toMatchObject({ groupName: null, label: 'Everyone' });
      expect(refused({ groupName: 'Team_X', label: 'Everyone' }, defCtx)).toMatchObject({
        code: 'immutable',
        field: 'groupName',
      });
      expect(refused({ groupName: null, label: 'Everyone', enabled: false }, defCtx)).toMatchObject(
        {
          code: 'immutable',
          field: 'enabled',
        },
      );
      expect(refused({ groupName: null, label: 'Everyone', sources: 'all' }, defCtx)).toMatchObject(
        {
          code: 'invalid',
          field: 'sources',
        },
      );
    });
  });
});

describe('roleNotices', () => {
  const after: AccessExportRole = { kind: 'custom', ...customRole() } as AccessExportRole;

  it('reports a new binding', () => {
    expect(roleNotices(null, after)).toEqual([{ code: 'relogin_required' }]);
    expect(roleNotices(null, after, 'Finance')).toEqual([
      { code: 'relogin_required', roleLabel: 'Finance' },
    ]);
  });

  it('reports a changed binding', () => {
    expect(roleNotices({ groupName: 'Team_Other' }, after)).toEqual([{ code: 'relogin_required' }]);
  });

  it('no relogin notice when only the case of the group changed', () => {
    expect(roleNotices({ groupName: 'team_finance' }, after, 'Finance')).toEqual([]);
  });

  it('no notice for a system role', () => {
    const def = { ...after, kind: 'default', groupName: null } as AccessExportRole;
    expect(roleNotices(null, def)).toEqual([]);
  });
});

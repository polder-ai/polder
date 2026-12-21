/**
 * Spec for the access pages' helpers: each blocking rule of the role form
 * (the same rules the API enforces), the save-notice texts, the diff
 * formatter behind the audit log and the import dry run, and the
 * export/import file helpers. Texts are asserted in English, the catalog
 * the specs run with; a Dutch run checks that the other language is wired.
 */

import { TestBed } from '@angular/core/testing';
import { TranslocoService } from '@jsverse/transloco';
import type {
  AccessAuditEntry,
  AccessExportRole,
  AccessPolicyData,
  AccessRole,
} from '@polder-ai/shared-types';

import {
  type RoleRuleContext,
  auditActionLabel,
  auditActor,
  auditLines,
  auditTarget,
  describeRole,
  descriptionError,
  diffRoles,
  downloadJson,
  exportFileName,
  formatAuditTime,
  groupNameError,
  importChangeLines,
  labelError,
  noticeText,
  parseImportText,
  policyDiff,
  prefixList,
  renderText,
  roleName,
  sourceOptionLabel,
  sourcesError,
} from './access-admin.util';
import type { I18nText } from '../../i18n/i18n-text';
import type { TranslateFn } from '../../services/access.util';

const CTX: RoleRuleContext = {
  status: {
    roleGroupPrefixes: ['grp-', 'team-'],
    requiredGroup: 'grp-polder',
    adminGroup: 'grp-polder-admins',
  },
  others: [
    { kind: 'admin', groupName: null, label: 'Administrator' },
    { kind: 'default', groupName: null, label: 'Standard' },
    { kind: 'custom', groupName: 'team-quality', label: 'Quality' },
  ],
};

const HSE: AccessExportRole = {
  kind: 'custom',
  groupName: 'team-finance',
  label: 'HSE-manager',
  description: '',
  enabled: true,
  sources: ['jira', 'filesystem'],
  features: { localChat: true, documents: false },
};

function role(over: Partial<AccessRole> = {}): AccessRole {
  return {
    id: 'r-hse',
    ...HSE,
    version: 1,
    createdAt: 0,
    updatedAt: 0,
    updatedBy: 'system',
    ...over,
  };
}

function entry(over: Partial<AccessAuditEntry>): AccessAuditEntry {
  return {
    id: 'a-1',
    createdAt: Date.UTC(2026, 8, 29, 12, 3, 12),
    actorSub: 'sub-1',
    actorName: 'alex',
    targetId: 'r-hse',
    targetLabel: 'HSE-manager',
    requestId: 'req-1',
    targetType: 'role',
    action: 'role.updated',
    before: role(),
    after: role(),
    ...over,
  } as AccessAuditEntry;
}

/** The translate function of the English test catalog. */
function translator(): TranslateFn {
  const transloco = TestBed.inject(TranslocoService);
  return (key, params) => transloco.translate(key, params);
}

describe('access-admin.util', () => {
  let tr: TranslateFn;
  /** An I18nText (or null) as the admin reads it. */
  const say = (text: I18nText | null): string | null => (text ? renderText(tr, text) : null);

  beforeEach(() => {
    tr = translator();
  });

  describe('the role form rules', () => {
    const group = (value: string): string | null => say(groupNameError(value, CTX));

    it('lets a valid group through, trimmed and in any case', () => {
      expect(group('team-finance')).toBeNull();
      expect(group('  GRP-fin team.1_a ')).toBeNull();
    });

    it('requires the group', () => {
      expect(group('   ')).toBe('Enter the Keycloak group.');
    });

    it('limits the group to 64 characters', () => {
      expect(group(`grp-${'x'.repeat(60)}`)).toBeNull();
      expect(group(`grp-${'x'.repeat(61)}`)).toBe('The Keycloak group is at most 64 characters.');
    });

    it('allows only letters, digits, space, _ . - and a letter or digit first', () => {
      const message =
        'The Keycloak group starts with a letter or digit and contains only letters, digits, spaces and _ . -';
      expect(group('team-fin/ops')).toBe(message);
      expect(group('_team-fin')).toBe(message);
      expect(group('team-fié')).toBe(message);
    });

    it('requires one of the configured prefixes, case-insensitively', () => {
      expect(group('other-fin')).toBe('The Keycloak group must start with grp- or team-.');
      expect(group('TEAM-fin')).toBeNull();
      expect(say(prefixList(['grp-', 'team-', 'x-']))).toBe('grp-, team- or x-');
      expect(say(prefixList(['team-']))).toBe('team-');
    });

    it('refuses the base group and the admin group', () => {
      expect(group('GRP-POLDER')).toBe(
        'grp-polder is the base group (Standard) and cannot get its own role.',
      );
      expect(group('grp-polder-admins')).toBe(
        'grp-polder-admins is the admin group (Administrator) and cannot get its own role.',
      );
    });

    it('refuses a group that another role already has, case-insensitively', () => {
      expect(group(' TEAM-QUALITY ')).toBe('Group team-quality already has a role.');
    });

    it('requires a unique label of at most 60 characters', () => {
      const label = (value: string): string | null => say(labelError(value, CTX));
      expect(label('HSE-manager')).toBeNull();
      expect(label('  ')).toBe('Give the role a label.');
      expect(label('x'.repeat(60))).toBeNull();
      expect(label('x'.repeat(61))).toBe('The label is at most 60 characters.');
      expect(label('quality')).toBe('A role with this label already exists.');
      // System roles count too.
      expect(label('Standard ')).toBe('A role with this label already exists.');
    });

    it('limits the description to 500 characters', () => {
      expect(say(descriptionError(''))).toBeNull();
      expect(say(descriptionError('x'.repeat(500)))).toBeNull();
      expect(say(descriptionError('x'.repeat(501)))).toBe(
        'The description is at most 500 characters.',
      );
    });

    it('needs a source for local chat, and only configured agents', () => {
      const agents = ['confluence', 'jira'] as const;
      const sources = (list: string[], localChat: boolean): string | null =>
        say(sourcesError(list, localChat, agents));
      expect(sources([], false)).toBeNull();
      expect(sources([], true)).toBe('Choose at least one source for local chat.');
      expect(sources(['jira'], true)).toBeNull();
      expect(sources(['jira', 'filesystem'], false)).toBe(
        'Files is no longer a configured source; untick it.',
      );
      // An agent that no longer exists at all keeps its raw name.
      expect(sources(['wiki'], false)).toBe('wiki is no longer a configured source; untick it.');
    });

    it('lets a grant the stored role holds stay while its agent is off, as the API does', () => {
      const agents = ['confluence', 'jira'] as const;
      const stored = ['jira', 'filesystem'];
      const sources = (list: string[], localChat: boolean): string | null =>
        say(sourcesError(list, localChat, agents, undefined, stored));
      expect(sources(['jira', 'filesystem'], true)).toBeNull();
      // It cannot be added: wiki is not in the stored role.
      expect(sources(['jira', 'wiki'], false)).toBe(
        'wiki is no longer a configured source; untick it.',
      );
      // A stale grant alone does not satisfy local chat.
      expect(sources(['filesystem'], true)).toBe('Choose at least one source for local chat.');
      expect(sources(['filesystem'], false)).toBeNull();
    });
  });

  describe('labels', () => {
    it('names the system roles by their kind and a custom role by its label', () => {
      expect(roleName(tr, { kind: 'admin', label: 'Anything the API stored' })).toBe(
        'Administrator',
      );
      expect(roleName(tr, { kind: 'default', label: 'Anything the API stored' })).toBe('Standard');
      expect(roleName(tr, { kind: 'custom', label: 'HSE-manager' })).toBe('HSE-manager');
    });

    it('shows the id next to the display name of an agent that is not built in', () => {
      const agents = [
        { id: 'filesystem', displayName: 'File shares' },
        { id: 'wiki', displayName: 'Files' },
      ];
      expect(sourceOptionLabel(tr, 'filesystem', agents)).toBe('Files');
      expect(sourceOptionLabel(tr, 'wiki', agents)).toBe('Files (wiki)');
      // An agent the registry no longer lists is its id already.
      expect(sourceOptionLabel(tr, 'archive', agents)).toBe('archive');
    });

    it('names the audit actions, and keeps the code of an unknown one', () => {
      expect(auditActionLabel(tr, 'role.updated')).toBe('Role updated');
      expect(auditActionLabel(tr, 'seed')).toBe('Initial setup');
      expect(auditActionLabel(tr, 'role.archived' as AccessAuditEntry['action'])).toBe(
        'role.archived',
      );
    });
  });

  describe('save notices', () => {
    it('says the notice, naming the role when an import sends one', () => {
      expect(say(noticeText({ code: 'relogin_required' }))).toBe(
        'Users who are signed in now get this role after signing in again (within 8 hours).',
      );
      expect(say(noticeText({ code: 'relogin_required', roleLabel: 'HSE-manager' }))).toBe(
        'HSE-manager: Users who are signed in now get this role after signing in again (within 8 hours).',
      );
    });
  });

  describe('diff formatter', () => {
    it('lists added and removed sources and switched features', () => {
      const after: AccessExportRole = {
        ...HSE,
        sources: ['filesystem', 'confluence'],
        features: { ...HSE.features, documents: true },
      };
      expect(diffRoles(HSE, after, tr)).toEqual([
        'Sources: + Confluence, − Jira',
        'Document analysis: off → on',
      ]);
    });

    it('covers every field, and nothing when nothing changed', () => {
      const after: AccessExportRole = {
        ...HSE,
        groupName: 'team-fin',
        label: 'HSE',
        description: 'Files only',
        enabled: false,
        features: { localChat: false, documents: true },
      };
      expect(diffRoles(HSE, after, tr)).toEqual([
        'Keycloak group: team-finance → team-fin',
        'Label: HSE-manager → HSE',
        'Description: (empty) → "Files only"',
        'Active: yes → no',
        'Local chat: on → off',
        'Document analysis: off → on',
      ]);
      expect(diffRoles(HSE, structuredClone(HSE), tr)).toEqual([]);
    });

    it("shows the admin role's 'all' sources and clips a long description", () => {
      const admin: AccessExportRole = { ...HSE, kind: 'admin', groupName: null, sources: 'all' };
      expect(diffRoles(admin, { ...admin, sources: ['jira'] }, tr)).toEqual([
        'Sources: all → Jira',
      ]);
      const long = 'x'.repeat(80);
      expect(diffRoles(HSE, { ...HSE, description: long }, tr)).toEqual([
        `Description: (empty) → "${'x'.repeat(59)}…"`,
      ]);
    });

    it('describes a whole role for a create, a seed or a delete', () => {
      expect(describeRole({ ...HSE, enabled: false, description: 'HSE' }, tr)).toEqual([
        'Keycloak group: team-finance',
        'Label: HSE-manager',
        'Description: "HSE"',
        'Active: no',
        'Sources: Jira, Files',
        'Features: Local chat',
      ]);
      expect(
        describeRole(
          {
            ...HSE,
            kind: 'default',
            groupName: null,
            sources: [],
            features: { localChat: false, documents: false },
          },
          tr,
        ),
      ).toEqual(['Label: HSE-manager', 'Sources: none', 'Features: none']);
    });

    it('names and orders agents beyond the built-in ones by the registry (ADR 0025)', () => {
      const agents = [
        { id: 'jira', displayName: 'Jira issues' },
        { id: 'filesystem', displayName: 'File shares' },
        { id: 'wiki', displayName: 'Team wiki' },
      ];
      expect(describeRole({ ...HSE, sources: ['wiki', 'old', 'jira'] }, tr, agents)).toContain(
        'Sources: Jira, Team wiki, old',
      );
      expect(diffRoles(HSE, { ...HSE, sources: ['jira', 'wiki'] }, tr, agents)).toEqual([
        'Sources: + Team wiki, − Files',
      ]);
      // Without the registry an agent the app has no text for keeps its id.
      expect(describeRole({ ...HSE, sources: ['wiki'] }, tr)).toContain('Sources: wiki');
    });

    it('turns each kind of audit row into lines', () => {
      expect(auditLines(entry({ before: role(), after: role({ label: 'HSE' }) }), tr)).toEqual([
        'Label: HSE-manager → HSE',
      ]);
      expect(auditLines(entry({ before: role(), after: role({ version: 2 }) }), tr)).toEqual([
        'No change in content.',
      ]);
      expect(
        auditLines(entry({ action: 'role.created', before: null, after: role() }), tr)[0],
      ).toBe('Keycloak group: team-finance');
      expect(
        auditLines(entry({ action: 'role.deleted', before: role(), after: null }), tr)[1],
      ).toBe('Label: HSE-manager');
    });

    it('diffs a whole policy for an applied import', () => {
      const before: AccessPolicyData = {
        roles: [HSE, { ...HSE, groupName: 'team-old', label: 'Old' }],
      };
      const after: AccessPolicyData = {
        // Custom roles match on their group, case-insensitively.
        roles: [
          { ...HSE, groupName: 'Team-Finance', sources: ['filesystem'] },
          { ...HSE, groupName: 'team-new', label: 'New' },
        ],
      };
      expect(policyDiff(before, after, tr)).toEqual([
        'Role "HSE-manager": Keycloak group: team-finance → Team-Finance',
        'Role "HSE-manager": Sources: − Jira',
        'Role "New" added',
        'Role "Old" removed',
      ]);
      expect(policyDiff(before, structuredClone(before), tr)).toEqual(['No change in content.']);
      const imported = entry({
        targetType: 'import',
        action: 'import.applied',
        before,
        after,
      } as Partial<AccessAuditEntry>);
      expect(auditLines(imported, tr)).toEqual(policyDiff(before, after, tr));
    });

    it('names the system roles in a policy diff by their kind', () => {
      const admin: AccessExportRole = { ...HSE, kind: 'admin', groupName: null, label: 'Whatever' };
      expect(policyDiff({ roles: [] }, { roles: [admin] }, tr)).toEqual([
        'Role "Administrator" added',
      ]);
    });

    it('gives the lines of an import dry-run change', () => {
      const after = { ...HSE, enabled: false };
      expect(
        importChangeLines(
          { change: 'update', kind: 'custom', label: 'HSE-manager', before: HSE, after },
          tr,
        ),
      ).toEqual(['Active: yes → no']);
      expect(
        importChangeLines(
          { change: 'create', kind: 'custom', label: 'HSE-manager', before: null, after: HSE },
          tr,
        )[0],
      ).toBe('Keycloak group: team-finance');
      expect(
        importChangeLines(
          { change: 'delete', kind: 'custom', label: 'HSE-manager', before: HSE, after: null },
          tr,
        )[1],
      ).toBe('Label: HSE-manager');
    });
  });

  describe('audit rows', () => {
    it('names the actor and the target', () => {
      expect(auditActor({ actorName: 'alex', actorSub: 'sub-1' }, tr)).toBe('alex');
      expect(auditActor({ actorName: '', actorSub: 'system' }, tr)).toBe('system');
      expect(auditActor({ actorName: '', actorSub: 'sub-2' }, tr)).toBe('sub-2');
      expect(auditTarget(entry({}), tr)).toBe('HSE-manager');
      expect(
        auditTarget(
          entry({
            targetType: 'import',
            targetLabel: '',
            targetId: '',
          } as Partial<AccessAuditEntry>),
          tr,
        ),
      ).toBe('Whole policy');
    });

    it('formats a moment in the given zone', () => {
      const ms = Date.UTC(2026, 8, 29, 12, 3, 12);
      expect(formatAuditTime(ms, 'Europe/Amsterdam')).toBe('29-09-2026 14:03:12');
      expect(formatAuditTime(ms, 'UTC')).toBe('29-09-2026 12:03:12');
      // An unknown zone falls back to the browser's instead of failing.
      expect(formatAuditTime(ms, 'Nowhere/Nothing')).toMatch(/^29-09-2026 \d\d:03:12$/);
    });
  });

  describe('export and import files', () => {
    it('names the export after its date', () => {
      expect(exportFileName('2026-09-29T10:00:00.000Z')).toBe('polder-roles-2026-09-29.json');
      expect(exportFileName('nonsense')).toBe('polder-roles.json');
    });

    it('downloads JSON through a temporary link', () => {
      const realCreate = URL.createObjectURL;
      const realRevoke = URL.revokeObjectURL;
      const realClick = HTMLAnchorElement.prototype.click;
      const blobs: Blob[] = [];
      const clicked: { download: string; href: string; attached: boolean }[] = [];
      URL.createObjectURL = (blob: Blob) => {
        blobs.push(blob);
        return 'blob:test-1';
      };
      URL.revokeObjectURL = () => undefined;
      HTMLAnchorElement.prototype.click = function (this: HTMLAnchorElement) {
        clicked.push({ download: this.download, href: this.href, attached: this.isConnected });
      };
      try {
        downloadJson('x.json', { a: 1 });
      } finally {
        URL.createObjectURL = realCreate;
        URL.revokeObjectURL = realRevoke;
        HTMLAnchorElement.prototype.click = realClick;
      }
      expect(clicked).toEqual([{ download: 'x.json', href: 'blob:test-1', attached: true }]);
      expect(blobs[0]?.type).toBe('application/json');
      expect(document.querySelector('a[download]')).toBeNull();
    });

    it('accepts a JSON object and refuses the rest', () => {
      expect(parseImportText('{"schemaVersion":1,"roles":[]}')).toEqual({
        data: { schemaVersion: 1, roles: [] },
      });
      const refusal = (text: string): string | null => {
        const parsed = parseImportText(text);
        return 'error' in parsed ? say(parsed.error) : null;
      };
      expect(refusal('{nope')).toBe('This file is not valid JSON.');
      expect(refusal('[1]')).toBe('This file is not a roles export.');
      expect(refusal('null')).toBe('This file is not a roles export.');
      const big = JSON.stringify({ roles: [], padding: 'x'.repeat(262_144) });
      expect(refusal(big)).toBe('The import file is too large (at most 256 KB).');
    });
  });
});

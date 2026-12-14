/**
 * Behaviour spec for `AccessRolesPageComponent` (Administration → Roles).
 *
 * Drives the page only through its DOM — clicks, `input`/`change` events and
 * file choices — against a plain stub of `AdminAccessService`, and checks
 * what the admin sees plus what goes over the wire (in JSON form, as
 * `fetch()` would send it). Covers every blocking rule of the form, the
 * locked system roles, the 409 conflict banner, export and the import dry
 * run, "View effect", and the phone layout. Runs zoneless. Texts are asserted
 * in English, the catalog the specs run with.
 */

import { provideZonelessChangeDetection } from '@angular/core';
import { ComponentFixture, TestBed } from '@angular/core/testing';
import { TranslocoService } from '@jsverse/transloco';
import { firstValueFrom } from 'rxjs';
import type {
  AccessExport,
  AccessImportResult,
  AccessPreviewResponse,
  AccessRole,
  AccessRoleSaveResponse,
  AccessStatusResponse,
} from '@polder-ai/shared-types';

import { TRANSLATIONS } from '../../../testing/i18n-testing';
import { AGENT_REGISTRY } from '../../services/access.util';
import { AdminAccessError, AdminAccessService } from '../../services/admin-access.service';
import { AccessRolesPageComponent } from './access-roles.component';

// ----------------------------------------------------------------- fixtures

const STATUS: AccessStatusResponse = {
  enabled: true,
  admission: 'requiredGroupOrRole',
  roleGroupPrefixes: ['grp-', 'team-'],
  agents: ['confluence', 'jira', 'filesystem'],
  requiredGroup: 'grp-polder',
  adminGroup: 'grp-polder-admins',
  sessionsNotBefore: null,
  policyVersion: 3,
};

const ALL_ON = { localChat: true, documents: true } as const;

function roleOf(over: Partial<AccessRole> & Pick<AccessRole, 'id' | 'kind' | 'label'>): AccessRole {
  return {
    groupName: null,
    description: '',
    enabled: true,
    sources: [],
    features: { localChat: false, documents: false },
    version: 1,
    createdAt: 0,
    updatedAt: 0,
    updatedBy: 'system',
    ...over,
  };
}

const ADMIN = roleOf({
  id: 'r-admin',
  kind: 'admin',
  label: 'Administrator',
  sources: 'all',
  features: ALL_ON,
});
const DEFAULT = roleOf({
  id: 'r-default',
  kind: 'default',
  label: 'Standard',
  description: 'Everyone',
  sources: ['confluence', 'jira', 'filesystem'],
  features: ALL_ON,
  version: 2,
});
const HSE = roleOf({
  id: 'r-hse',
  kind: 'custom',
  groupName: 'team-finance',
  label: 'HSE-manager',
  sources: ['filesystem'],
  features: { localChat: true, documents: false },
  version: 4,
});
const QUALITY = roleOf({
  id: 'r-kw',
  kind: 'custom',
  groupName: 'team-quality',
  label: 'Quality',
  enabled: false,
  sources: ['confluence', 'jira'],
  features: ALL_ON,
});

const PREVIEW: AccessPreviewResponse = {
  admitted: true,
  admittedVia: 'role',
  access: {
    basis: 'role',
    roles: [{ id: 'r-hse', label: 'HSE-manager' }],
    sources: ['filesystem'],
    features: { localChat: true, documents: false },
    unavailable: [],
  },
  provenance: {
    sources: [{ source: 'filesystem', grantedBy: [{ id: 'r-hse', label: 'HSE-manager' }] }],
    features: [{ feature: 'localChat', grantedBy: [{ id: 'r-hse', label: 'HSE-manager' }] }],
    ignored: [],
  },
  unmatchedGroups: [],
};

const EXPORT: AccessExport = {
  schemaVersion: 1,
  exportedAt: '2026-09-29T10:00:00.000Z',
  roles: [],
};

/** What `fetch()` would put on the wire for a value. */
function wire<T>(value: T): T {
  return JSON.parse(JSON.stringify(value)) as T;
}

// -------------------------------------------------------------------- stub

interface Call {
  method: string;
  args: unknown[];
}

type RolesApi = Pick<
  AdminAccessService,
  | 'status'
  | 'listRoles'
  | 'getRole'
  | 'createRole'
  | 'updateRole'
  | 'deleteRole'
  | 'preview'
  | 'exportPolicy'
  | 'importPolicy'
>;

function saved(role: AccessRole): AccessRoleSaveResponse {
  return { role, notices: [] };
}

function createApi(overrides: Partial<RolesApi> = {}): { api: RolesApi; calls: Call[] } {
  const impl: RolesApi = {
    status: async () => wire(STATUS),
    // Deliberately unsorted: the page puts system roles first, then by label.
    listRoles: async () => wire([QUALITY, DEFAULT, HSE, ADMIN]),
    getRole: async (id) => wire([ADMIN, DEFAULT, HSE, QUALITY].find((r) => r.id === id)!),
    createRole: async (body) =>
      saved({
        ...roleOf({ id: 'r-new', kind: 'custom', label: body.label }),
        ...wire(body),
        version: 1,
      } as AccessRole),
    updateRole: async (id, body) => {
      const stored = [ADMIN, DEFAULT, HSE, QUALITY].find((r) => r.id === id)!;
      return saved({
        ...wire(stored),
        ...wire(body),
        version: (body.version ?? 0) + 1,
      } as AccessRole);
    },
    deleteRole: async () => undefined,
    preview: async () => wire(PREVIEW),
    exportPolicy: async () => wire(EXPORT),
    importPolicy: async (body) => ({
      dryRun: body.dryRun,
      roles: [],
      unchangedRoles: 4,
      notices: [],
      auditId: body.dryRun ? null : 'a-1',
    }),
    ...overrides,
  };
  const calls: Call[] = [];
  const api = {} as Record<string, unknown>;
  for (const [method, fn] of Object.entries(impl)) {
    api[method] = (...args: unknown[]) => {
      calls.push({ method, args: wire(args) });
      return (fn as (...a: unknown[]) => unknown)(...args);
    };
  }
  return { api: api as unknown as RolesApi, calls };
}

function callsTo(calls: Call[], method: string): unknown[][] {
  return calls.filter((c) => c.method === method).map((c) => c.args);
}

// --------------------------------------------------------------------- DOM

function all<T extends Element = HTMLElement>(root: ParentNode, selector: string): T[] {
  return Array.from(root.querySelectorAll<T>(selector));
}

function text(el: Element | null | undefined): string {
  return (el?.textContent ?? '').replace(/\s+/g, ' ').trim();
}

function byText<T extends HTMLElement = HTMLButtonElement>(
  root: ParentNode,
  selector: string,
  label: string,
): T {
  const el = all<T>(root, selector).find((e) => text(e) === label);
  if (!el) throw new Error(`no ${selector} with text "${label}"`);
  return el;
}

/** The control of the `.field` row labelled `label`. */
function field<T extends HTMLElement = HTMLInputElement>(root: ParentNode, label: string): T {
  const row = all(root, '.field').find((f) => text(f.querySelector(':scope > span')) === label);
  const control = row?.querySelector<T>('input, select, textarea');
  if (!control) throw new Error(`no field "${label}"`);
  return control;
}

function fieldRow(root: ParentNode, label: string): HTMLElement {
  const row = all(root, '.field').find((f) => text(f.querySelector(':scope > span')) === label);
  if (!row) throw new Error(`no field row "${label}"`);
  return row;
}

/** The `<fieldset>` whose legend reads `legend`, or null. */
function block(root: ParentNode, legend: string): HTMLElement | null {
  return (
    all(root, 'fieldset').find((f) => text(f.querySelector(':scope > legend')) === legend) ?? null
  );
}

/** The checkbox of the `.check` label that starts with `label`. */
function checkbox(root: ParentNode, label: string): HTMLInputElement {
  const row = all(root, '.check').find((c) => text(c).startsWith(label));
  const input = row?.querySelector<HTMLInputElement>('input[type="checkbox"]');
  if (!input) throw new Error(`no checkbox "${label}"`);
  return input;
}

function type(el: HTMLInputElement | HTMLTextAreaElement, value: string): void {
  el.value = value;
  el.dispatchEvent(new Event('input'));
}

async function settle(fixture: ComponentFixture<unknown>): Promise<void> {
  for (let i = 0; i < 5; i++) {
    await new Promise<void>((resolve) => setTimeout(resolve));
    fixture.detectChanges();
  }
}

/**
 * Controls without an accessible name (text, aria-label, aria-labelledby, a
 * <label> or a title) — the a11y-smoke rule, for this page's own states.
 */
function unnamedControls(root: HTMLElement): string[] {
  return Array.from(
    root.querySelectorAll<HTMLElement>('button, a[href], input, select, textarea, [role="button"]'),
  )
    .filter((el) => {
      const labelledBy = (el.getAttribute('aria-labelledby') ?? '')
        .split(/\s+/)
        .filter(Boolean)
        .map((id) => document.getElementById(id)?.textContent ?? '')
        .join(' ');
      const labels = Array.from((el as HTMLInputElement).labels ?? [])
        .map((l) => l.textContent ?? '')
        .join(' ');
      const own =
        el instanceof HTMLInputElement || el instanceof HTMLTextAreaElement
          ? ''
          : (el.textContent ?? '');
      return ![el.getAttribute('aria-label'), labelledBy, labels, own, el.getAttribute('title')]
        .join(' ')
        .trim();
    })
    .map((el) => el.outerHTML.slice(0, 120));
}

/** A text of the Dutch catalog, to check that a language switch reaches the page. */
function dutch(key: string): string {
  const value = key
    .split('.')
    .reduce<unknown>((node, part) => (node as Record<string, unknown>)[part], TRANSLATIONS.nl);
  return value as string;
}

// ------------------------------------------------------------------- setup

interface Page {
  fixture: ComponentFixture<AccessRolesPageComponent>;
  el: HTMLElement;
  calls: Call[];
  click: (target: HTMLElement) => Promise<void>;
  settle: () => Promise<void>;
  saveButton: () => HTMLButtonElement;
  blocked: () => string;
  banner: (kind: 'error' | 'info' | 'warn') => string;
  openRole: (label: string) => Promise<void>;
  /** Types into a field and lets the page render. */
  typeInto: (el: HTMLInputElement | HTMLTextAreaElement, value: string) => Promise<void>;
  /** Clicks a checkbox and lets the page render. */
  tick: (el: HTMLInputElement) => Promise<void>;
}

async function setup(overrides: Partial<RolesApi> = {}): Promise<Page> {
  const { api, calls } = createApi(overrides);
  TestBed.configureTestingModule({
    imports: [AccessRolesPageComponent],
    providers: [provideZonelessChangeDetection(), { provide: AdminAccessService, useValue: api }],
  });
  const fixture = TestBed.createComponent(AccessRolesPageComponent);
  const el = fixture.nativeElement as HTMLElement;
  const page: Page = {
    fixture,
    el,
    calls,
    click: async (target) => {
      target.click();
      await settle(fixture);
    },
    settle: () => settle(fixture),
    saveButton: () => byText(el, '.form-actions button', 'Save'),
    blocked: () => text(el.querySelector('[data-testid="save-blocked"]')),
    banner: (kind) => text(el.querySelector(`.banner-${kind}`)),
    openRole: async (label) => {
      await page.click(byText(el, '.list .row .row-name', label));
    },
    typeInto: async (input, value) => {
      type(input, value);
      await settle(fixture);
    },
    tick: async (input) => {
      input.click();
      await settle(fixture);
    },
  };
  fixture.detectChanges();
  await settle(fixture);
  return page;
}

// ------------------------------------------------------------------- specs

describe('AccessRolesPageComponent', () => {
  describe('role list', () => {
    it('shows the system roles first, then the custom roles by label, with group and badges', async () => {
      const { el } = await setup();
      const rows = all(el, '.list .row');
      expect(rows.map((r) => text(r.querySelector('.row-name')))).toEqual([
        'Administrator',
        'Standard',
        'HSE-manager',
        'Quality',
      ]);
      // The Administrator is locked; its group comes from config.
      expect(rows[0]!.querySelector('.row-name .lock')?.getAttribute('aria-label')).toBe('locked');
      expect(rows.slice(1).some((r) => r.querySelector('.lock'))).toBe(false);
      expect(rows.map((r) => text(r.querySelector('.row-group, .row-meta')))).toEqual([
        'grp-polder-admins',
        'members of grp-polder without another role',
        'team-finance',
        'team-quality',
      ]);
      expect(rows.map((r) => all(r, '.badge').map(text))).toEqual([
        ['All sources', 'Documents'],
        ['3 sources', 'Documents'],
        ['1 source'],
        ['2 sources', 'Documents', 'Inactive'],
      ]);
      expect(text(el.querySelector('.detail'))).toBe(
        'Select a role on the left, or create a new one.',
      );
      expect(el.querySelector('[data-testid="access-disabled"]')).toBeNull();
    });

    it('says the roles are not enforced yet while access.enabled is false', async () => {
      const page = await setup({ status: async () => wire({ ...STATUS, enabled: false }) });
      expect(text(page.el.querySelector('[data-testid="access-disabled"]'))).toBe(
        'Roles are set up but not active yet. Set access.enabled: true in polder.yaml and restart the API.',
      );
    });

    it('shows a failed list in the error banner', async () => {
      const page = await setup({
        listRoles: () => Promise.reject(new AdminAccessError(502, 'API unreachable')),
      });
      expect(page.banner('error')).toBe('API unreachable');
      expect(all(page.el, '.list .row')).toEqual([]);
    });
  });

  describe('language', () => {
    it('follows a language switch: labels, system role names, messages and rule texts', async () => {
      const page = await setup();
      await page.openRole('HSE-manager');
      await page.typeInto(field(page.el, 'Keycloak group'), 'other-fin');
      expect(page.blocked()).toBe('The Keycloak group must start with grp- or team-.');
      await page.typeInto(field(page.el, 'Keycloak group'), 'team-finance');
      await page.click(page.saveButton());
      expect(page.banner('info')).toBe('Changes saved.');

      const transloco = TestBed.inject(TranslocoService);
      await firstValueFrom(transloco.load('nl'));
      transloco.setActiveLang('nl');
      await page.settle();

      expect(text(page.el.querySelector('h1'))).toBe(dutch('admin.roles.title'));
      expect(page.banner('info')).toBe(dutch('admin.roles.message.saved'));
      expect(all(page.el, '.list .row .row-name').map(text)).toEqual([
        dutch('admin.roleKind.admin'),
        dutch('admin.roleKind.default'),
        'HSE-manager',
        'Quality',
      ]);
      // A rule text re-renders too.
      await page.typeInto(field(page.el, dutch('admin.roles.form.group')), 'other-fin');
      const prefixes = dutch('admin.rules.prefixOr')
        .replace('{{ head }}', 'grp-')
        .replace('{{ last }}', 'team-');
      expect(page.blocked()).toBe(
        dutch('admin.rules.groupPrefix').replace('{{ prefixes }}', prefixes),
      );
    });
  });

  describe('the form rules', () => {
    it('blocks saving a new role until every rule holds, naming the first broken rule', async () => {
      const page = await setup();
      const { el } = page;
      await page.click(byText(el, '.page-head button', '+ New role'));
      expect(text(el.querySelector('.form-head h2'))).toBe('New role');
      expect(page.saveButton().disabled).toBe(true);

      const steps: [string, string][] = [
        ['', 'Enter the Keycloak group.'],
        [
          'team-fin/ops',
          'The Keycloak group starts with a letter or digit and contains only letters, digits, spaces and _ . -',
        ],
        [`F_${'x'.repeat(63)}`, 'The Keycloak group is at most 64 characters.'],
        ['other-purchasing', 'The Keycloak group must start with grp- or team-.'],
        ['GRP-POLDER', 'grp-polder is the base group (Standard) and cannot get its own role.'],
        [
          'grp-polder-admins',
          'grp-polder-admins is the admin group (Administrator) and cannot get its own role.',
        ],
        ['TEAM-QUALITY', 'Group team-quality already has a role.'],
      ];
      const group = field(el, 'Keycloak group');
      for (const [value, message] of steps) {
        await page.typeInto(group, value);
        expect(page.blocked()).toBe(message);
        expect(page.saveButton().title).toBe(message);
        expect(page.saveButton().disabled).toBe(true);
      }
      await page.typeInto(group, ' team-purchasing ');
      expect(page.blocked()).toBe('Give the role a label.');

      const label = field(el, 'Label');
      await page.typeInto(label, 'x'.repeat(61));
      expect(page.blocked()).toBe('The label is at most 60 characters.');
      await page.typeInto(label, 'QUALITY');
      expect(page.blocked()).toBe('A role with this label already exists.');
      await page.typeInto(label, 'Purchasing');

      const description = field<HTMLTextAreaElement>(el, 'Description');
      await page.typeInto(description, 'x'.repeat(501));
      expect(page.blocked()).toBe('The description is at most 500 characters.');
      await page.typeInto(description, 'Purchasing and contracts');

      // Local chat is on for a new role: it needs a source.
      expect(page.blocked()).toBe('Choose at least one source for local chat.');
      await page.tick(checkbox(el, 'Files'));
      expect(page.blocked()).toBe('');
      expect(page.saveButton().disabled).toBe(false);

      await page.click(page.saveButton());
      expect(callsTo(page.calls, 'createRole')).toEqual([
        [
          {
            groupName: 'team-purchasing',
            label: 'Purchasing',
            description: 'Purchasing and contracts',
            enabled: true,
            sources: ['filesystem'],
            features: { localChat: true, documents: false },
          },
        ],
      ]);
      expect(page.banner('info')).toBe('Role "Purchasing" created.');
      expect(text(el.querySelector('.form-head h2'))).toBe('Purchasing');
      expect(callsTo(page.calls, 'listRoles').length).toBe(2);
    });

    it('lets a role without local chat have no sources', async () => {
      const page = await setup();
      await page.openRole('HSE-manager');
      await page.tick(checkbox(page.el, 'Files'));
      expect(page.blocked()).toBe('Choose at least one source for local chat.');
      await page.tick(checkbox(page.el, 'Local chat'));
      expect(page.blocked()).toBe('');
    });

    it('marks an agent that is no longer configured and lets the stored grant stay, as the API does', async () => {
      const page = await setup({
        status: async () => wire({ ...STATUS, agents: ['confluence', 'jira'] }),
      });
      await page.openRole('Standard');
      const files = all(page.el, '.check').find((c) => text(c).startsWith('Files'))!;
      expect(text(files)).toBe('Files (not configured)');
      expect(page.blocked()).toBe('');
      // Unticked and ticked again: still the grant the stored role holds.
      await page.tick(files.querySelector('input')!);
      await page.tick(files.querySelector('input')!);
      expect(page.blocked()).toBe('');
    });

    it('needs a configured source for local chat: a stale grant does not count', async () => {
      const page = await setup({
        status: async () => wire({ ...STATUS, agents: ['confluence', 'jira'] }),
      });
      await page.openRole('Standard');
      await page.tick(checkbox(page.el, 'Confluence'));
      await page.tick(checkbox(page.el, 'Jira'));
      expect(page.blocked()).toBe('Choose at least one source for local chat.');
    });
  });

  describe('saving', () => {
    it('sends the whole role with the version it started from, and shows the notices', async () => {
      const page = await setup({
        updateRole: async (id, body) => ({
          role: { ...wire(HSE), ...wire(body), version: 5 } as AccessRole,
          notices: [{ code: 'relogin_required' }],
        }),
      });
      await page.openRole('HSE-manager');
      await page.tick(checkbox(page.el, 'Jira'));
      await page.tick(checkbox(page.el, 'Document analysis'));
      await page.click(page.saveButton());

      expect(callsTo(page.calls, 'updateRole')).toEqual([
        [
          'r-hse',
          {
            groupName: 'team-finance',
            label: 'HSE-manager',
            description: '',
            enabled: true,
            sources: ['jira', 'filesystem'],
            features: { localChat: true, documents: true },
            version: 4,
          },
        ],
      ]);
      expect(page.banner('info')).toBe('Changes saved.');
      expect(all(page.el, '[data-testid="save-notices"] li').map(text)).toEqual([
        'Users who are signed in now get this role after signing in again (within 8 hours).',
      ]);

      // The next save starts from the version the API returned.
      await page.tick(checkbox(page.el, 'Confluence'));
      await page.click(page.saveButton());
      expect((callsTo(page.calls, 'updateRole')[1]![1] as { version: number }).version).toBe(5);
      // Opening another role drops the notices of this one.
      await page.openRole('Quality');
      expect(page.el.querySelector('[data-testid="save-notices"]')).toBeNull();
    });

    it('offers and sends an agent beyond the built-in ones, named from the registry', async () => {
      const page = await setup({
        status: async () =>
          wire({ ...STATUS, agents: ['confluence', 'jira', 'filesystem', 'wiki'] }),
      });
      TestBed.inject(AGENT_REGISTRY).set([
        { id: 'confluence', displayName: 'Confluence wiki' },
        { id: 'jira', displayName: 'Jira issues' },
        { id: 'filesystem', displayName: 'File shares' },
        { id: 'wiki', displayName: 'Team wiki' },
      ]);
      await page.openRole('HSE-manager');
      // Built-in agents keep the app's own names; the fourth one has its manifest name and its id.
      expect(all(page.el, '.check').map(text).slice(0, 4)).toEqual([
        'Confluence',
        'Jira',
        'Files',
        'Team wiki (wiki)',
      ]);
      await page.tick(checkbox(page.el, 'Team wiki (wiki)'));
      await page.click(page.saveButton());
      const [, body] = callsTo(page.calls, 'updateRole')[0] as [string, { sources: string[] }];
      expect(body.sources).toEqual(['filesystem', 'wiki']);
    });

    it('switches a custom role on with Active', async () => {
      const page = await setup();
      await page.openRole('Quality');
      await page.click(byText(page.el, '.seg[aria-label="Active"] button', 'On'));
      await page.click(page.saveButton());
      const [, body] = callsTo(page.calls, 'updateRole')[0] as [string, { enabled: boolean }];
      expect(body.enabled).toBe(true);
    });

    it('keeps the form and shows a refused save in the error banner', async () => {
      const page = await setup({
        updateRole: () =>
          Promise.reject(
            new AdminAccessError(
              409,
              'A role with this label already exists.',
              'duplicate',
              'label',
            ),
          ),
      });
      await page.openRole('HSE-manager');
      await page.typeInto(field(page.el, 'Label'), 'HSE new');
      await page.click(page.saveButton());
      expect(page.banner('error')).toBe('A role with this label already exists.');
      expect(page.el.querySelector('[data-testid="version-conflict"]')).toBeNull();
      expect(field(page.el, 'Label').value).toBe('HSE new');
    });

    it('puts a role back as stored with Cancel, and closes a new one', async () => {
      const page = await setup();
      await page.openRole('HSE-manager');
      await page.typeInto(field(page.el, 'Label'), 'Something else');
      await page.click(byText(page.el, '.form-actions button', 'Cancel'));
      expect(field(page.el, 'Label').value).toBe('HSE-manager');
      await page.click(byText(page.el, '.page-head button', '+ New role'));
      await page.click(byText(page.el, '.form-actions button', 'Cancel'));
      expect(page.el.querySelector('.form-head')).toBeNull();
    });
  });

  describe('version conflict (409)', () => {
    it('shows the conflict banner and reloads the role on request', async () => {
      const fresh: AccessRole = { ...HSE, label: 'HSE (by colleague)', version: 5 };
      let getRole = 0;
      const page = await setup({
        updateRole: () =>
          Promise.reject(new AdminAccessError(409, 'Version outdated', 'version_conflict')),
        getRole: async () => {
          getRole++;
          return wire(fresh);
        },
      });
      await page.openRole('HSE-manager');
      await page.typeInto(field(page.el, 'Label'), 'My change');
      await page.click(page.saveButton());

      const banner = page.el.querySelector('[data-testid="version-conflict"]');
      expect(text(banner?.querySelector('span'))).toBe(
        'Someone else changed this role in the meantime. Reload the role.',
      );
      expect(all(banner!, 'button').map(text)).toEqual(['Reload role']);
      expect(banner?.getAttribute('role')).toBe('alert');
      expect(page.el.querySelector('.banner-error:not(.banner-conflict)')).toBeNull();
      // The edit is still there until the admin reloads.
      expect(field(page.el, 'Label').value).toBe('My change');

      await page.click(byText(page.el, '[data-testid="version-conflict"] button', 'Reload role'));
      expect(getRole).toBe(1);
      expect(page.el.querySelector('[data-testid="version-conflict"]')).toBeNull();
      expect(field(page.el, 'Label').value).toBe('HSE (by colleague)');
      expect(page.banner('info')).toBe(
        'The latest version has been loaded. Reapply your change if needed.',
      );
    });

    it('closes the form when the role was deleted meanwhile', async () => {
      const page = await setup({
        updateRole: () =>
          Promise.reject(new AdminAccessError(409, 'Version outdated', 'version_conflict')),
        getRole: () => Promise.reject(new AdminAccessError(404, 'Unknown role', 'not_found')),
      });
      await page.openRole('HSE-manager');
      await page.click(page.saveButton());
      await page.click(byText(page.el, '[data-testid="version-conflict"] button', 'Reload role'));
      expect(page.el.querySelector('.form-head')).toBeNull();
      expect(page.el.querySelector('[data-testid="version-conflict"]')).toBeNull();
      expect(page.banner('info')).toBe('This role no longer exists; the list has been updated.');
      expect(callsTo(page.calls, 'listRoles').length).toBe(2);
    });
  });

  describe('system roles are locked', () => {
    it('Administrator: nothing can change', async () => {
      const page = await setup();
      const { el } = page;
      await page.openRole('Administrator');
      expect(el.querySelector('.form-head h2 .lock')).not.toBeNull();
      expect(text(el.querySelector('[data-testid="system-hint"]'))).toContain(
        'This role cannot be changed.',
      );
      // No group field: the binding comes from config.
      expect(text(fieldRow(el, 'Keycloak group').querySelector('.fixed'))).toBe(
        'grp-polder-admins (fixed, from polder.yaml)',
      );
      expect(fieldRow(el, 'Keycloak group').querySelector('input')).toBeNull();
      expect(field(el, 'Label').readOnly).toBe(true);
      expect(field<HTMLTextAreaElement>(el, 'Description').readOnly).toBe(true);
      expect(
        all<HTMLButtonElement>(el, '.seg[aria-label="Active"] button').map((b) => b.disabled),
      ).toEqual([true, true]);
      expect(text(block(el, 'Sources')!.querySelector('.fixed'))).toBe(
        'All sources, including future ones (fixed)',
      );
      expect(block(el, 'Sources')!.querySelector('input')).toBeNull();
      for (const name of ['Local chat', 'Document analysis']) {
        expect(checkbox(el, name).disabled).toBe(true);
        expect(checkbox(el, name).checked).toBe(true);
      }
      // Nothing to save or delete; the preview stays.
      expect(all(el, '.form-actions button').map(text)).toEqual(['View effect']);
      expect(callsTo(page.calls, 'updateRole')).toEqual([]);
    });

    it('Standard: everything but the binding, always active, never deleted', async () => {
      const page = await setup();
      const { el } = page;
      await page.openRole('Standard');
      expect(text(fieldRow(el, 'Keycloak group').querySelector('.fixed'))).toBe(
        'members of grp-polder without another role (fixed)',
      );
      expect(fieldRow(el, 'Keycloak group').querySelector('input')).toBeNull();
      expect(field(el, 'Label').readOnly).toBe(false);
      expect(
        all<HTMLButtonElement>(el, '.seg[aria-label="Active"] button').map((b) => b.disabled),
      ).toEqual([true, true]);
      expect(checkbox(el, 'Document analysis').disabled).toBe(false);
      expect(all(el, '.form-actions button').map(text)).not.toContain('Delete');

      await page.typeInto(field(el, 'Label'), 'Everyone');
      await page.tick(checkbox(el, 'Document analysis'));
      await page.click(page.saveButton());
      expect(callsTo(page.calls, 'updateRole')).toEqual([
        [
          'r-default',
          {
            groupName: null,
            label: 'Everyone',
            description: 'Everyone',
            enabled: true,
            sources: ['confluence', 'jira', 'filesystem'],
            features: { localChat: true, documents: false },
            version: 2,
          },
        ],
      ]);
    });
  });

  describe('deleting', () => {
    it('deletes a custom role after the confirm dialog', async () => {
      const page = await setup();
      const { el } = page;
      await page.openRole('HSE-manager');
      await page.click(byText(el, '.form-actions button', 'Delete'));
      expect(text(el.querySelector('pl-confirm-dialog .title'))).toBe('Delete role?');
      expect(text(el.querySelector('pl-confirm-dialog .message'))).toBe(
        'Role "HSE-manager" (group team-finance) will be deleted. Its rights end immediately: members without another role fall back to Standard if they are in grp-polder, otherwise they lose access.',
      );
      await page.click(byText(el, 'pl-confirm-dialog button', 'Cancel'));
      expect(callsTo(page.calls, 'deleteRole')).toEqual([]);

      await page.click(byText(el, '.form-actions button', 'Delete'));
      await page.click(byText(el, 'pl-confirm-dialog button', 'Delete'));
      expect(callsTo(page.calls, 'deleteRole')).toEqual([['r-hse']]);
      expect(el.querySelector('.form-head')).toBeNull();
      expect(page.banner('info')).toBe('Role "HSE-manager" deleted.');
      expect(document.activeElement).toBe(el.querySelector('h1'));
    });
  });

  describe('export and import', () => {
    const realCreate = URL.createObjectURL;
    const realRevoke = URL.revokeObjectURL;
    const realClick = HTMLAnchorElement.prototype.click;

    afterEach(() => {
      URL.createObjectURL = realCreate;
      URL.revokeObjectURL = realRevoke;
      HTMLAnchorElement.prototype.click = realClick;
    });

    /** Chooses a file in the hidden import input. */
    async function choose(page: Page, content: string, name = 'roles.json'): Promise<void> {
      const input = page.el.querySelector<HTMLInputElement>('input[type="file"]')!;
      Object.defineProperty(input, 'files', {
        configurable: true,
        value: [new File([content], name)],
      });
      input.dispatchEvent(new Event('change'));
      await page.settle();
    }

    it('downloads the export as a JSON file named after its date', async () => {
      const downloads: string[] = [];
      URL.createObjectURL = () => 'blob:export';
      URL.revokeObjectURL = () => undefined;
      HTMLAnchorElement.prototype.click = function (this: HTMLAnchorElement) {
        downloads.push(this.download);
      };
      const page = await setup();
      await page.click(byText(page.el, '.list-head button', 'Export (JSON)'));
      expect(callsTo(page.calls, 'exportPolicy').length).toBe(1);
      expect(downloads).toEqual(['polder-roles-2026-09-29.json']);
      expect(page.banner('info')).toBe('Export downloaded.');
    });

    it('shows the dry-run diff first and applies only on Apply', async () => {
      const result: AccessImportResult = {
        dryRun: true,
        roles: [
          {
            change: 'update',
            kind: 'custom',
            label: 'HSE-manager',
            before: { ...wire(HSE) },
            after: { ...wire(HSE), sources: ['jira', 'filesystem'] },
          },
          {
            change: 'create',
            kind: 'custom',
            label: 'Purchasing',
            before: null,
            after: { ...wire(HSE), groupName: 'team-purchasing', label: 'Purchasing' },
          },
          {
            change: 'delete',
            kind: 'custom',
            label: 'Quality',
            before: wire(QUALITY),
            after: null,
          },
        ],
        unchangedRoles: 2,
        notices: [{ code: 'relogin_required', roleLabel: 'Purchasing' }],
        auditId: null,
      };
      const page = await setup({
        importPolicy: async (body) =>
          body.dryRun ? wire(result) : { ...wire(result), dryRun: false, auditId: 'a-9' },
      });
      const data = { ...EXPORT, roles: [] };
      await choose(page, JSON.stringify(data), 'export.json');

      expect(callsTo(page.calls, 'importPolicy')).toEqual([[{ dryRun: true, data }]]);
      const panel = page.el.querySelector('[data-testid="import-preview"]')!;
      expect(text(panel.querySelector('h2'))).toBe('Check import');
      expect(text(panel.querySelector('.hint'))).toContain('export.json');
      expect(all(panel, '.change').map((c) => text(c.querySelector('strong')))).toEqual([
        'Changed: HSE-manager',
        'New: Purchasing',
        'Deleted: Quality',
      ]);
      expect(all(panel.querySelectorAll('.change')[0]!, 'li').map(text)).toEqual([
        'Sources: + Jira',
      ]);
      expect(all(panel.querySelectorAll('.change')[1]!, 'li').map(text)[0]).toBe(
        'Keycloak group: team-purchasing',
      );
      expect(text(panel)).toContain('Unchanged roles: 2.');
      expect(text(panel)).toContain(
        'Purchasing: Users who are signed in now get this role after signing in again (within 8 hours).',
      );

      await page.click(byText(panel, 'button', 'Apply'));
      expect(callsTo(page.calls, 'importPolicy')[1]).toEqual([{ dryRun: false, data }]);
      expect(page.el.querySelector('[data-testid="import-preview"]')).toBeNull();
      expect(page.banner('info')).toBe('Import applied: 3 role(s) changed.');
      expect(callsTo(page.calls, 'listRoles').length).toBe(2);
    });

    it('offers nothing to apply when the import equals the current policy, and can be cancelled', async () => {
      const page = await setup();
      await choose(page, JSON.stringify(EXPORT));
      const panel = page.el.querySelector('[data-testid="import-preview"]')!;
      expect(text(panel.querySelector('[data-testid="import-nothing"]'))).toBe(
        'Nothing to change: the import equals the current policy.',
      );
      expect(all(panel, 'button').map(text)).toEqual(['Cancel']);
      await page.click(byText(panel, 'button', 'Cancel'));
      expect(page.el.querySelector('[data-testid="import-preview"]')).toBeNull();
      expect(callsTo(page.calls, 'importPolicy').length).toBe(1);
    });

    it('refuses a file that is no JSON without asking the API', async () => {
      const page = await setup();
      await choose(page, '{broken');
      expect(page.banner('error')).toBe('This file is not valid JSON.');
      expect(callsTo(page.calls, 'importPolicy')).toEqual([]);
    });

    it('shows why the API refused the dry run', async () => {
      const page = await setup({
        importPolicy: () =>
          Promise.reject(
            new AdminAccessError(400, 'Unknown key "extra".', 'invalid', 'roles[0].extra'),
          ),
      });
      await choose(page, JSON.stringify(EXPORT));
      expect(page.banner('error')).toBe('Import rejected: Unknown key "extra".');
      expect(page.el.querySelector('[data-testid="import-preview"]')).toBeNull();
    });
  });

  describe('View effect', () => {
    it("opens the preview with the role's group and runs it at once", async () => {
      const page = await setup();
      await page.openRole('HSE-manager');
      await page.click(byText(page.el, '.form-actions button', 'View effect'));
      expect(callsTo(page.calls, 'preview')).toEqual([
        [{ roleIds: ['r-hse'], groups: [], inRequiredGroup: false, inAdminGroup: false }],
      ]);
      expect(
        text(page.el.querySelector('pl-access-preview [data-testid="preview-admission"]')),
      ).toBe('Yes, via a role');
    });

    it('previews the system roles through their membership', async () => {
      const page = await setup();
      await page.openRole('Administrator');
      await page.click(byText(page.el, '.form-actions button', 'View effect'));
      await page.openRole('Standard');
      await page.click(byText(page.el, '.form-actions button', 'View effect'));
      expect(callsTo(page.calls, 'preview')).toEqual([
        [{ roleIds: [], groups: [], inRequiredGroup: false, inAdminGroup: true }],
        [{ roleIds: [], groups: [], inRequiredGroup: true, inAdminGroup: false }],
      ]);
    });

    it('needs a saved role, and opens empty from the page head', async () => {
      const page = await setup();
      await page.click(byText(page.el, '.page-head button', '+ New role'));
      expect(byText(page.el, '.form-actions button', 'View effect').disabled).toBe(true);
      await page.click(byText(page.el, '.page-head button', 'View effect…'));
      expect(page.el.querySelector('pl-access-preview')).not.toBeNull();
      expect(callsTo(page.calls, 'preview')).toEqual([]);
      await page.click(byText(page.el, 'pl-access-preview .panel-head button', 'Close'));
      expect(page.el.querySelector('pl-access-preview')).toBeNull();
    });
  });

  it('names every control, with a role, the preview and an import open', async () => {
    const page = await setup({
      importPolicy: async (body) => ({
        dryRun: body.dryRun,
        roles: [
          {
            change: 'delete',
            kind: 'custom',
            label: 'Quality',
            before: wire(QUALITY),
            after: null,
          },
        ],
        unchangedRoles: 3,
        notices: [],
        auditId: null,
      }),
    });
    await page.openRole('Quality');
    await page.click(byText(page.el, '.form-actions button', 'View effect'));
    const input = page.el.querySelector<HTMLInputElement>('input[type="file"]')!;
    Object.defineProperty(input, 'files', {
      configurable: true,
      value: [new File([JSON.stringify(EXPORT)], 'x.json')],
    });
    input.dispatchEvent(new Event('change'));
    await page.settle();
    expect(page.el.querySelector('[data-testid="import-preview"]')).not.toBeNull();
    expect(unnamedControls(page.el)).toEqual([]);
  });

  describe('phone layout (≤ 800 px)', () => {
    let matchMediaDescriptor: PropertyDescriptor | undefined;
    /** Elements scrollIntoView() was called on. */
    let scrolled: Element[];
    const realScroll = HTMLElement.prototype.scrollIntoView;

    function setWidth(width: number): void {
      Object.defineProperty(window, 'matchMedia', {
        configurable: true,
        writable: true,
        value: (query: string) => {
          const m = /max-width:\s*(\d+)px/.exec(query);
          return {
            matches: m ? width <= Number(m[1]) : false,
            media: query,
            addEventListener: () => undefined,
            removeEventListener: () => undefined,
          } as unknown as MediaQueryList;
        },
      });
    }

    beforeEach(() => {
      matchMediaDescriptor = Object.getOwnPropertyDescriptor(window, 'matchMedia');
      scrolled = [];
      HTMLElement.prototype.scrollIntoView = function (this: HTMLElement) {
        scrolled.push(this);
      };
    });

    afterEach(() => {
      HTMLElement.prototype.scrollIntoView = realScroll;
      if (matchMediaDescriptor) {
        Object.defineProperty(window, 'matchMedia', matchMediaDescriptor);
      } else {
        Reflect.deleteProperty(window, 'matchMedia');
      }
    });

    it('shows the list or the form, and brings an opened form to the top', async () => {
      setWidth(600);
      const page = await setup();
      const split = page.el.querySelector('.split')!;
      expect(split.classList.contains('open')).toBe(false);
      await page.openRole('HSE-manager');
      expect(split.classList.contains('open')).toBe(true);
      expect(scrolled).toEqual([page.el]);
      await page.click(byText(page.el, '.form-head button', 'Close'));
      expect(split.classList.contains('open')).toBe(false);
      await page.click(byText(page.el, '.page-head button', '+ New role'));
      expect(scrolled).toEqual([page.el, page.el]);
    });

    it('leaves the scroll position alone on a wide screen', async () => {
      setWidth(1200);
      const page = await setup();
      await page.openRole('HSE-manager');
      expect(scrolled).toEqual([]);
    });
  });
});

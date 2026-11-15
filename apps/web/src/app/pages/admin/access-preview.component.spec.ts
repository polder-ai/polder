/**
 * Behaviour spec for `AccessPreviewComponent` ("View effect"): the request
 * it builds from the chosen roles, typed groups and the two memberships, and
 * how it renders the answer — admission, basis, and per source and function
 * which role supplies it (provenance), plus what
 * the resolver ignored and the group names that match no role. The API is
 * a plain stub; runs zoneless. Texts are asserted in English, the catalog the
 * specs run with.
 */

import { provideZonelessChangeDetection } from '@angular/core';
import { ComponentFixture, TestBed } from '@angular/core/testing';
import type {
  AccessPreviewRequest,
  AccessPreviewResponse,
  AccessRole,
  AccessStatusResponse,
} from '@polder-ai/shared-types';

import { AdminAccessError, AdminAccessService } from '../../services/admin-access.service';
import { AccessPreviewComponent } from './access-preview.component';

const STATUS = {
  requiredGroup: 'grp-polder',
  adminGroup: 'grp-polder-admins',
} as AccessStatusResponse;

function custom(id: string, label: string, groupName: string, enabled = true): AccessRole {
  return {
    id,
    kind: 'custom',
    groupName,
    label,
    description: '',
    enabled,
    sources: [],
    features: { localChat: false, documents: false },
    version: 1,
    createdAt: 0,
    updatedAt: 0,
    updatedBy: 'system',
  };
}

const ROLES: AccessRole[] = [
  { ...custom('r-admin', 'Administrator', ''), kind: 'admin', groupName: null },
  custom('r-hse', 'HSE-manager', 'team-finance'),
  custom('r-kw', 'Quality', 'team-quality', false),
];

const HSE = { id: 'r-hse', label: 'HSE-manager' };
const KW = { id: 'r-kw', label: 'Quality' };

const ANSWER: AccessPreviewResponse = {
  admitted: true,
  admittedVia: 'role',
  access: {
    basis: 'role',
    roles: [HSE, KW],
    sources: ['jira', 'filesystem'],
    features: { localChat: true, documents: false },
    unavailable: [{ feature: 'documents', reason: 'no_chat' }],
  },
  provenance: {
    sources: [
      { source: 'jira', grantedBy: [KW] },
      { source: 'filesystem', grantedBy: [HSE, KW] },
    ],
    features: [
      { feature: 'localChat', grantedBy: [HSE, KW] },
      { feature: 'documents', grantedBy: [KW] },
    ],
    ignored: [{ kind: 'source', source: 'sharepoint', reason: 'not_configured', grantedBy: [KW] }],
  },
  unmatchedGroups: ['team-tpyo'],
};

function all<T extends Element = HTMLElement>(root: ParentNode, selector: string): T[] {
  return Array.from(root.querySelectorAll<T>(selector));
}

function text(el: Element | null | undefined): string {
  return (el?.textContent ?? '').replace(/\s+/g, ' ').trim();
}

async function settle(fixture: ComponentFixture<unknown>): Promise<void> {
  for (let i = 0; i < 4; i++) {
    await new Promise<void>((resolve) => setTimeout(resolve));
    fixture.detectChanges();
  }
}

interface Harness {
  fixture: ComponentFixture<AccessPreviewComponent>;
  el: HTMLElement;
  asked: AccessPreviewRequest[];
  closed: () => number;
  click: (el: HTMLElement) => Promise<void>;
  /** Rows of one result list, as "what | via". */
  rows: (testId: string) => string[];
}

async function setup(
  opts: {
    preset?: AccessPreviewRequest | null;
    answer?: () => Promise<AccessPreviewResponse>;
  } = {},
): Promise<Harness> {
  const asked: AccessPreviewRequest[] = [];
  const api: Pick<AdminAccessService, 'preview'> = {
    preview: (body) => {
      asked.push(JSON.parse(JSON.stringify(body)) as AccessPreviewRequest);
      return opts.answer ? opts.answer() : Promise.resolve(structuredClone(ANSWER));
    },
  };
  TestBed.configureTestingModule({
    imports: [AccessPreviewComponent],
    providers: [provideZonelessChangeDetection(), { provide: AdminAccessService, useValue: api }],
  });
  const fixture = TestBed.createComponent(AccessPreviewComponent);
  fixture.componentRef.setInput('roles', ROLES);
  fixture.componentRef.setInput('status', STATUS);
  fixture.componentRef.setInput('preset', opts.preset ?? null);
  let closes = 0;
  fixture.componentInstance.close.subscribe(() => closes++);
  fixture.detectChanges();
  await settle(fixture);
  const el = fixture.nativeElement as HTMLElement;
  return {
    fixture,
    el,
    asked,
    closed: () => closes,
    click: async (target) => {
      target.click();
      await settle(fixture);
    },
    rows: (testId) =>
      all(el, `[data-testid="${testId}"] li`).map((li) =>
        [text(li.querySelector('.what') ?? li), text(li.querySelector('.via'))]
          .filter(Boolean)
          .join(' | '),
      ),
  };
}

function button(root: ParentNode, label: string): HTMLButtonElement {
  const b = all<HTMLButtonElement>(root, 'button').find((x) => text(x) === label);
  if (!b) throw new Error(`no button "${label}"`);
  return b;
}

function checkbox(root: ParentNode, startsWith: string): HTMLInputElement {
  const row = all(root, '.check').find((c) => text(c).startsWith(startsWith));
  const input = row?.querySelector<HTMLInputElement>('input');
  if (!input) throw new Error(`no checkbox "${startsWith}"`);
  return input;
}

describe('AccessPreviewComponent', () => {
  it('asks nothing until the admin runs it, and offers only the custom roles', async () => {
    const h = await setup();
    expect(h.asked).toEqual([]);
    expect(text(h.el.querySelector('.result'))).toBe(
      'Choose roles or groups and click Show effect.',
    );
    expect(all(h.el, 'fieldset').at(0)!.querySelectorAll('.check').length).toBe(2);
    expect(text(all(h.el, '.check')[1])).toBe('Quality team-quality (inactive)');
    expect(text(checkbox(h.el, 'member of grp-polder').closest('label'))).toBe(
      'member of grp-polder',
    );
    expect(text(checkbox(h.el, 'member of grp-polder-admins').closest('label'))).toBe(
      'member of grp-polder-admins',
    );
  });

  it('sends the chosen roles, the groups and the memberships', async () => {
    const h = await setup();
    await h.click(checkbox(h.el, 'HSE-manager'));
    const input = h.el.querySelector<HTMLInputElement>('input[aria-label="Add group name"]')!;
    input.value = 'team-purchasing';
    input.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter' }));
    await h.fixture.whenStable();
    // Case-insensitive duplicates are dropped; a typed name not yet added counts on run.
    input.value = 'TEAM-PURCHASING, team-tpyo';
    await h.click(checkbox(h.el, 'member of grp-polder'));
    await h.click(button(h.el, 'Show effect'));

    expect(h.asked).toEqual([
      {
        roleIds: ['r-hse'],
        groups: ['team-purchasing', 'team-tpyo'],
        inRequiredGroup: true,
        inAdminGroup: false,
      },
    ]);
    expect(all(h.el, '.chip').map((c) => text(c).replace(/✕$/, '').trim())).toEqual([
      'team-purchasing',
      'team-tpyo',
    ]);
    expect(input.value).toBe('');

    // A chip can be removed again.
    await h.click(
      h.el.querySelector<HTMLButtonElement>('.chip button[aria-label="Remove team-tpyo"]')!,
    );
    await h.click(button(h.el, 'Show effect'));
    expect(h.asked[1]!.groups).toEqual(['team-purchasing']);
  });

  it('renders the answer with, per part, the roles that supply it', async () => {
    const h = await setup({ preset: { roleIds: ['r-hse', 'r-kw'] } });
    expect(h.asked).toEqual([{ roleIds: ['r-hse', 'r-kw'] }]);
    // The preset fills the form too.
    expect(checkbox(h.el, 'HSE-manager').checked).toBe(true);
    expect(checkbox(h.el, 'Quality').checked).toBe(true);

    expect(text(h.el.querySelector('[data-testid="preview-admission"]'))).toBe('Yes, via a role');
    expect(text(h.el.querySelector('[data-testid="preview-basis"]'))).toBe('Role');
    expect(text(h.el.querySelector('[data-testid="preview-roles"]'))).toBe('HSE-manager, Quality');
    expect(h.rows('preview-sources')).toEqual([
      'Jira | via Quality',
      'Files | via HSE-manager, Quality',
    ]);
    expect(h.rows('preview-features')).toEqual([
      'Local chat: yes | via HSE-manager, Quality',
      'Document analysis: not available (requires local chat) | via Quality',
    ]);
    expect(
      all(h.el, '[data-testid="preview-features"] li').map((li) => li.classList.contains('off')),
    ).toEqual([false, true]);
    expect(h.rows('preview-ignored')).toEqual(['sharepoint: not configured | via Quality']);
    expect(text(h.el.querySelector('[data-testid="preview-unmatched"]'))).toBe(
      'No active role for: team-tpyo. Check the spelling.',
    );
  });

  it('explains local chat without a configured source', async () => {
    const answer = structuredClone(ANSWER);
    answer.access.sources = [];
    answer.access.features = { localChat: false, documents: false };
    answer.access.unavailable = [
      { feature: 'localChat', reason: 'no_sources' },
      { feature: 'documents', reason: 'no_chat' },
    ];
    answer.provenance.sources = [];
    const h = await setup({ preset: { roleIds: ['r-kw'] }, answer: () => Promise.resolve(answer) });

    expect(h.rows('preview-features')).toEqual([
      'Local chat: not available (no configured source) | via HSE-manager, Quality',
      'Document analysis: not available (requires local chat) | via Quality',
    ]);
    expect(h.rows('preview-sources')).toEqual(['No sources']);
  });

  it('names the gate that lets a user in', async () => {
    for (const [via, expected] of [
      ['admin_group', 'Yes, via administration (grp-polder-admins)'],
      ['required_group', 'Yes, via the base group (grp-polder)'],
    ] as const) {
      TestBed.resetTestingModule();
      const h = await setup({
        preset: { inAdminGroup: via === 'admin_group', inRequiredGroup: via === 'required_group' },
        answer: async () => ({ ...structuredClone(ANSWER), admittedVia: via }),
      });
      expect(text(h.el.querySelector('[data-testid="preview-admission"]'))).toBe(expected);
    }
  });

  it('says so when nobody would get in, without listing any rights', async () => {
    const none: AccessPreviewResponse = {
      admitted: false,
      admittedVia: null,
      access: { ...ANSWER.access, basis: 'none', roles: [], sources: [], unavailable: [] },
      provenance: { sources: [], features: [], ignored: [] },
      unmatchedGroups: [],
    };
    const h = await setup({ preset: { groups: ['team-none'] }, answer: async () => none });
    const admission = h.el.querySelector('[data-testid="preview-admission"]')!;
    expect(text(admission)).toBe('No — this combination of groups gives no access to Polder AI.');
    expect(admission.classList.contains('bad')).toBe(true);
    expect(text(h.el.querySelector('[data-testid="preview-basis"]'))).toBe('None');
    expect(h.el.querySelector('[data-testid="preview-sources"]')).toBeNull();
    expect(h.el.querySelector('[data-testid="preview-roles"]')).toBeNull();
  });

  it('shows a failed preview in an error banner', async () => {
    const h = await setup({
      preset: { roleIds: ['r-hse'] },
      answer: () => Promise.reject(new AdminAccessError(502, 'API unreachable')),
    });
    expect(text(h.el.querySelector('.result .banner-error'))).toBe('API unreachable');
  });

  it('reports Close to the page', async () => {
    const h = await setup();
    await h.click(button(h.el, 'Close'));
    expect(h.closed()).toBe(1);
  });
});

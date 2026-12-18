/**
 * The access helpers (roles and permissions): gates per feature and source,
 * recognising a policy 403 body, and the texts (translation keys, rendered
 * here with the English catalog). Without an access (roles off) everything
 * is open.
 */

import { TestBed } from '@angular/core/testing';
import { TranslocoService } from '@jsverse/transloco';
import type { AccessDeniedBody, EffectiveAccess } from '@polder-ai/shared-types';

import type { I18nText } from '../i18n/i18n-text';
import { translateText } from '../i18n/i18n-text.pipe';
import {
  ACCESS_DENIALS,
  accessDeniedBody,
  agentsOf,
  sourceName,
  accessDeniedText,
  accessSummary,
  askBlockedText,
  documentsOffered,
  featureGate,
  injectReportAccessDenied,
  onAccessDenied,
  sourceGranted,
} from './access.util';

/** A finance role: files only, local questions, nothing else. */
function financeAccess(overrides: Partial<EffectiveAccess> = {}): EffectiveAccess {
  return {
    basis: 'role',
    roles: [{ id: 'r-finance', label: 'Finance' }],
    sources: ['filesystem'],
    features: { localChat: true, documents: false },
    unavailable: [],
    ...overrides,
  };
}

/** The English catalog, loaded; returns a function that renders an I18nText. */
function english(): {
  text: (t: I18nText | null) => string | null;
  t: (key: string, params?: Record<string, unknown>) => string;
} {
  const transloco = TestBed.inject(TranslocoService);
  transloco.load('en').subscribe();
  return {
    text: (t) => (t ? translateText(transloco, t) : null),
    t: (key, params) => transloco.translate(key, params),
  };
}

describe('access helpers', () => {
  it('opens every gate without an access (roles off or not loaded yet)', () => {
    const { t } = english();
    for (const access of [null, undefined]) {
      expect(featureGate(access, 'localChat')).toBe('granted');
      expect(featureGate(access, 'documents')).toBe('granted');
      expect(sourceGranted(access, 'filesystem')).toBe(true);
      expect(askBlockedText(access)).toBeNull();
      expect(accessSummary(access, t)).toBeNull();
    }
  });

  it('hides what no role grants and greys out what a role grants but cannot be used', () => {
    const access = financeAccess({
      features: { localChat: false, documents: false },
      unavailable: [{ feature: 'localChat', reason: 'no_sources' }],
    });

    expect(featureGate(access, 'localChat')).toBe('unavailable');
    expect(featureGate(access, 'documents')).toBe('hidden');
    expect(sourceGranted(access, 'filesystem')).toBe(true);
    expect(sourceGranted(access, 'confluence')).toBe(false);
    // The user's own documents: no role grants them, and their media is never served.
    expect(sourceGranted(access, 'project')).toBe(false);
    expect(sourceGranted(null, 'conversation')).toBe(false);
  });

  it('never grants media of a project: its images are not served in beta.1', () => {
    expect(sourceGranted(null, 'project')).toBe(false);
    expect(sourceGranted(undefined, 'project')).toBe(false);
    expect(sourceGranted(financeAccess({}), 'project')).toBe(false);
  });

  it('recognises only a 403 body with a known policy code', () => {
    const body = { statusCode: 403, code: 'source_not_granted', message: 'No.', source: 'jira' };

    expect(accessDeniedBody(body)).toEqual(body);
    expect(accessDeniedBody({ statusCode: 403, message: 'Forbidden resource' })).toBeNull();
    expect(accessDeniedBody({ code: 'something_else' })).toBeNull();
    expect(accessDeniedBody('no_access_role')).toBeNull();
    expect(accessDeniedBody(null)).toBeNull();
    // A body without a message still counts; the UI uses its own text.
    expect(accessDeniedBody({ code: 'no_access_role' })?.message).toBe('');
  });

  it('words each policy code with its own key, naming only what was asked for', () => {
    const { text } = english();
    const denied = (body: Omit<AccessDeniedBody, 'statusCode' | 'message'>): I18nText =>
      accessDeniedText({ statusCode: 403, message: 'server text', ...body });

    expect(denied({ code: 'no_access_role' })).toEqual({ key: 'errors.access.no_access_role' });
    expect(text(denied({ code: 'no_access_role' }))).toBe('You no longer have access.');
    expect(text(denied({ code: 'feature_not_granted', feature: 'documents' }))).toBe(
      'Your role does not give access to document analysis. Ask an administrator for access.',
    );
    expect(denied({ code: 'feature_not_granted' }).key).toBe(
      'errors.access.feature_not_granted_any',
    );
    expect(text(denied({ code: 'source_not_granted', source: 'filesystem' }))).toBe(
      'Your role does not give access to the source Files. Ask an administrator for access.',
    );
    expect(text(denied({ code: 'source_not_granted' }))).toBe(
      'Your role does not give access to this source. Ask an administrator for access.',
    );
  });

  it('names an agent beyond the built-in ones by its registry display name (ADR 0025)', () => {
    const { text, t } = english();
    const agents = [
      { id: 'filesystem', displayName: 'File shares' },
      { id: 'wiki', displayName: 'Team wiki' },
    ];
    const body: AccessDeniedBody = {
      statusCode: 403,
      code: 'source_not_granted',
      message: '',
      source: 'wiki',
    };
    expect(text(accessDeniedText(body, agents))).toBe(
      'Your role does not give access to the source Team wiki. Ask an administrator for access.',
    );
    // Without the registry the id stands in; a built-in agent keeps the app's own name.
    expect(sourceName('wiki')).toBe('wiki');
    expect(sourceName('filesystem', agents)).toEqual({ key: 'common.sources.filesystem' });
    expect(accessSummary(financeAccess({ sources: ['filesystem', 'wiki'] }), t, agents)).toContain(
      'Files, Team wiki',
    );
  });

  it('reads the agents of a capabilities response, dropping malformed entries', () => {
    expect(agentsOf({})).toBeNull();
    expect(
      agentsOf({ agents: [{ id: 'wiki', displayName: 'Team wiki' }, { id: 'x' }, null] }),
    ).toEqual([{ id: 'wiki', displayName: 'Team wiki' }]);
  });

  it('explains a composer without local chat', () => {
    const { text } = english();
    const none = financeAccess({ features: { localChat: false, documents: false } });
    expect(askBlockedText(none)).toEqual({ key: 'errors.access.ask_not_granted' });
    expect(text(askBlockedText(none))).toBe(
      'Your role does not give access to asking questions. Ask an administrator for access.',
    );

    const greyedOut = financeAccess({
      features: { localChat: false, documents: false },
      unavailable: [{ feature: 'localChat', reason: 'no_sources' }],
    });
    expect(text(askBlockedText(greyedOut))).toBe(
      'Asking questions is not possible right now: no sources are available for your role. Ask an administrator for help.',
    );

    expect(askBlockedText(financeAccess())).toBeNull();
  });

  it('also explains the missing attach button when the role grants documents but no chat', () => {
    // What the server sends for such a role: documents off, unavailable for no_chat.
    const docsOnly = financeAccess({
      features: { localChat: false, documents: false },
      unavailable: [{ feature: 'documents', reason: 'no_chat' }],
    });
    expect(featureGate(docsOnly, 'documents')).toBe('unavailable');
    expect(askBlockedText(docsOnly)).toEqual({ key: 'errors.access.ask_not_granted_documents' });

    // Chat granted but greyed out, documents with it.
    const greyedOut = financeAccess({
      features: { localChat: false, documents: false },
      unavailable: [
        { feature: 'localChat', reason: 'no_sources' },
        { feature: 'documents', reason: 'no_chat' },
      ],
    });
    expect(askBlockedText(greyedOut)).toEqual({ key: 'errors.access.ask_unavailable_documents' });
  });

  it('offers document analysis only together with local chat', () => {
    const features = (f: Partial<EffectiveAccess['features']>): EffectiveAccess['features'] => ({
      localChat: false,
      documents: false,
      ...f,
    });

    // Without roles (or before the capabilities settle): always.
    expect(documentsOffered(null)).toBe(true);
    expect(documentsOffered(undefined)).toBe(true);

    expect(
      documentsOffered(financeAccess({ features: features({ localChat: true, documents: true }) })),
    ).toBe(true);
    // Not granted, or unavailable for no_chat: no attach button.
    expect(documentsOffered(financeAccess({ features: features({ localChat: true }) }))).toBe(
      false,
    );
    expect(
      documentsOffered(
        financeAccess({
          features: features({}),
          unavailable: [{ feature: 'documents', reason: 'no_chat' }],
        }),
      ),
    ).toBe(false);
    // Never on a disabled composer, even when an access says documents without chat.
    expect(documentsOffered(financeAccess({ features: features({ documents: true }) }))).toBe(
      false,
    );
  });

  it('sums up "my access" from the own access only', () => {
    const { t } = english();
    expect(accessSummary(financeAccess(), t)).toBe(
      'Access via: Finance · Sources: Files · Documents: no',
    );
    expect(
      accessSummary(
        financeAccess({ roles: [], sources: [], features: { localChat: true, documents: true } }),
        t,
      ),
    ).toBe('Access via: role · Sources: none · Documents: yes');
  });

  it('hands every reported denial to the listeners, also the same body twice', () => {
    const seen: string[] = [];
    const report = TestBed.runInInjectionContext(() => {
      onAccessDenied((body) => seen.push(body.code));
      return injectReportAccessDenied();
    });
    const body: AccessDeniedBody = { statusCode: 403, code: 'source_not_granted', message: '' };

    report(body);
    TestBed.tick();
    report(body);
    TestBed.tick();

    expect(seen).toEqual(['source_not_granted', 'source_not_granted']);
    expect(TestBed.inject(ACCESS_DENIALS)()?.seq).toBe(2);
  });
});

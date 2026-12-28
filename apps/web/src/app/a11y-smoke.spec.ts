/**
 * A11y smoke test on the rendered DOM.
 *
 * Renders each listed component with TestBed (minimal inputs, stubbed
 * services, no network) in the states that surface its interactive markup,
 * then queries the real DOM and requires every `button`, `a[href]`, `input`,
 * `select`, `textarea`, `[role=button]` and `[role=option]` to have an accessible name: text
 * content, `aria-label`, `aria-labelledby`, `title`, or an associated
 * `<label>`.
 *
 * The list is maintained explicitly — when a new component is added, add it
 * here with a scenario that renders its controls. That trade-off (manual
 * list vs. file-system reflection) is fine because the cost of forgetting an
 * a11y attribute is high and adding a component to the list is cheap. Every
 * scenario must render at least one interactive element, so a scenario that
 * silently renders nothing fails instead of passing vacuously.
 *
 * The blocked-access notice must take focus to its only button — checked
 * separately at the end. Texts render from the English catalog.
 */

import type { EnvironmentProviders, Provider, Type } from '@angular/core';
import { signal } from '@angular/core';
import { ComponentFixture, TestBed } from '@angular/core/testing';
import { ActivatedRoute, convertToParamMap, provideRouter } from '@angular/router';
import { Subject, of, throwError } from 'rxjs';
import type {
  AccessAuditEntry,
  AccessDeniedBody,
  AccessPreviewResponse,
  AccessRole,
  AccessStatusResponse,
  AppSettingsResponse,
  CapabilitiesResponse,
  CommandInfo,
  DocumentTool,
  EffectiveAccess,
  ListThreadsResponse,
  SetupHardwareResult,
  SetupJob,
  SetupStatus,
  Snippet,
  SnippetImage,
  SourcePick,
  StreamEvent,
  SuggestionsResponse,
  Project,
  ProjectDocument,
  ProjectsCapability,
  Thread,
  ThreadDetailResponse,
} from '@polder-ai/shared-types';

import { AccessBlockedOverlayComponent } from './components/access-blocked-overlay.component';
import { AdminEntryButtonComponent } from './components/admin-entry-button.component';
import { AnswerFeedbackComponent } from './components/answer-feedback/answer-feedback.component';
import { AuthStatusComponent } from './components/auth-status.component';
import { ChatInputComponent } from './components/chat-input.component';
import { ChatInputMenuComponent } from './components/chat-input-menu.component';
import { CitationPanelComponent } from './components/citation-panel.component';
import { CommandHelpComponent } from './components/command-help/command-help.component';
import { CommandBarComponent } from './components/command-menu/command-bar.component';
import {
  CommandMenuComponent,
  type CommandOption,
} from './components/command-menu/command-menu.component';
import type { ComposerHandle } from './components/command-menu/composer-handle';
import { ErrorBannerComponent } from './components/error-banner.component';
import { ErrorInlineComponent } from './components/error-inline.component';
import { ImageLightboxComponent } from './components/image-lightbox.component';
import { LanguageSwitchComponent } from './components/language-switch.component';
import { MessageComponent } from './components/message.component';
import { MessageListComponent } from './components/message-list.component';
import { ProjectPickerComponent } from './components/project-picker/project-picker.component';
import { ProjectsEntryButtonComponent } from './components/projects-entry-button.component';
import { StartScreenComponent } from './components/start-screen/start-screen.component';
import { ThemeToggleComponent } from './components/theme-toggle.component';
import { ThreadSidebarComponent } from './components/thread-sidebar/thread-sidebar.component';
import type { ChatMessage } from './models/chat-message.model';
import { AccessAuditPageComponent } from './pages/admin/access-audit.component';
import { AccessPreviewComponent } from './pages/admin/access-preview.component';
import { AccessRolesPageComponent } from './pages/admin/access-roles.component';
import { AdminShellComponent } from './pages/admin/admin-shell.component';
import { FeedbackPageComponent } from './pages/admin/feedback.component';
import { ChatPageComponent } from './pages/chat/chat.component';
import { ProjectDetailPageComponent } from './pages/projects/project-detail.component';
import { ProjectsListPageComponent } from './pages/projects/projects-list.component';
import { ProjectsShellComponent } from './pages/projects/projects-shell.component';
import { SetupApiService } from './pages/setup/setup-api.service';
import { SetupBrandingComponent } from './pages/setup/setup-branding.component';
import { SetupJobComponent } from './pages/setup/setup-job.component';
import { SetupPageComponent } from './pages/setup/setup.component';
import { SETUP_POLL_INTERVALS } from './pages/setup/setup.state';
import { AppSettingsService } from './services/app-settings.service';
import { BrandingService } from './services/branding.service';
import { ACCESS_DENIALS, AccessDeniedError, CURRENT_ACCESS } from './services/access.util';
import { AdminAccessService } from './services/admin-access.service';
import { ApiService } from './services/api.service';
import { AuthService, type SessionUser } from './services/auth.service';
import { CapabilitiesService } from './services/capabilities.service';
import { HIDDEN_VIEW, type LoginView, manualView } from './services/login-flow';
import { ChatService, type ChatErrorKind, type ChatErrorState } from './services/chat.service';
import { ConnectivityService } from './services/connectivity.service';
import { DocumentToolsService } from './services/document-tools.service';
import { FeedbackService } from './services/feedback.service';
import { ProjectsService } from './services/projects.service';

const INTERACTIVE_SELECTOR =
  'button, a[href], input, select, textarea, [role="button"], [role="option"]';
const THEME_STORAGE_KEY = 'polder.theme';

/**
 * Known gaps, keyed by `<component> (<scenario>)`, as element descriptors
 * (see `describeElement`). A scenario must produce EXACTLY this list: a new
 * unnamed control fails the test, and so does fixing a listed one — forcing
 * its removal here. Each entry is tracked for a follow-up fix in the owning
 * component.
 */
const KNOWN_GAPS: Readonly<Record<string, readonly string[]>> = {};

// ------------------------------------------------------------ name checking

/** Text a control exposes through its content, skipping aria-hidden subtrees. */
function nameFromContent(node: Node): string {
  if (node.nodeType === Node.TEXT_NODE) {
    return node.textContent ?? '';
  }
  if (!(node instanceof Element) || node.getAttribute('aria-hidden') === 'true') {
    return '';
  }
  if (node instanceof HTMLImageElement) {
    return node.alt;
  }
  return Array.from(node.childNodes).map(nameFromContent).join(' ');
}

function accessibleName(el: HTMLElement): string {
  const labelledBy = (el.getAttribute('aria-labelledby') ?? '')
    .split(/\s+/)
    .filter((id) => id.length > 0)
    .map((id) => el.ownerDocument.getElementById(id)?.textContent ?? '')
    .join(' ');
  const labelable =
    el instanceof HTMLInputElement ||
    el instanceof HTMLSelectElement ||
    el instanceof HTMLTextAreaElement ||
    el instanceof HTMLButtonElement;
  const labels = labelable
    ? Array.from(el.labels ?? [])
        .map((label) => label.textContent ?? '')
        .join(' ')
    : '';
  const candidates = [
    labelledBy,
    el.getAttribute('aria-label') ?? '',
    labels,
    el.getAttribute('title') ?? '',
  ];
  if (el instanceof HTMLInputElement) {
    if (['button', 'submit', 'reset'].includes(el.type)) {
      candidates.push(el.value);
    }
  } else if (!(el instanceof HTMLSelectElement) && !(el instanceof HTMLTextAreaElement)) {
    candidates.push(nameFromContent(el));
  }
  return candidates.map((c) => c.trim()).find((c) => c.length > 0) ?? '';
}

/** Stable, human-readable handle for an element in failure messages. */
function describeElement(el: HTMLElement): string {
  const tag = el.tagName.toLowerCase();
  const testId = el.getAttribute('data-testid');
  if (testId) {
    return `${tag}[data-testid="${testId}"]`;
  }
  const cls = el.classList.item(0);
  return cls ? `${tag}.${cls}` : tag;
}

function interactiveElements(root: HTMLElement): HTMLElement[] {
  return Array.from(root.querySelectorAll<HTMLElement>(INTERACTIVE_SELECTOR)).filter(
    (el) => !(el instanceof HTMLInputElement && el.type === 'hidden'),
  );
}

// ---------------------------------------------------------------- rendering

interface MountOptions<T> {
  providers?: (Provider | EnvironmentProviders)[];
  inputs?: Record<string, unknown>;
  /** Drives the component into the state under test after the first render. */
  act?: (fixture: ComponentFixture<T>) => void | Promise<void>;
}

/** Yield to pending microtasks and timers, then re-render. */
async function flush<T>(fixture: ComponentFixture<T>): Promise<void> {
  for (let i = 0; i < 2; i++) {
    await new Promise<void>((resolve) => setTimeout(resolve));
    fixture.detectChanges();
  }
}

async function mount<T>(component: Type<T>, options: MountOptions<T> = {}): Promise<HTMLElement> {
  TestBed.configureTestingModule({
    imports: [component],
    providers: options.providers ?? [],
  });
  const fixture = TestBed.createComponent(component);
  for (const [name, value] of Object.entries(options.inputs ?? {})) {
    fixture.componentRef.setInput(name, value);
  }
  fixture.detectChanges();
  await flush(fixture);
  if (options.act) {
    await options.act(fixture);
    fixture.detectChanges();
    await flush(fixture);
  }
  return fixture.nativeElement as HTMLElement;
}

/**
 * `matchMedia` stub that answers `(max-width: NNNpx)` queries for the given
 * viewport width; every other query (e.g. `prefers-color-scheme`) is false.
 */
function stubViewport(width: number): void {
  Object.defineProperty(window, 'matchMedia', {
    configurable: true,
    writable: true,
    value: (query: string): MediaQueryList => {
      const m = /max-width:\s*(\d+)px/.exec(query);
      return {
        matches: m ? width <= Number(m[1]) : false,
        media: query,
        onchange: null,
        addEventListener: () => undefined,
        removeEventListener: () => undefined,
        addListener: () => undefined,
        removeListener: () => undefined,
        dispatchEvent: () => false,
      } as unknown as MediaQueryList;
    },
  });
}

// ----------------------------------------------------------------- fixtures

const IMAGE: SnippetImage = {
  id: 'img-1',
  url: '/api/media/confluence/img-1',
  fileName: 'schema.png',
  caption: 'Architecture diagram',
};

const FS_SNIPPET: Snippet = {
  id: 'fs-2-19',
  source: 'filesystem',
  title: 'plan.pdf',
  url: 'file:///srv/share/plan.pdf',
  score: 1,
  text: 'Contents of the document.',
  metadata: { path: '/srv/share/plan.pdf', modified_at: '2026-09-01' },
  images: [IMAGE],
};

const CONF_SNIPPET: Snippet = {
  id: 'conf-1',
  source: 'confluence',
  title: 'Onboarding',
  url: 'https://wiki.example.test/pages/1',
  score: 0.9,
  text: 'Onboarding procedure.',
  metadata: { page_id: '1', space_key: 'HR' },
};

const ANSWER: ChatMessage = {
  id: 'a1',
  role: 'assistant',
  content: 'See [fs-2-19] and [conf-1], and the old reference [1].',
  createdAt: 0,
  snippets: [FS_SNIPPET, CONF_SNIPPET],
  citations: [
    { snippetId: 'fs-2-19', positions: [4] },
    { snippetId: 'conf-1', positions: [18] },
  ],
};

const THREADS: Thread[] = [
  { id: 't1', title: 'Onboarding', createdAt: 0, updatedAt: 2, messageCount: 2 },
  { id: 't2', title: 'Release process', createdAt: 0, updatedAt: 1, messageCount: 4 },
];

const PDF_TOOL: DocumentTool = {
  id: 'pdf-origin',
  label: 'Countries of origin',
  description: 'Finds the countries of origin and dispatch.',
  supportedMime: ['application/pdf'],
  kind: 'deterministic',
  estimatedSeconds: 5,
  extractionVersion: 1,
};

const ADMIN: SessionUser = {
  sub: 'u-1',
  username: 'alex',
  authorized: true,
  admin: true,
};

function errorState(kind: ChatErrorKind): ChatErrorState {
  return { kind, text: { key: 'errors.unknown' }, detail: 'boom', source: 'jira' };
}

/** An effective access with only `features` switched on (roles and permissions). */
function roleAccess(features: Partial<EffectiveAccess['features']>): EffectiveAccess {
  return {
    basis: 'role',
    roles: [{ id: 'r-fin', label: 'Finance' }],
    sources: ['filesystem'],
    features: { localChat: false, documents: false, ...features },
    unavailable: [],
  };
}

const POLICY_403: AccessDeniedBody = {
  statusCode: 403,
  code: 'feature_not_granted',
  message: 'No local questions.',
  feature: 'localChat',
};

// -------------------------------------------------------------------- stubs

function apiStub(): Partial<ApiService> {
  return {
    getCapabilities: () => of<CapabilitiesResponse>({}),
    getSuggestions: () =>
      of<SuggestionsResponse>({ topics: [{ source: 'filesystem', name: 'Leave' }] }),
    streamChat: () => new Subject<StreamEvent>().asObservable(),
    listThreads: () => of<ListThreadsResponse>({ threads: THREADS }),
    getThread: () => of<ThreadDetailResponse>({ thread: THREADS[0]!, messages: [] }),
  };
}

function connectivityStub(offline: boolean): Partial<ConnectivityService> {
  return {
    online: signal(!offline).asReadonly(),
    showOfflineBanner: signal(offline).asReadonly(),
    probeOnce: () => Promise.resolve(),
  };
}

function authStub(user: SessionUser | null): Partial<AuthService> {
  return {
    user: signal(user).asReadonly(),
    loading: signal(false).asReadonly(),
    enabled: signal(true).asReadonly(),
    // Signed out: the manual overlay (its card and button are part of the audit).
    loginView: signal<LoginView>(user ? HIDDEN_VIEW : manualView('required')).asReadonly(),
    login: () => undefined,
    logout: () => Promise.resolve(),
    refresh: () => Promise.resolve(user),
  };
}

function documentToolsStub(): Partial<DocumentToolsService> {
  return {
    listTools: () => Promise.resolve([PDF_TOOL]),
    reloadTools: () => Promise.resolve([PDF_TOOL]),
    submit: () => Promise.reject(new Error('unused in the a11y smoke test')),
    getJob: () => Promise.reject(new Error('unused in the a11y smoke test')),
    pollJob: () => Promise.reject(new Error('unused in the a11y smoke test')),
    resetCache: () => undefined,
  };
}

// ----------------------------------------------------- access-admin fixtures

const ACCESS_STATUS: AccessStatusResponse = {
  enabled: true,
  admission: 'requiredGroupOrRole',
  roleGroupPrefixes: ['grp-polder-'],
  agents: ['confluence', 'jira', 'filesystem'],
  requiredGroup: 'grp-polder',
  adminGroup: 'grp-polder-admins',
  sessionsNotBefore: null,
  policyVersion: 3,
};

const FIN_REF = { id: 'r-fin', label: 'Finance' };

function accessRole(
  over: Partial<AccessRole> & Pick<AccessRole, 'id' | 'kind' | 'label'>,
): AccessRole {
  return {
    groupName: null,
    description: '',
    enabled: true,
    sources: [],
    features: { localChat: true, documents: true },
    version: 1,
    createdAt: 0,
    updatedAt: 0,
    updatedBy: 'system',
    ...over,
  };
}

const FIN_ROLE = accessRole({
  ...FIN_REF,
  kind: 'custom',
  groupName: 'grp-polder-finance',
  sources: ['filesystem'],
  features: { localChat: true, documents: false },
});

const ACCESS_ROLES: AccessRole[] = [
  accessRole({ id: 'r-admin', kind: 'admin', label: 'Administrator', sources: 'all' }),
  accessRole({
    id: 'r-default',
    kind: 'default',
    label: 'Standard',
    sources: ['confluence', 'jira', 'filesystem'],
  }),
  FIN_ROLE,
];

const ACCESS_PREVIEW: AccessPreviewResponse = {
  admitted: true,
  admittedVia: 'role',
  access: {
    basis: 'role',
    roles: [FIN_REF],
    sources: ['filesystem'],
    features: { localChat: true, documents: false },
    unavailable: [],
  },
  provenance: {
    sources: [{ source: 'filesystem', grantedBy: [FIN_REF] }],
    features: [{ feature: 'localChat', grantedBy: [FIN_REF] }],
    ignored: [
      { kind: 'source', source: 'wiki-old', reason: 'not_configured', grantedBy: [FIN_REF] },
    ],
  },
  unmatchedGroups: ['grp-polder-tpyo'],
};

const ACCESS_AUDIT: AccessAuditEntry[] = [
  {
    id: 'a-2',
    actorSub: 'sub-1',
    actorName: 'alex',
    requestId: 'req-2',
    createdAt: Date.UTC(2026, 8, 29, 12, 3, 12),
    targetType: 'role',
    action: 'role.updated',
    targetId: FIN_REF.id,
    targetLabel: FIN_REF.label,
    before: FIN_ROLE,
    after: { ...FIN_ROLE, sources: ['filesystem', 'jira'], version: 2 },
  },
  {
    id: 'a-1',
    actorSub: 'sub-1',
    actorName: 'alex',
    requestId: 'req-1',
    createdAt: Date.UTC(2026, 8, 28, 8, 0, 0),
    targetType: 'role',
    action: 'role.created',
    targetId: FIN_REF.id,
    targetLabel: FIN_REF.label,
    before: null,
    after: FIN_ROLE,
  },
];

/**
 * The access-admin API for the Roles and Change log pages and the preview
 * panel, without a network. An import dry run would delete the custom role,
 * so its diff renders.
 */
function adminAccessStub(): Partial<AdminAccessService> {
  return {
    status: () => Promise.resolve(structuredClone(ACCESS_STATUS)),
    listRoles: () => Promise.resolve(structuredClone(ACCESS_ROLES)),
    getRole: (id) => Promise.resolve(structuredClone(ACCESS_ROLES.find((r) => r.id === id)!)),
    preview: () => Promise.resolve(structuredClone(ACCESS_PREVIEW)),
    audit: () => Promise.resolve({ entries: structuredClone(ACCESS_AUDIT), nextCursor: 'c-2' }),
    importPolicy: (body) =>
      Promise.resolve({
        dryRun: body.dryRun,
        roles: [
          {
            change: 'delete',
            kind: 'custom',
            label: FIN_REF.label,
            before: structuredClone(FIN_ROLE),
            after: null,
          },
        ],
        unchangedRoles: 2,
        notices: [],
        auditId: null,
      }),
  };
}

function accessAdminProviders(): (Provider | EnvironmentProviders)[] {
  return [provideRouter([]), { provide: AdminAccessService, useValue: adminAccessStub() }];
}

/** Clicks the first `selector` match whose text starts with `label`, then re-renders. */
async function clickByText<T>(
  fixture: ComponentFixture<T>,
  selector: string,
  label: string,
): Promise<void> {
  const root = fixture.nativeElement as HTMLElement;
  const target = Array.from(root.querySelectorAll<HTMLElement>(selector)).find((el) =>
    (el.textContent ?? '').trim().startsWith(label),
  );
  if (!target) {
    throw new Error(`nothing matches ${selector} with text "${label}"`);
  }
  target.click();
  fixture.detectChanges();
  await flush(fixture);
}

/** Fails the scenario when its act did not reach the state under test. */
function requireRendered<T>(fixture: ComponentFixture<T>, selector: string): void {
  if (!(fixture.nativeElement as HTMLElement).querySelector(selector)) {
    throw new Error(`the scenario did not render ${selector}`);
  }
}

/** Picks `file` in the page's import field, as the file dialog would, then re-renders. */
async function chooseImportFile<T>(fixture: ComponentFixture<T>, file: File): Promise<void> {
  const input = (fixture.nativeElement as HTMLElement).querySelector<HTMLInputElement>(
    'input[type="file"]',
  );
  if (!input) {
    throw new Error('no import field');
  }
  Object.defineProperty(input, 'files', { configurable: true, value: [file] });
  input.dispatchEvent(new Event('change'));
  await flush(fixture);
  await flush(fixture);
}

function chatPageProviders(
  user: SessionUser | null,
  access?: EffectiveAccess,
): (Provider | EnvironmentProviders)[] {
  const api: Partial<ApiService> = access
    ? {
        ...apiStub(),
        getCapabilities: () => of<CapabilitiesResponse>({ access }),
        streamChat: () => throwError(() => new AccessDeniedError(POLICY_403)),
      }
    : apiStub();
  return [
    provideRouter([]),
    { provide: ApiService, useValue: api },
    { provide: ConnectivityService, useValue: connectivityStub(false) },
    { provide: DocumentToolsService, useValue: documentToolsStub() },
    { provide: AuthService, useValue: authStub(user) },
  ];
}

function sidebarProviders(): Provider[] {
  const chat: Partial<ChatService> = {
    clearForNewChat: () => undefined,
    loadThread: () => undefined,
  };
  return [
    { provide: ApiService, useValue: apiStub() },
    { provide: ChatService, useValue: chat },
  ];
}

// ---------------------------------------------------------------- projects

const PROJECTS_CAP: ProjectsCapability = {
  available: true,
  maxFileSizeMb: 25,
  allowedExtensions: ['pdf', 'docx', 'txt'],
};

const PROJECT: Project = {
  id: 'p-1',
  name: 'Contracts',
  createdAt: 0,
  updatedAt: 2,
  documentCount: 2,
  totalBytes: 4096,
};

const PROJECT_DOCS: ProjectDocument[] = [
  {
    id: 'd-1',
    projectId: 'p-1',
    name: 'Supplier agreement.pdf',
    extension: 'pdf',
    sizeBytes: 2048,
    createdAt: 1,
    status: 'ready',
    errorCode: null,
  },
  {
    id: 'd-2',
    projectId: 'p-1',
    name: 'Scan.pdf',
    extension: 'pdf',
    sizeBytes: 2048,
    createdAt: 2,
    status: 'failed',
    errorCode: 'no_text',
  },
];

/** The projects API without a network: one project, two settled documents (so no poll starts). */
function projectsStub(): Partial<ProjectsService> {
  const projects = signal<Project[]>([PROJECT]);
  return {
    projects: projects.asReadonly(),
    loaded: signal(true).asReadonly(),
    list: () => of({ projects: [PROJECT] }),
    detail: () => of({ project: PROJECT, documents: structuredClone(PROJECT_DOCS) }),
  };
}

function capabilitiesStub(projects: ProjectsCapability): Partial<CapabilitiesService> {
  return { capabilities: signal<CapabilitiesResponse>({ projects }).asReadonly() };
}

function projectsPageProviders(): (Provider | EnvironmentProviders)[] {
  return [
    provideRouter([]),
    { provide: ProjectsService, useValue: projectsStub() },
    { provide: CapabilitiesService, useValue: capabilitiesStub(PROJECTS_CAP) },
    {
      provide: ActivatedRoute,
      useValue: { paramMap: of(convertToParamMap({ id: PROJECT.id })) },
    },
  ];
}

// ------------------------------------------------------------ setup wizard

const SETUP_HARDWARE = {
  profile_id: 'cpu-16gb',
  profile_to_use: 'cpu-16gb',
  reason: 'This computer has 16 GB of memory.',
  candidates: [
    { profile_id: 'cpu-16gb', score: 2, matched: [] },
    { profile_id: 'cpu-8gb', score: 1, matched: [] },
  ],
  warnings: [],
  hardware: {
    cpu: { name: 'Example CPU' },
    memory: { visible_bytes: null, installed_bytes: null },
    gpus: [],
  },
} as unknown as SetupHardwareResult;

function setupJob(over: Partial<SetupJob> = {}): SetupJob {
  return {
    id: 'job-1',
    kind: 'hardware',
    state: 'succeeded',
    progress: null,
    result: null,
    error: null,
    startedAt: null,
    endedAt: null,
    ...over,
  };
}

function setupStatus(over: Partial<SetupStatus> = {}): SetupStatus {
  return {
    channel: { available: true, mode: 'setup' },
    state: 'models-missing',
    profile: { recorded: false, id: null },
    models: { verified: false },
    configs: { present: false },
    folder: { state: 'sample', path: '/srv/polder/sample' },
    reload: { state: 'idle', profile: null, error: null, startedAt: null, endedAt: null },
    services: [],
    ...over,
  };
}

const SETUP_READY: Partial<SetupStatus> = {
  state: 'ready',
  profile: { recorded: true, id: 'cpu-16gb' },
  models: { verified: true },
  configs: { present: true },
  folder: { state: 'set', path: '/srv/polder/docs' },
};

/** The wizard page with a setup API that answers `status` at once and polls rarely. */
function setupPageProviders(status: SetupStatus): (Provider | EnvironmentProviders)[] {
  return [
    provideRouter([]),
    { provide: SETUP_POLL_INTERVALS, useValue: { status: 60_000, job: 60_000 } },
    {
      provide: SetupApiService,
      useValue: {
        status: async () => status,
        hardware: async () => setupJob({ result: SETUP_HARDWARE }),
        job: async () => setupJob({ result: SETUP_HARDWARE }),
      },
    },
  ];
}

function brandingProviders(feedback = false): (Provider | EnvironmentProviders)[] {
  const settings: AppSettingsResponse = {
    settings: {
      branding: {
        productName: 'Polder AI',
        colors: {
          light: { accent: '#2a7354', secondary: '#7a5810' },
          dark: { accent: '#9ad3a9', secondary: '#e3c26b' },
        },
        mascot: true,
      },
      assistant: { name: 'Berta', gender: 'female' },
      language: 'en',
      projects: { maxFileSizeMb: 25 },
      feedback: { enabled: feedback },
    },
    overridden: [],
    locked: false,
  };
  return [
    { provide: AppSettingsService, useValue: { get: async () => settings } },
    {
      provide: BrandingService,
      useValue: { name: () => 'Polder AI', apply: () => undefined },
    },
    {
      provide: CapabilitiesService,
      useValue: { reload: () => undefined, capabilities: signal({}).asReadonly() },
    },
  ];
}

/** Clicks the control with `testId` once it is there, then lets the page render. */
async function clickTestId<T>(fixture: ComponentFixture<T>, testId: string): Promise<void> {
  for (let i = 0; i < 10; i++) {
    const el = (fixture.nativeElement as HTMLElement).querySelector<HTMLElement>(
      `[data-testid="${testId}"]`,
    );
    if (el) {
      el.click();
      await flush(fixture);
      return;
    }
    await flush(fixture);
  }
  throw new Error(`${testId} did not render`);
}

const JIRA_COMMAND: CommandInfo = {
  id: 'jira',
  kind: 'source',
  names: { en: 'jira', nl: 'jira' },
  aliases: { en: [], nl: [] },
  description: { en: 'Only Jira issues', nl: 'Alleen Jira-issues' },
  example: { en: '@jira What is open?', nl: '@jira Wat staat er open?' },
  available: true,
};
const HELP_COMMAND: CommandInfo = {
  ...JIRA_COMMAND,
  id: 'help',
  kind: 'action',
  names: { en: 'help', nl: 'hulp' },
};
const COMMAND_OPTIONS: readonly CommandOption[] = [
  { command: JIRA_COMMAND, block: null, warning: null },
  { command: HELP_COMMAND, block: { key: 'chat.commands.reason.other' }, warning: null },
];

/** The chat box with a picked source and `@` typed. */
function composerHandle(): ComposerHandle {
  return {
    text: signal('@'),
    caret: signal(1),
    locked: signal(false),
    picks: signal<readonly SourcePick[]>(['jira']),
    calculateReady: signal(false),
    notice: signal(null),
    setText: () => undefined,
    focus: () => undefined,
    startCalculation: () => undefined,
    send: () => undefined,
  };
}

// ---------------------------------------------------------------- scenarios

interface Scenario {
  name: string;
  render: () => Promise<HTMLElement>;
}

interface Candidate {
  name: string;
  scenarios: Scenario[];
}

const ERROR_KINDS_WITH_ACTIONS: ChatErrorKind[] = [
  'all-agents-failed',
  'fusion-unavailable',
  'fatal',
];

const CANDIDATES: Candidate[] = [
  // Header controls that turn icon-only up to 800 px.
  {
    name: 'AdminEntryButtonComponent',
    scenarios: [
      {
        name: 'admin',
        render: () =>
          mount(AdminEntryButtonComponent, {
            providers: [provideRouter([]), { provide: AuthService, useValue: authStub(ADMIN) }],
          }),
      },
    ],
  },
  {
    name: 'AuthStatusComponent',
    scenarios: [
      {
        name: 'signed out',
        render: () =>
          mount(AuthStatusComponent, {
            providers: [{ provide: AuthService, useValue: authStub(null) }],
          }),
      },
      {
        name: 'signed in',
        render: () =>
          mount(AuthStatusComponent, {
            providers: [{ provide: AuthService, useValue: authStub(ADMIN) }],
          }),
      },
    ],
  },
  {
    // The compact top bar shows only an arrow for "Back to chat". The
    // shell starts the connectivity poll: stubbed, so it fetches nothing.
    name: 'AdminShellComponent',
    scenarios: [
      {
        name: 'signed-in admin',
        render: () =>
          mount(AdminShellComponent, {
            providers: [
              provideRouter([]),
              { provide: AuthService, useValue: authStub(ADMIN) },
              { provide: ConnectivityService, useValue: connectivityStub(false) },
            ],
          }),
      },
      {
        // The offline banner's "Retry now" above the top bar.
        name: 'signed-in admin, gateway down',
        render: () =>
          mount(AdminShellComponent, {
            providers: [
              provideRouter([]),
              { provide: AuthService, useValue: authStub(ADMIN) },
              { provide: ConnectivityService, useValue: connectivityStub(true) },
            ],
          }),
      },
    ],
  },
  // Administration → Roles and Change log, and the preview panel.
  {
    name: 'AccessRolesPageComponent',
    scenarios: [
      {
        name: 'role list',
        render: () => mount(AccessRolesPageComponent, { providers: accessAdminProviders() }),
      },
      {
        name: 'custom role open, preview open',
        render: () =>
          mount(AccessRolesPageComponent, {
            providers: accessAdminProviders(),
            act: async (f) => {
              await clickByText(f, '.list .row .row-name', 'Finance');
              await clickByText(f, '.form-actions button', 'View effect');
              requireRendered(f, '[data-testid="preview-admission"]');
            },
          }),
      },
      {
        name: 'import dry run',
        render: () =>
          mount(AccessRolesPageComponent, {
            providers: accessAdminProviders(),
            act: async (f) => {
              await chooseImportFile(
                f,
                new File(
                  [
                    JSON.stringify({
                      schemaVersion: 1,
                      exportedAt: '2026-09-29T10:00:00.000Z',
                      roles: [],
                    }),
                  ],
                  'roles.json',
                ),
              );
              requireRendered(f, '[data-testid="import-preview"]');
            },
          }),
      },
    ],
  },
  {
    name: 'AccessPreviewComponent',
    scenarios: [
      {
        name: 'empty form',
        render: () =>
          mount(AccessPreviewComponent, {
            providers: accessAdminProviders(),
            inputs: { roles: ACCESS_ROLES, status: ACCESS_STATUS },
          }),
      },
      {
        name: 'answer shown',
        render: () =>
          mount(AccessPreviewComponent, {
            providers: accessAdminProviders(),
            inputs: {
              roles: ACCESS_ROLES,
              status: ACCESS_STATUS,
              preset: { roleIds: [FIN_REF.id] },
            },
          }),
      },
    ],
  },
  {
    name: 'AccessAuditPageComponent',
    scenarios: [
      {
        name: 'log with a row unfolded and an older page',
        render: () =>
          mount(AccessAuditPageComponent, {
            providers: accessAdminProviders(),
            act: async (f) => {
              await clickByText(f, '.entry .mini', '');
              requireRendered(f, '.diff');
            },
          }),
      },
    ],
  },
  {
    name: 'ChatInputComponent',
    scenarios: [
      { name: 'composer', render: () => mount(ChatInputComponent) },
      {
        name: 'streaming',
        render: () => mount(ChatInputComponent, { inputs: { streaming: true } }),
      },
      {
        name: 'without documents',
        render: () => mount(ChatInputComponent, { inputs: { attachEnabled: false } }),
      },
    ],
  },
  {
    name: 'ChatInputMenuComponent',
    scenarios: [
      {
        name: 'closed',
        render: () =>
          mount(ChatInputMenuComponent, {
            inputs: { items: [{ id: 'a', labelKey: 'chat.input.analyzePdf', icon: 'document' }] },
          }),
      },
      {
        name: 'open',
        render: () =>
          mount(ChatInputMenuComponent, {
            inputs: { items: [{ id: 'a', labelKey: 'chat.input.analyzePdf', icon: 'document' }] },
            act: async (f) => {
              await clickTestId(f, 'composer-more');
              requireRendered(f, '[role="menu"]:not([hidden])');
            },
          }),
      },
    ],
  },
  {
    name: 'CommandMenuComponent',
    scenarios: [
      {
        name: 'one command that works and one that does not',
        render: () =>
          mount(CommandMenuComponent, {
            inputs: { kind: 'source', options: COMMAND_OPTIONS, listId: 'menu', active: 'jira' },
          }),
      },
    ],
  },
  {
    name: 'CommandBarComponent',
    scenarios: [
      {
        name: 'a picked source and the open menu',
        render: () =>
          mount(CommandBarComponent, {
            providers: [
              {
                provide: ApiService,
                useValue: { ...apiStub(), getCommands: () => of({ commands: [JIRA_COMMAND] }) },
              },
            ],
            inputs: { composer: composerHandle() },
            act: (f) => {
              requireRendered(f, '[data-testid="source-chips"]');
              requireRendered(f, '[role="option"]');
            },
          }),
      },
    ],
  },
  {
    name: 'CommandHelpComponent',
    scenarios: [
      {
        name: 'overview',
        render: () => mount(CommandHelpComponent, { inputs: { options: COMMAND_OPTIONS } }),
      },
    ],
  },
  {
    name: 'CitationPanelComponent',
    scenarios: [
      {
        name: 'filesystem snippet with images',
        render: () => mount(CitationPanelComponent, { inputs: { snippet: FS_SNIPPET } }),
      },
    ],
  },
  {
    name: 'ErrorBannerComponent',
    scenarios: [
      {
        name: 'offline',
        render: () =>
          mount(ErrorBannerComponent, {
            providers: [{ provide: ConnectivityService, useValue: connectivityStub(true) }],
          }),
      },
    ],
  },
  {
    name: 'ErrorInlineComponent',
    scenarios: ERROR_KINDS_WITH_ACTIONS.map((kind) => ({
      name: kind,
      render: () =>
        mount(ErrorInlineComponent, {
          inputs: { state: errorState(kind) },
          // The answer model hint asks the setup status: stubbed, so it fetches nothing.
          providers: [
            { provide: SetupApiService, useValue: { status: () => Promise.reject(new Error()) } },
          ],
        }),
    })),
  },
  {
    name: 'AccessBlockedOverlayComponent',
    scenarios: [
      {
        name: 'no access (any more)',
        render: () =>
          mount(AccessBlockedOverlayComponent, {
            providers: [
              { provide: AuthService, useValue: authStub(ADMIN) },
              { provide: CapabilitiesService, useValue: { blocked: signal(true).asReadonly() } },
            ],
          }),
      },
    ],
  },
  {
    name: 'ImageLightboxComponent',
    scenarios: [
      {
        name: 'open image',
        render: () =>
          mount(ImageLightboxComponent, {
            inputs: { ref: { image: IMAGE, snippet: CONF_SNIPPET } },
          }),
      },
    ],
  },
  {
    name: 'MessageComponent',
    scenarios: [
      {
        name: 'answer with citations, images and open sources',
        render: () =>
          mount(MessageComponent, {
            inputs: { message: ANSWER },
            act: (f) => {
              const root = f.nativeElement as HTMLElement;
              root.querySelector<HTMLButtonElement>('.sources-toggle')?.click();
            },
          }),
      },
    ],
  },
  {
    name: 'AnswerFeedbackComponent',
    scenarios: [
      {
        name: 'not helpful, with the panel that shares it',
        render: () =>
          mount(AnswerFeedbackComponent, {
            providers: [{ provide: ChatService, useValue: {} }],
            inputs: {
              answer: { threadId: 't1', messageId: 'a1' },
              feedback: {
                rating: 'down',
                shared: false,
                preview: { question: 'Question', citedTitles: ['plan.pdf'] },
              },
            },
            act: async (f) => {
              await clickTestId(f, 'feedback-share');
              requireRendered(f, '[data-testid="feedback-share-confirm"]');
            },
          }),
      },
    ],
  },
  {
    name: 'FeedbackPageComponent',
    scenarios: [
      {
        name: 'shared ratings, one chosen',
        render: () =>
          mount(FeedbackPageComponent, {
            providers: [
              ...brandingProviders(true),
              {
                provide: FeedbackService,
                useValue: {
                  shared: async () => ({
                    items: [
                      {
                        id: 'f1',
                        rating: 'up',
                        question: 'Question',
                        citedTitles: ['plan.pdf'],
                        sources: ['filesystem'],
                        createdAt: '2026-12-24T00:00:00.000Z',
                      },
                    ],
                  }),
                },
              },
            ],
            act: async (f) => {
              await clickTestId(f, 'feedback-all');
              requireRendered(f, '[data-testid="feedback-expected"]');
            },
          }),
      },
    ],
  },
  {
    name: 'StartScreenComponent',
    scenarios: [
      {
        name: 'example question and the button for the cow',
        render: () =>
          mount(StartScreenComponent, {
            providers: [
              { provide: ApiService, useValue: apiStub() },
              { provide: AuthService, useValue: authStub(ADMIN) },
            ],
            inputs: { mascot: 'shown' },
            act: (f) => {
              TestBed.inject(CURRENT_ACCESS).set(null);
              f.detectChanges();
            },
          }),
      },
    ],
  },
  {
    name: 'MessageListComponent',
    scenarios: [
      {
        name: 'conversation with inline error',
        render: () =>
          mount(MessageListComponent, {
            inputs: {
              messages: [{ id: 'u1', role: 'user', content: 'Question', createdAt: 0 }, ANSWER],
              errorState: errorState('fatal'),
            },
          }),
      },
    ],
  },
  {
    name: 'ThemeToggleComponent',
    scenarios: [{ name: 'toggle', render: () => mount(ThemeToggleComponent) }],
  },
  {
    name: 'LanguageSwitchComponent',
    scenarios: [{ name: 'select', render: () => mount(LanguageSwitchComponent) }],
  },
  {
    name: 'ThreadSidebarComponent',
    scenarios: [
      {
        name: 'thread list',
        render: () => mount(ThreadSidebarComponent, { providers: sidebarProviders() }),
      },
      {
        name: 'search open',
        render: () =>
          mount(ThreadSidebarComponent, {
            providers: sidebarProviders(),
            act: (f) => f.componentInstance.toggleSearch(),
          }),
      },
      {
        name: 'inline rename',
        render: () =>
          mount(ThreadSidebarComponent, {
            providers: sidebarProviders(),
            act: (f) => f.componentInstance.startRename(THREADS[0]!),
          }),
      },
      {
        name: 'confirm delete',
        render: () =>
          mount(ThreadSidebarComponent, {
            providers: sidebarProviders(),
            act: (f) => f.componentInstance.askDelete(THREADS[0]!),
          }),
      },
    ],
  },
  {
    name: 'ProjectsEntryButtonComponent',
    scenarios: [
      {
        name: 'projects available',
        render: () =>
          mount(ProjectsEntryButtonComponent, {
            providers: [
              provideRouter([]),
              { provide: CapabilitiesService, useValue: capabilitiesStub(PROJECTS_CAP) },
            ],
          }),
      },
    ],
  },
  {
    name: 'ProjectPickerComponent',
    scenarios: [
      {
        name: 'project chosen',
        render: () =>
          mount(ProjectPickerComponent, {
            providers: [
              provideRouter([]),
              { provide: CapabilitiesService, useValue: capabilitiesStub(PROJECTS_CAP) },
              { provide: ProjectsService, useValue: projectsStub() },
              {
                provide: ChatService,
                useValue: { projectId: signal<string | null>(PROJECT.id), selectProject: () => {} },
              },
            ],
          }),
      },
    ],
  },
  {
    name: 'ProjectsShellComponent',
    scenarios: [
      {
        name: 'signed-in user',
        render: () =>
          mount(ProjectsShellComponent, {
            providers: [
              provideRouter([]),
              { provide: AuthService, useValue: authStub(ADMIN) },
              { provide: ConnectivityService, useValue: connectivityStub(false) },
            ],
          }),
      },
    ],
  },
  {
    name: 'ProjectsListPageComponent',
    scenarios: [
      {
        name: 'project list',
        render: () => mount(ProjectsListPageComponent, { providers: projectsPageProviders() }),
      },
      {
        name: 'inline rename',
        render: () =>
          mount(ProjectsListPageComponent, {
            providers: projectsPageProviders(),
            act: async (f) => {
              await clickTestId(f, 'project-rename');
              requireRendered(f, '[data-testid="project-rename-input"]');
            },
          }),
      },
      {
        name: 'confirm delete',
        render: () =>
          mount(ProjectsListPageComponent, {
            providers: projectsPageProviders(),
            act: async (f) => {
              await clickTestId(f, 'project-delete');
              requireRendered(f, '[role="dialog"]');
            },
          }),
      },
    ],
  },
  {
    name: 'ProjectDetailPageComponent',
    scenarios: [
      {
        name: 'documents, one failed, upload failure shown',
        render: () =>
          mount(ProjectDetailPageComponent, {
            providers: projectsPageProviders(),
            act: async (f) => {
              // A refused file renders the dismissible upload message.
              const input = (f.nativeElement as HTMLElement).querySelector<HTMLInputElement>(
                'input[type="file"]',
              );
              Object.defineProperty(input, 'files', {
                configurable: true,
                value: [new File(['x'], 'notes.exe')],
              });
              input?.dispatchEvent(new Event('change'));
              await flush(f);
              requireRendered(f, '[data-testid="upload-failed"]');
            },
          }),
      },
      {
        name: 'confirm delete of a document',
        render: () =>
          mount(ProjectDetailPageComponent, {
            providers: projectsPageProviders(),
            act: async (f) => {
              await clickTestId(f, 'document-delete');
              requireRendered(f, '[role="dialog"]');
            },
          }),
      },
    ],
  },
  {
    name: 'ChatPageComponent',
    scenarios: [
      {
        name: 'desktop, signed-in admin',
        render: () => {
          stubViewport(1200);
          return mount(ChatPageComponent, { providers: chatPageProviders(ADMIN) });
        },
      },
      {
        name: 'desktop, projects available (entry button and picker)',
        render: () => {
          stubViewport(1200);
          return mount(ChatPageComponent, {
            providers: [
              ...chatPageProviders(ADMIN),
              { provide: ProjectsService, useValue: projectsStub() },
              {
                provide: ApiService,
                useValue: {
                  ...apiStub(),
                  getCapabilities: () => of<CapabilitiesResponse>({ projects: PROJECTS_CAP }),
                },
              },
            ],
            act: async (f) => {
              await flush(f);
              requireRendered(f, '[data-testid="project-select"]');
              requireRendered(f, '[data-testid="projects-entry"]');
            },
          });
        },
      },
      {
        name: 'mobile drawer open, signed out',
        render: () => {
          stubViewport(600);
          return mount(ChatPageComponent, {
            providers: chatPageProviders(null),
            act: (f) => f.componentInstance.toggleSidebar(),
          });
        },
      },
      {
        name: 'streaming answer',
        render: () => {
          stubViewport(1200);
          return mount(ChatPageComponent, {
            providers: chatPageProviders(ADMIN),
            act: (f) => f.componentInstance.chat.submit('What is the onboarding procedure?'),
          });
        },
      },
      {
        name: 'role without documents, policy 403 notice',
        render: () => {
          stubViewport(1200);
          return mount(ChatPageComponent, {
            providers: chatPageProviders(ADMIN, roleAccess({ localChat: true })),
            act: (f) => f.componentInstance.chat.submit('What does the policy say?'),
          });
        },
      },
      {
        name: 'PDF attached, tool picker open, upload error',
        render: () => {
          stubViewport(1200);
          return mount(ChatPageComponent, {
            providers: chatPageProviders(ADMIN),
            act: async (f) => {
              const page = f.componentInstance;
              page.onAttachFile(new File(['%PDF-1.4'], 'quote.pdf', { type: 'application/pdf' }));
              await flush(f);
              page.onSubmitQuestion('Analyse this document');
              // A rejected second file renders the dismissible upload error.
              page.onAttachFile(new File(['x'], 'notes.txt', { type: 'text/plain' }));
            },
          });
        },
      },
    ],
  },
  {
    name: 'SetupPageComponent',
    scenarios: [
      {
        name: 'hardware recommendation',
        render: () =>
          mount(SetupPageComponent, {
            providers: setupPageProviders(setupStatus()),
            act: (f) => flush(f),
          }),
      },
      {
        name: 'models, network confirmation open',
        render: () =>
          mount(SetupPageComponent, {
            providers: setupPageProviders(setupStatus()),
            act: async (f) => {
              await clickTestId(f, 'confirm-profile');
              await clickTestId(f, 'download');
            },
          }),
      },
      {
        name: 'finish summary',
        render: () =>
          mount(SetupPageComponent, { providers: setupPageProviders(setupStatus(SETUP_READY)) }),
      },
      {
        name: 'set up before',
        render: () =>
          mount(SetupPageComponent, {
            providers: setupPageProviders(
              setupStatus({ ...SETUP_READY, channel: { available: true, mode: 'running' } }),
            ),
          }),
      },
    ],
  },
  {
    name: 'SetupJobComponent',
    scenarios: [
      {
        name: 'download running, cancellable',
        render: () =>
          mount(SetupJobComponent, {
            inputs: {
              cancellable: true,
              job: setupJob({
                kind: 'download-models',
                state: 'running',
                progress: {
                  step: 'download',
                  step_index: 1,
                  steps: 3,
                  model: 'qwen',
                  file: 'qwen-q4.gguf',
                  phase: 'download',
                  bytes: 1_000,
                  total: 4_000,
                  rate: 100,
                  eta: 30,
                },
              }),
            },
          }),
      },
    ],
  },
  {
    name: 'SetupBrandingComponent',
    scenarios: [
      {
        name: 'form',
        render: () => mount(SetupBrandingComponent, { providers: brandingProviders() }),
      },
    ],
  },
];

describe('A11y smoke — rendered interactive elements have an accessible name', () => {
  let matchMediaDescriptor: PropertyDescriptor | undefined;

  function resetSharedState(): void {
    localStorage.removeItem(THEME_STORAGE_KEY);
    document.documentElement.removeAttribute('data-theme');
  }

  beforeEach(() => {
    matchMediaDescriptor = Object.getOwnPropertyDescriptor(window, 'matchMedia');
    resetSharedState();
  });

  afterEach(() => {
    if (matchMediaDescriptor) {
      Object.defineProperty(window, 'matchMedia', matchMediaDescriptor);
    } else {
      Reflect.deleteProperty(window, 'matchMedia');
    }
    resetSharedState();
  });

  for (const candidate of CANDIDATES) {
    for (const scenario of candidate.scenarios) {
      const key = `${candidate.name} (${scenario.name})`;
      it(`${key}: every control has an accessible name`, async () => {
        const root = await scenario.render();
        const controls = interactiveElements(root);
        expect(
          controls.length,
          `${key} renders no interactive markup, so it tests nothing`,
        ).toBeGreaterThan(0);
        const unnamed = controls.filter((el) => accessibleName(el) === '').map(describeElement);
        expect(unnamed, `${key}: controls without an accessible name (see KNOWN_GAPS)`).toEqual([
          ...(KNOWN_GAPS[key] ?? []),
        ]);
      });
    }
  }
});

describe('A11y smoke — focus in the blocked-access notice', () => {
  /** Everything Tab can reach inside `root`. */
  function focusStops(root: HTMLElement): HTMLElement[] {
    return Array.from(
      root.querySelectorAll<HTMLElement>(`${INTERACTIVE_SELECTOR}, [tabindex]`),
    ).filter((el) => el.tabIndex >= 0 && !(el as HTMLButtonElement).disabled);
  }

  it('takes focus to its only button', async () => {
    const root = await mount(AccessBlockedOverlayComponent, {
      providers: [
        { provide: AuthService, useValue: authStub(ADMIN) },
        { provide: CapabilitiesService, useValue: { blocked: signal(true).asReadonly() } },
      ],
    });
    const stops = focusStops(root);

    expect(stops.map((el) => el.textContent?.trim())).toEqual(['Sign in again']);
    expect(document.activeElement).toBe(stops[0]);
    // The reported denial list is untouched by rendering (nothing sent).
    expect(TestBed.inject(ACCESS_DENIALS)()).toBeNull();
  });
});

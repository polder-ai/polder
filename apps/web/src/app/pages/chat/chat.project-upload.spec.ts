/**
 * The chat page's upload into a project, over the real ChatService, project
 * picker and ProjectsService (HttpTestingController) with a stubbed ApiService:
 *   - the "+" menu offers "Add to project <name> (only you)" for the project
 *     chosen under the box, and the file picked there is sent to that project;
 *   - the file chip follows the upload ("Uploading 45%", then "Reading…"), and
 *     the page's one polite live region announces it;
 *   - without a selected project the entry is unavailable and sends nothing;
 *   - removing a chip hands focus back to the composer.
 * English texts, as the catalog tests run with.
 */

import { provideHttpClient } from '@angular/common/http';
import { HttpEventType } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { signal } from '@angular/core';
import { type ComponentFixture, TestBed } from '@angular/core/testing';
import { provideRouter } from '@angular/router';
import { Subject, of } from 'rxjs';
import type {
  CapabilitiesResponse,
  ListThreadsResponse,
  Project,
  ProjectDocument,
  StreamEvent,
} from '@polder-ai/shared-types';

import { environment } from '../../../environments/environment';
import { ApiService } from '../../services/api.service';
import { AuthService } from '../../services/auth.service';
import { ConnectivityService } from '../../services/connectivity.service';
import { HIDDEN_VIEW, type LoginView } from '../../services/login-flow';
import { ChatPageComponent } from './chat.component';

const BASE = `${environment.apiBaseUrl}/api/projects`;
const PID = '3f2b1c4e-5d6a-4b7c-8d9e-0a1b2c3d4e5f';
const POST = `${BASE}/${PID}/documents`;

const PROJECT: Project = {
  id: PID,
  name: 'Contracts',
  createdAt: 1,
  updatedAt: 1,
  documentCount: 1,
  totalBytes: 11,
};
const DOCUMENT: ProjectDocument = {
  id: 'd-1',
  projectId: PID,
  name: 'Contract.pdf',
  extension: 'pdf',
  sizeBytes: 11,
  createdAt: 2,
  status: 'queued',
  errorCode: null,
};

describe('ChatPageComponent — upload into a project', () => {
  let fixture: ComponentFixture<ChatPageComponent>;
  let http: HttpTestingController;
  let matchMediaDescriptor: PropertyDescriptor | undefined;

  function root(): HTMLElement {
    return fixture.nativeElement as HTMLElement;
  }

  function q<E extends Element = HTMLElement>(testId: string): E | null {
    return root().querySelector<E>(`[data-testid="${testId}"]`);
  }

  async function flush(): Promise<void> {
    for (let i = 0; i < 3; i++) {
      await new Promise<void>((resolve) => setTimeout(resolve));
      fixture.detectChanges();
    }
  }

  async function render(): Promise<void> {
    const caps: CapabilitiesResponse = {
      projects: { available: true, maxFileSizeMb: 25, allowedExtensions: ['pdf', 'txt'] },
    };
    const api: Partial<ApiService> = {
      getSuggestions: () => of({ topics: [] }),
      getCapabilities: () => of(caps),
      streamChat: () => new Subject<StreamEvent>().asObservable(),
      listThreads: () => of<ListThreadsResponse>({ threads: [] }),
    };
    const auth: Partial<AuthService> = {
      user: signal(null).asReadonly(),
      loading: signal(false).asReadonly(),
      enabled: signal(false).asReadonly(),
      loginView: signal<LoginView>(HIDDEN_VIEW).asReadonly(),
      login: () => undefined,
      logout: () => Promise.resolve(),
      refresh: () => Promise.resolve(null),
    };
    TestBed.configureTestingModule({
      imports: [ChatPageComponent],
      providers: [
        provideRouter([]),
        provideHttpClient(),
        provideHttpClientTesting(),
        { provide: ApiService, useValue: api },
        { provide: AuthService, useValue: auth },
        {
          provide: ConnectivityService,
          useValue: {
            online: signal(true).asReadonly(),
            showOfflineBanner: signal(false).asReadonly(),
            probeOnce: () => Promise.resolve(),
          },
        },
      ],
    });
    http = TestBed.inject(HttpTestingController);
    fixture = TestBed.createComponent(ChatPageComponent);
    fixture.detectChanges();
    await flush();
    // The project picker loads the list once it shows.
    http.expectOne(BASE).flush({ projects: [PROJECT] });
    await flush();
  }

  async function chooseProject(id: string): Promise<void> {
    const select = q<HTMLSelectElement>('project-select')!;
    select.value = id;
    select.dispatchEvent(new Event('change'));
    await flush();
  }

  async function openMenu(): Promise<void> {
    q<HTMLButtonElement>('composer-more')!.click();
    await flush();
  }

  function pickFile(file: File): void {
    const input = q<HTMLInputElement>('composer-project-file-input')!;
    Object.defineProperty(input, 'files', { configurable: true, value: [file] });
    input.dispatchEvent(new Event('change'));
  }

  beforeEach(() => {
    matchMediaDescriptor = Object.getOwnPropertyDescriptor(window, 'matchMedia');
    Object.defineProperty(window, 'matchMedia', {
      configurable: true,
      writable: true,
      value: (query: string) =>
        ({
          matches: false,
          media: query,
          onchange: null,
          addEventListener: () => undefined,
          removeEventListener: () => undefined,
          addListener: () => undefined,
          removeListener: () => undefined,
          dispatchEvent: () => false,
        }) as unknown as MediaQueryList,
    });
  });

  afterEach(() => {
    // The identity service asks who the user is; this spec does not care.
    http.match(`${environment.apiBaseUrl}/api/whoami`);
    http.verify();
    if (matchMediaDescriptor) {
      Object.defineProperty(window, 'matchMedia', matchMediaDescriptor);
    } else {
      Reflect.deleteProperty(window, 'matchMedia');
    }
    document.documentElement.removeAttribute('data-theme');
  });

  it('sends the picked file to the project under the box and shows its chip', async () => {
    await render();
    await chooseProject(PID);
    await openMenu();
    expect(q('composer-add-to-project')!.textContent?.trim()).toBe(
      'Add to project Contracts (only you)',
    );

    pickFile(new File(['hello world'], 'Contract.pdf', { type: 'application/pdf' }));
    await flush();
    const req = http.expectOne(POST);
    expect(q('project-upload-state')!.textContent).toContain('Uploading 0%');
    expect(q('project-upload-announcer')!.textContent?.trim()).toBe(
      'Uploading Contract.pdf to project Contracts.',
    );

    req.event({ type: HttpEventType.UploadProgress, loaded: 45, total: 100 });
    await flush();
    expect(q('project-upload-state')!.textContent).toContain('Uploading 45%');

    req.flush(
      { document: DOCUMENT, project: PROJECT, outcome: 'added' },
      { status: 202, statusText: 'Accepted' },
    );
    await flush();
    expect(q('project-upload-state')!.textContent).toContain('Reading…');
    // The chip is no live region of its own: the page has one polite region.
    expect(
      root().querySelectorAll('[aria-live="polite"][data-testid="project-upload-announcer"]'),
    ).toHaveLength(1);
    expect(q('project-upload-chips')!.querySelector('[aria-live]')).toBeNull();
  });

  it('offers nothing to send without a selected project', async () => {
    await render();
    await openMenu();
    const entry = q('composer-add-to-project')!;
    expect(entry.getAttribute('aria-disabled')).toBe('true');
    expect(entry.textContent?.trim()).toBe('Add to a project (first choose one under the box)');
    entry.click();
    await flush();
    http.expectNone(POST);
    expect(q('project-upload-chips')).toBeNull();
  });

  it('hands focus back to the composer when a chip is removed', async () => {
    await render();
    await chooseProject(PID);
    pickFile(new File(['x'], 'photo.png'));
    await flush();
    expect(q('project-upload-failed')!.textContent).toContain('Failed:');
    q<HTMLButtonElement>('project-upload-remove')!.click();
    await flush();
    expect(q('project-upload-chips')).toBeNull();
    expect(document.activeElement).toBe(root().querySelector('textarea'));
  });
});

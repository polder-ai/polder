/**
 * Spec for `pl-project-picker`, the composer's choice between all sources and
 * one of the user's projects: hidden (and silent: no request) unless the
 * capabilities say projects are available; lists "All sources" plus the
 * projects once; a choice goes to ChatService (`selectProject`), "All sources"
 * clears it; a project that is not on the loaded list any more is dropped; a
 * failed load says so and can be retried. HTTP runs on HttpTestingController.
 */

import { provideHttpClient } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { provideZonelessChangeDetection, signal } from '@angular/core';
import { type ComponentFixture, TestBed } from '@angular/core/testing';
import { provideRouter } from '@angular/router';
import type { CapabilitiesResponse, Project } from '@polder-ai/shared-types';

import { environment } from '../../../environments/environment';
import { CapabilitiesService } from '../../services/capabilities.service';
import { ChatService } from '../../services/chat.service';
import { ProjectPickerComponent } from './project-picker.component';

const LIST_URL = `${environment.apiBaseUrl}/api/projects`;

function project(id: string, name: string): Project {
  return { id, name, createdAt: 0, updatedAt: 0, documentCount: 1, totalBytes: 10 };
}

const AVAILABLE: CapabilitiesResponse = {
  projects: { available: true, maxFileSizeMb: 25, allowedExtensions: ['pdf'] },
};

describe('ProjectPickerComponent', () => {
  let fixture: ComponentFixture<ProjectPickerComponent>;
  let http: HttpTestingController;
  let caps: ReturnType<typeof signal<CapabilitiesResponse>>;
  let chosen: ReturnType<typeof signal<string | null>>;
  let selectProject: ReturnType<typeof vi.fn>;
  let root: HTMLElement;

  function create(initial: CapabilitiesResponse, selected: string | null = null): void {
    caps = signal(initial);
    chosen = signal(selected);
    selectProject = vi.fn((id: string | null) => chosen.set(id));
    TestBed.configureTestingModule({
      providers: [
        provideZonelessChangeDetection(),
        provideHttpClient(),
        provideHttpClientTesting(),
        provideRouter([]),
        {
          provide: CapabilitiesService,
          useValue: { capabilities: caps.asReadonly() },
        },
        { provide: ChatService, useValue: { projectId: chosen.asReadonly(), selectProject } },
      ],
    });
    http = TestBed.inject(HttpTestingController);
    fixture = TestBed.createComponent(ProjectPickerComponent);
    root = fixture.nativeElement as HTMLElement;
    fixture.detectChanges();
  }

  async function settle(): Promise<void> {
    await fixture.whenStable();
    fixture.detectChanges();
  }

  function select(): HTMLSelectElement {
    return root.querySelector('[data-testid="project-select"]') as HTMLSelectElement;
  }

  function choose(value: string): void {
    const el = select();
    el.value = value;
    el.dispatchEvent(new Event('change'));
  }

  afterEach(() => {
    http.verify();
    fixture.destroy();
  });

  it('renders nothing, and asks for nothing, while projects are unavailable', async () => {
    create({ projects: { available: false, maxFileSizeMb: 25, allowedExtensions: ['pdf'] } });
    await settle();
    http.expectNone(LIST_URL);
    expect(root.querySelector('[data-testid="project-picker"]')).toBeNull();
    expect(root.textContent?.trim()).toBe('');
  });

  it('renders nothing for a gateway that predates projects', async () => {
    create({});
    await settle();
    http.expectNone(LIST_URL);
    expect(root.querySelector('[data-testid="project-picker"]')).toBeNull();
  });

  it('lists all sources first, then the projects, and links to the projects page', async () => {
    create(AVAILABLE);
    await settle();
    http
      .expectOne(LIST_URL)
      .flush({ projects: [project('p-1', 'Contracts'), project('p-2', 'HR')] });
    await settle();

    const options = Array.from(select().options).map((o) => [o.value, o.textContent?.trim()]);
    expect(options).toEqual([
      ['', 'All sources'],
      ['p-1', 'Contracts'],
      ['p-2', 'HR'],
    ]);
    expect(select().value).toBe('');
    expect(root.querySelector('label')?.textContent?.trim()).toBe('Answer from');
    expect(root.querySelector('[data-testid="project-manage"]')?.getAttribute('href')).toBe(
      '/projects',
    );
    expect(root.querySelector('[data-testid="project-hint"]')).toBeNull();
  });

  it('chooses a project for the chat, explains what that means, and clears it again', async () => {
    create(AVAILABLE);
    await settle();
    http.expectOne(LIST_URL).flush({ projects: [project('p-1', 'Contracts')] });
    await settle();

    choose('p-1');
    await settle();
    expect(selectProject).toHaveBeenLastCalledWith('p-1');
    expect(select().value).toBe('p-1');
    const hint = root.querySelector('[data-testid="project-hint"]');
    expect(hint?.textContent).toContain('Only the documents of the chosen project');
    expect(select().getAttribute('aria-describedby')).toBe(hint?.id);

    choose('');
    await settle();
    expect(selectProject).toHaveBeenLastCalledWith(null);
    expect(root.querySelector('[data-testid="project-hint"]')).toBeNull();
  });

  it('drops a chosen project that is not on the loaded list', async () => {
    create(AVAILABLE, 'p-gone');
    await settle();
    http.expectOne(LIST_URL).flush({ projects: [project('p-1', 'Contracts')] });
    await settle();
    expect(selectProject).toHaveBeenCalledWith(null);
    expect(select().value).toBe('');
  });

  it('keeps a chosen project that is on the list', async () => {
    create(AVAILABLE, 'p-1');
    await settle();
    http.expectOne(LIST_URL).flush({ projects: [project('p-1', 'Contracts')] });
    await settle();
    expect(selectProject).not.toHaveBeenCalled();
    expect(select().value).toBe('p-1');
  });

  it('says so when the list cannot be loaded, and loads it again on retry', async () => {
    create(AVAILABLE);
    await settle();
    http.expectOne(LIST_URL).flush(null, { status: 503, statusText: 'Unavailable' });
    await settle();
    const failed = root.querySelector('[data-testid="project-load-failed"]');
    expect(failed?.getAttribute('role')).toBe('alert');
    expect(failed?.textContent).toContain('Your projects could not be loaded.');

    (failed?.querySelector('button') as HTMLButtonElement).click();
    http.expectOne(LIST_URL).flush({ projects: [project('p-1', 'Contracts')] });
    await settle();
    expect(root.querySelector('[data-testid="project-load-failed"]')).toBeNull();
    expect(select().options.length).toBe(2);
  });

  it('appears once the capabilities say projects became available', async () => {
    create({});
    await settle();
    http.expectNone(LIST_URL);
    caps.set(AVAILABLE);
    await settle();
    http.expectOne(LIST_URL).flush({ projects: [] });
    await settle();
    expect(root.querySelector('[data-testid="project-picker"]')).not.toBeNull();
  });
});
